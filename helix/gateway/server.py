"""网关主脊：OpenAI 兼容 HTTP 服务 + 六层管线。

设计取舍（相对参考实现 dsh-ago）：

  * **单一路由**：`Gateway.chat()` 只有一条路径，流式与非流式都走 `router.decide()`。
    dsh-ago 的 `decide()`（流式）绕过了 Router/SPRT/bandit（见 LlmGateway.kt:1117 vs 1708）。
  * **降级优先**：任何可选模块（tiles/cache/router/artifact）缺失时**不崩**，
    自动退化成"直连上游"。这让服务端从第一行代码起就能跑，模块逐步接入。
  * **错误可见**：所有上游失败都带回 code + error，进 /stats，而不是被 `runCatching` 吞掉。
  * **忽略未知 HTTP 路由**：返回 404 JSON，不抛异常。

启动：
    python3 -m helix.gateway --port 8137
"""

from __future__ import annotations

import importlib
import json
import os
import re
import threading
import time
import traceback
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .config import GatewayConfig, load_config, save_config
from .contract import ChatRequest, ChatResponse, GatewayStats, RouteDecision
from .engine import LocalEngine
from .control import LocalControl, run_supervisor
from .memory import MemoryOS
from .scp import ScpBuilder
from .toolcache import ToolResultCache, dedupe as dedupe_tool_results
from .upstream import CloudClient, LocalClient, UpstreamResult


# ---------------------------------------------------------------- 可选模块装载

def _optional(module: str, *attrs: str) -> tuple[Any, ...]:
    """按名字取可选模块的符号；缺失返回 None。**绝不让 import 失败拖垮服务。**"""
    try:
        m = importlib.import_module(f"helix.gateway.{module}")
    except Exception:  # noqa: BLE001
        return tuple(None for _ in attrs)
    return tuple(getattr(m, a, None) for a in attrs)


#: 判断一个请求是不是"分类任务"。工件层是确定性分类器，只能在分类任务上短路——
#: 否则任何含"延迟/退款/坏了"的普通对话都会被它劫持（实测踩过）。
_CLASSIFY_HINT = re.compile(r"(分类|归类|哪一类|哪类|属于哪|classify|label|类别)", re.I)


def _is_classification_request(req: "ChatRequest") -> bool:
    if (req.skill or "").strip().lower() in ("classify", "classification", "label"):
        return True
    sys_text = " ".join(m.content for m in req.messages if m.role == "system")
    if _CLASSIFY_HINT.search(sys_text):
        return True
    # 兜底：极短输入 + 有 system 且提到"只输出"（典型的受约束分类）
    if req.total_chars <= 80 and re.search(r"(只输出|only output)", sys_text, re.I):
        return True
    return False


def _looks_degenerate(text: str) -> bool:
    """本地退化检测：空/极短/复读。参考实现用"切四段去重只剩一种"，保留。"""
    t = (text or "").strip()
    if len(t) < 2:
        return True
    if len(t) >= 8:
        n = len(t) // 4
        if n > 0 and len({t[i * n:(i + 1) * n] for i in range(4)}) == 1:
            return True
    return False



#: 云端前缀缓存的理论折扣上限（命中 token 相对未命中 token 便宜几倍）。
#: DeepSeek 是 10（命中按 1/10 计价）；OpenAI 约 2；Anthropic 读约 10。
NOMINAL_CACHE_WEIGHT = 10.0


def _effective_cache_weight(cfg) -> float:
    """把名义折扣折成**实际**折扣：`w_eff = 1 + (w − 1)·命中率`。

    命中率 0（冷请求）→ `w_eff = 1` → 破前缀零罚分 → 压缩历史是纯赚；
    命中率 1（热请求）→ `w_eff = w` → 按全价罚。

    这一条把"同一套瓦片在冷热请求上答案相反"这件事变得可算：
    实测中位请求上 `middle` 的临界点是 `w* ≈ 7.7`，所以命中率低于
    约 0.75 时它就该被选中，高于它就该换成只追加/只改 schema 的瓦片。
    """
    nominal = max(1.0, float(getattr(cfg, "cache_weight", 0.0) or
                             NOMINAL_CACHE_WEIGHT))
    hit = min(1.0, max(0.0, float(getattr(cfg, "sca_cache_hit_rate", 1.0))))
    return 1.0 + (nominal - 1.0) * hit


class Gateway:
    """六层管线的持有者。线程安全由 server 的每请求实例保证（无共享可变状态）。"""

    def __init__(self, cfg: GatewayConfig | None = None, *,
                 engine: LocalEngine | None = None,
                 cloud: CloudClient | None = None,
                 artifact_layer: Any | None = None,
                 on_trace: Callable[[dict[str, Any]], None] | None = None) -> None:
        cfg = cfg or load_config()[0]
        self.cfg = cfg
        self.engine = engine or LocalEngine()
        self.cloud = cloud or CloudClient(cfg.cloud_url, cfg.cloud_key)
        self.local_client = LocalClient(self.engine)
        self.stats = GatewayStats()
        self.scp = ScpBuilder()
        self.toolcache = ToolResultCache()
        # ── SCA（共享上下文代数）：优先用它，装不上才回退遗留瓦片 ──
        self.sca_registry = None
        self.sca_applied = False
        self.sca_stats: dict[str, Any] = {}
        self.sca_error = ""
        try:
            from .sca.adapters import build_registry as _build_sca
            self.sca_registry = _build_sca()
        except Exception as e:  # noqa: BLE001
            self.sca_error = f"{type(e).__name__}: {e}"
        self.memory = MemoryOS(cluster_size=max(2, int(cfg.memory_cluster_size)))
        self.tool_dedupe = {"deduped": 0, "saved_chars": 0}
        self.control = LocalControl(engine=self.engine, plan=None)
        self.scp_builds = 0
        self.supervisor_rounds = 0
        self.supervisor_control_calls = 0
        self.scp_stable_chars = 0
        self.scp_delta_chars = 0
        self.on_trace = on_trace
        self._lock = threading.Lock()

        # 可选模块（缺失即降级）
        (self._tiles_run, self._tiles_ordered) = _optional("tiles", "run_pipeline", "ordered")
        (self._cache_cls, self._embedder_cls) = _optional("cache", "ResponseCache", "Embedder")
        (self._router_cls, self._budget_cls, self._plan_cls) = _optional(
            "router", "Router", "Budget", "SharedPlan")
        (self._budget_cls2,) = _optional("budget", "Budget")
        (self._plan_cls2,) = _optional("plan", "SharedPlan")

        self.artifact_layer = artifact_layer
        if self.artifact_layer is None:
            self.artifact_layer = self._load_artifact_layer()

        self.cache = None
        if self._cache_cls is not None and cfg.cache_enabled:
            try:
                embedder = None
                if cfg.semantic_enabled and self._embedder_cls is not None:
                    embedder = self._embedder_cls(cfg.embed_url or cfg.local_url,
                                                  model=cfg.embed_model)
                self.cache = self._cache_cls(cfg, embedder)
            except Exception:  # noqa: BLE001
                self.cache = None

        self.plan = None
        plan_cls = self._plan_cls or self._plan_cls2
        if plan_cls is not None:
            try:
                self.plan = plan_cls()
            except Exception:  # noqa: BLE001
                self.plan = None

        if self.plan is not None:
            self.control.plan = self.plan

        self.budget = None
        budget_cls = self._budget_cls2 or self._budget_cls
        if budget_cls is not None:
            try:
                self.budget = budget_cls(cfg)
            except Exception:  # noqa: BLE001
                self.budget = None

        self.router = None
        if self._router_cls is not None:
            try:
                # **不把工件层交给路由器**：工件短路由 server 统一处理（带分类任务门禁）。
                # 之前把 artifact_layer 传进 Router，导致路由层也做一次无门禁的检查，
                # 结果是 routed 标成 artifact、实际却调了云端（实测 bug）。
                self.router = self._router_cls(artifact_layer=None)
            except Exception:  # noqa: BLE001
                self.router = None

        # 注入瓦片层需要的压缩回调（本地 / 云端）
        self._wire_tiles()

    # ---------------------------------------------------------------- 装配
    def _load_artifact_layer(self) -> Any | None:
        try:
            from helix.artifacts import DeterministicLayer
            adir = Path(__file__).resolve().parents[1] / "data" / "artifacts"
            # 按"覆盖率优先"排序装：
            #   classify_knowledge —— 手写关键词，对新措辞耐用好（主用）
            #   classify_extended  —— 语料字符二元组拟合，同域极准但换个说法就弃权
            # 用 mode="any"（任一判定即用，其余弃权可接受），而不是 strict
            # （strict 要求全部判定，二元组工件几乎总是弃权 → 等于没装）。
            paths = [adir / n for n in ("classify_knowledge.json", "classify_extended.json")]
            existing = [p for p in paths if p.exists()]
            if not existing:
                return None
            return DeterministicLayer.from_paths(existing, mode="any")
        except Exception:  # noqa: BLE001
            return None

    def _wire_tiles(self) -> None:
        cfg_fn = _optional("tiles", "configure")[0]
        if cfg_fn is None:
            return

        def local_compress(text: str, target_chars: int) -> str | None:
            if not self.engine.status().running:
                return None
            return self.engine.complete_text(
                f"压缩下面历史，只输出中文「- 」要点：保留事实/数字/路径/决策/约束；"
                f"禁止寒暄解释；不超过 {target_chars} 字。\n---\n{text}",
                max_tokens=min(224, target_chars + 16))

        def cloud_compress(text: str, target_chars: int) -> str | None:
            if not self.cloud.configured:
                return None
            r = self.cloud.chat({
                "messages": [{"role": "user", "content":
                              f"把下面内容压成不超过 {target_chars} 字的要点，保留数字/路径/约束/决策：\n{text}"}],
                "max_tokens": min(800, target_chars // 3 + 64),
                "temperature": 0,
            })
            if not r.ok or not r.body:
                return None
            try:
                return r.body["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError):
                return None

        try:
            cfg_fn(local_compress=local_compress, cloud_compress=cloud_compress)
        except TypeError:
            # 旧签名（只接受一个参数）也要能活
            try:
                cfg_fn(local_compress, cloud_compress)  # type: ignore[misc]
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------------- 主流程
    def chat(self, req: ChatRequest) -> ChatResponse:
        t0 = time.perf_counter()
        try:
            return self._chat_inner(req, t0)
        except Exception as e:  # noqa: BLE001 - 网关绝不因单请求崩溃
            self.stats.last_decision = "error"
            return ChatResponse(ok=False, routed="error",
                                error=f"gateway: {type(e).__name__}: {e}",
                                latency_ms=(time.perf_counter() - t0) * 1000)

    def _chat_inner(self, req: ChatRequest, t0: float) -> ChatResponse:
        cfg = self.cfg
        local_ready = self.engine.status().running

        # ① 工件层：确定性命中，µs 级、零云端。
        #    只在**分类任务**上生效——工件是分类器，乱短路会劫持普通对话。
        if self.artifact_layer is not None and _is_classification_request(req):
            try:
                res = self.artifact_layer.resolve(req.prompt_text)
            except Exception:  # noqa: BLE001
                res = None
            if res is not None and getattr(res, "hit", False):
                label = getattr(res, "label", "")
                self.stats.artifact_count += 1
                self.stats.last_decision = "artifact"
                body = {"choices": [{"index": 0, "message": {"role": "assistant",
                                                             "content": label},
                                     "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 0, "completion_tokens": 0}}
                return ChatResponse(ok=True, body=body, routed="artifact",
                                    latency_ms=(time.perf_counter() - t0) * 1000,
                                    meta={"label": label, "sources": getattr(res, "sources", [])})

        # ② 缓存
        if self.cache is not None and req.cache:
            try:
                hit = self.cache.get(req)
            except Exception:  # noqa: BLE001
                hit = None
            if hit is not None:
                self.stats.cache_hits += 1
                self.stats.semantic_hits = int((self.cache.stats() or {}).get("semantic_hits", 0))
                self.stats.last_decision = f"cache:{hit.kind}"
                return ChatResponse(ok=True, body=hit.entry.body, routed=hit.entry.routed,
                                    cached=True, latency_ms=(time.perf_counter() - t0) * 1000)
            self.stats.cache_misses += 1
            if self.cache.isNegative(req):
                return ChatResponse(ok=False, routed="negative-cache",
                                    error="negative-cache: 近期同类请求失败，请稍后重试",
                                    latency_ms=(time.perf_counter() - t0) * 1000)

        # ③ 路由（唯一一份）
        bstate = self._budget_state(req.session)
        decision = self._decide(req, local_ready=local_ready, bstate=bstate)
        self.stats.last_decision = decision.target
        self.stats.last_reason = decision.reason

        # ④ 执行
        result: UpstreamResult | None = None
        routed = decision.target

        if decision.target not in ("local", "cloud"):
            # 路由层不该返回别的目标（工件已由上面处理）；出现即视为 cloud，避免误标
            decision = RouteDecision("cloud", f"未知目标 {decision.target!r} → cloud")
        if decision.target == "local":
            result = self._run_local(req, need_probe=(decision.meta or {}).get("needs_sprt_probe"))
            if result is not None and result.ok:
                txt = self._content_of(result)
                if _looks_degenerate(txt) and self.cloud.configured and not bstate.exhausted:
                    # 本地退化 → 升级云端
                    self.stats.fallback_count += 1
                    up = self._run_cloud(req)
                    if up is not None and up.ok:
                        result, routed = up, "local:degenerate→cloud"
            self.stats.local_count += 1 if routed.startswith("local") else 0
        else:
            result = self._run_cloud(req)
            # 上游偶发返回"成功但内容为空"（实测遇到过：HTTP 200、content 为 ''）。
            # 这不是网关的错，但直接把空回答交给用户等于失败，所以重试一次。
            #
            # **根因有两类，处理方式不同**：
            #   a) 偶发空包 → 同样参数重试即可；
            #   b) 推理模型把 `max_tokens` 全花在 reasoning 上 → content 必然为空，
            #      同参数重试一百次也是空。判据是 `completion_tokens >= max_tokens`。
            #      这类必须**放大 max_tokens** 再试（实测 max_tokens=48 时空答率 100%，
            #      512 时正常）。
            if (result is not None and result.ok
                    and not self._content_of(result).strip()):
                self.stats.empty_retry_count += 1
                usage = result.usage() or {}
                spent = int(usage.get("completion_tokens") or 0)
                burned = bool(req.max_tokens) and spent >= int(req.max_tokens)
                retry_req = req
                if burned and int(req.max_tokens) < 1024:
                    from dataclasses import replace as _replace
                    bigger = min(1024, max(256, int(req.max_tokens) * 4))
                    retry_req = _replace(req, max_tokens=bigger)
                    self.stats.max_tokens_raised = bigger
                retry = self._run_cloud(retry_req)
                if retry is not None and retry.ok and self._content_of(retry).strip():
                    result = retry
            if result is None or not result.ok:
                if local_ready:
                    self.stats.fallback_count += 1
                    fb = self._run_local(req)
                    if fb is not None and fb.ok:
                        result, routed = fb, "fallback:local"
            if routed.startswith("cloud"):
                self.stats.cloud_count += 1
                self._account(result, req.session)

        if result is None or not result.ok:
            err = (result.error if result is not None else "无可用后端")
            if self.cache is not None and req.cache:
                try:
                    self.cache.negative(req, cfg.cache_ttl_s)
                except Exception:  # noqa: BLE001
                    pass
            fail_meta: dict[str, Any] = {}
            assurance = self.assurance_meta()
            if assurance:
                fail_meta["assurance"] = assurance
            return ChatResponse(ok=False, routed=routed or "none", error=err,
                                latency_ms=(time.perf_counter() - t0) * 1000,
                                meta=fail_meta)

        # ⑤ 回填缓存
        if self.cache is not None and req.cache and routed.startswith("cloud") and result.body:
            try:
                self.cache.put(req, result.body, routed)
            except Exception:  # noqa: BLE001
                pass

        self.stats.last_ms = (time.perf_counter() - t0) * 1000
        if self.on_trace:
            try:
                self.on_trace({"ts": time.time(), "session": req.session, "routed": routed,
                               "reason": decision.reason, "latency_ms": self.stats.last_ms,
                               "usage": result.usage(), "code": result.code})
            except Exception:  # noqa: BLE001
                pass
        meta: dict[str, Any] = {"reason": decision.reason,
                                "attempts": result.attempts}
        assurance = self.assurance_meta()
        if assurance:
            meta["assurance"] = assurance
        return ChatResponse(ok=True, body=result.body or {}, routed=routed,
                            latency_ms=self.stats.last_ms, meta=meta)

    # ---------------------------------------------------------------- 子步骤
    def _budget_state(self, session: str) -> Any:
        if self.budget is None:
            return None
        try:
            return self.budget.state(session)
        except Exception:  # noqa: BLE001
            return None

    def _account(self, result: UpstreamResult | None, session: str) -> None:
        if self.budget is None or result is None:
            return
        u = result.usage()
        try:
            self.budget.account(
                prompt_tokens=int(u.get("prompt_tokens") or 0),
                completion_tokens=int(u.get("completion_tokens") or 0),
                cache_hit_tokens=int(u.get("prompt_cache_hit_tokens") or 0),
                wall_ms=result.latency_ms, session=session)
        except Exception:  # noqa: BLE001
            pass

    def _decide(self, req: ChatRequest, *, local_ready: bool, bstate: Any) -> RouteDecision:
        exhausted = bool(getattr(bstate, "exhausted", False))
        saving = bool(getattr(bstate, "saving", False))
        session_over = bool(getattr(bstate, "session_over", False))
        if self.router is not None:
            try:
                return self.router.decide(
                    req, self.cfg, local_ready=local_ready,
                    has_cloud=self.cloud.configured, budget_exhausted=exhausted,
                    budget_saving=saving, session_over=session_over)
            except TypeError:
                pass
            except Exception:  # noqa: BLE001
                pass
        # 降级：最小可用决策
        if req.force == "local":
            return RouteDecision("local", "force=local")
        if req.force == "cloud" and self.cloud.configured:
            return RouteDecision("cloud", "force=cloud")
        if not self.cloud.configured:
            return RouteDecision("local", "未配置云端")
        if exhausted:
            return RouteDecision("local", "预算耗尽")
        if local_ready and req.max_tokens <= self.cfg.local_max_out_tokens:
            return RouteDecision("local", f"max_tokens≤{self.cfg.local_max_out_tokens}")
        return RouteDecision("cloud", "默认")

    def _run_local(self, req: ChatRequest, need_probe: bool | None = None) -> UpstreamResult | None:
        body = {"messages": [m.to_dict() for m in req.messages],
                "max_tokens": req.max_tokens, "temperature": req.temperature}
        r = self.local_client.chat(body)
        if need_probe and self.router is not None and hasattr(self.router, "sprt"):
            try:
                ok = r.ok and not _looks_degenerate(self._content_of(r))
                verdict = self.router.sprt.update(ok)
                # 单次级联里，"continue"（证据不足）必须保守升级，不能当接受。
                # 这是 SPRT 的原始语义（Wald）；之前的 == "escalate" 判定把
                # "证据不足" 误当成本地可信，是 server 侧的 bug。
                if verdict != "accept" and self.cloud.configured:
                    return None      # 交给调用方升级
            except Exception:  # noqa: BLE001
                pass
        return r

    def _widen_retrieval(self, req: ChatRequest,
                         evidence: dict[str, float]) -> tuple[str, dict[str, float]] | None:
        """补救手段之一：把检索的 k 放大重查一次（比加 token 预算便宜得多）。

        返回 `(新的 mem_text, 新的 evidence)`；没检索到更多内容就返回 None，
        让升级链继续尝试下一种手段。
        """
        if not self.cfg.memory_enabled or self.memory is None:
            return None
        last_user = next((m.content for m in reversed(req.messages)
                          if getattr(m, "role", "") == "user"), "")
        if not last_user:
            return None
        factor = max(1.0, float(getattr(self.cfg, "sca_assurance_widen_factor", 2.0)))
        base_k = max(1, int(getattr(self.cfg, "memory_top_k", 4) or 4))
        try:
            # 三个旋钮一起松：条数 k、总分阈值、相关度门禁。
            # **不**碰 `overlap_chars ≥ 2` 那道底闸：它防的是"完全无字面重叠也
            # 硬凑一条"的噪声，松掉它就不是补救而是污染。所以如果连一个字都
            # 对不上，加宽检索救不回来——那说明缺的是**别的机制**（语义检索），
            # 不是阈值。
            wider = self.memory.retrieve_text(
                last_user, k=int(base_k * factor), session=req.session,
                min_score=0.0, min_relevance=0.0)
        except Exception:  # noqa: BLE001
            return None
        if not (wider or "").strip():
            return None
        new_evidence = dict(evidence)
        new_evidence["recall"] = 1.0
        self.sca_stats["retrieval_widened"] = {"k": int(base_k * factor),
                                               "chars": len(wider)}
        return wider, new_evidence

    def assurance_meta(self) -> dict[str, Any]:
        """本次请求的**上下文保证**结论，供响应透出（用户要能知道"上下文不够"）。

        为什么必须透出：`degraded` 只写进 `sca_stats` 等于没告诉任何人——
        调用方拿到一个看起来正常的回答，却不知道这个回答是在"缺 60% 记忆覆盖"
        的情况下生成的。可信度提示的前提是这件事**可被观测**。
        """
        esc = getattr(self, "sca_escalation", None)
        block = (self.sca_stats or {}).get("assurance") or {}
        if esc is None and not block:
            return {}
        out: dict[str, Any] = {}
        if block:
            out["coverage"] = block.get("coverage") or {}
            out["unmet"] = list(block.get("unmet") or [])
            out["required"] = list(block.get("required") or [])
            if block.get("widen_rounds"):
                out["widen_rounds"] = block["widen_rounds"]
        if esc is not None:
            out["action"] = esc.action.value
            out["degraded"] = bool(esc.degraded or esc.unmet)
            if esc.unmet:
                out["unmet"] = list(esc.unmet)
            out["reason"] = esc.reason
        return out

    def _run_cloud(self, req: ChatRequest) -> UpstreamResult | None:
        if not self.cloud.configured:
            return None
        # 组装逻辑统一在 _build_body（SCP / 瓦片 / 工具去重都在里面）
        body: dict[str, Any] = self._build_body(req, RouteDecision("cloud", "cloud"))
        # ⚠️ 拦结点必须在 `_build_body` **之后**：`sca_escalation` 是 SCA/保证层
        # 在 `_build_body` 内部算出来的，放在它前面检查时标记恒为 None（踩过）。
        # `local` 返回 None 让既有级联回退接管（本地可能更懂本地上下文）；
        # `refuse` 返回明确失败，别让模型拿着不够的上下文自信地编。
        esc = getattr(self, "sca_escalation", None)
        if esc is not None and esc.blocked:
            if esc.action.value == "refuse":
                return UpstreamResult(
                    ok=False, error=f"上下文覆盖不足，拒绝发云端：{esc.reason}")
            return None
        body["stream"] = False
        if self.cfg.supervisor_enabled:
            res = run_supervisor(self.cloud, body, self.control,
                                 max_rounds=max(1, int(self.cfg.supervisor_max_rounds)))
            self.supervisor_rounds = res.rounds
            self.supervisor_control_calls += res.control_calls
            if res.ok and res.body is not None:
                return UpstreamResult(ok=True, body=res.body, code=200,
                                      latency_ms=0.0, attempts=res.rounds)
            return UpstreamResult(ok=False, error=res.error or "supervisor failed")
        # 排障用：HELIX_DUMP_BODY=1 时把真正发出去的 body 落盘
        if os.environ.get("HELIX_DUMP_BODY") == "1":
            try:
                with open("/tmp/helix_sent_body.jsonl", "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(body, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return self.cloud.chat(body)

    @staticmethod
    def _content_of(r: UpstreamResult | None) -> str:
        if r is None or not r.body:
            return ""
        try:
            return str(r.body["choices"][0]["message"]["content"] or "")
        except (KeyError, IndexError, TypeError):
            return ""

    # ---------------------------------------------------------------- 流式

    def _sse(self, content: str, model: str, *, finish: str | None = None) -> bytes:
        chunk = {"id": "chatcmpl-helix", "object": "chat.completion.chunk",
                 "model": model or "helix",
                 "choices": [{"index": 0, "delta": {"content": content},
                              "finish_reason": finish}]}
        return ("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode()

    def stream_chat(self, req: ChatRequest, write: Callable[[bytes], Any]) -> None:
        """SSE 流式。写 `write(bytes)`。

        **设计决策（有意与参考实现不同）**：
          * 云端路由 → **真透传**上游 SSE（不缓冲，用户体验最好）；
          * 本地路由 → **先缓冲再校验再发**（本地本来快，且只有缓冲才能做退化检测与
            SPRT 探测。dsh-ago 的 `streamRoute` 直接透传，等于绕过所有质量检查）。
          * 工件/缓存命中 → 合成一个 SSE 事件。
        """
        t0 = time.perf_counter()
        model = req.model or "helix"
        try:
            # ① 工件层（仅分类任务）
            if self.artifact_layer is not None and _is_classification_request(req):
                try:
                    res = self.artifact_layer.resolve(req.prompt_text)
                except Exception:  # noqa: BLE001
                    res = None
                if res is not None and getattr(res, "hit", False):
                    self.stats.artifact_count += 1
                    self.stats.last_decision = "artifact"
                    write(self._sse(getattr(res, "label", ""), model))
                    write(self._sse("", model, finish="stop"))
                    write(b"data: [DONE]\n\n")
                    return
            # ② 缓存
            if self.cache is not None and req.cache:
                try:
                    hit = self.cache.get(req)
                except Exception:  # noqa: BLE001
                    hit = None
                if hit is not None:
                    self.stats.cache_hits += 1
                    self.stats.last_decision = f"cache:{hit.kind}"
                    text = self._content_of_dict(hit.entry.body)
                    write(self._sse(text, model))
                    write(self._sse("", model, finish="stop"))
                    write(b"data: [DONE]\n\n")
                    return

            # ③ 路由
            bstate = self._budget_state(req.session)
            decision = self._decide(req, local_ready=self.engine.status().running,
                                    bstate=bstate)
            if decision.target not in ("local", "cloud"):
                decision = RouteDecision("cloud", f"未知目标 {decision.target!r} → cloud")
            self.stats.last_decision = decision.target
            self.stats.last_reason = decision.reason

            body = self._build_body(req, decision)
            body["stream"] = True

            if decision.target == "local":
                # 缓冲 → 校验 → 一次性发出
                r = self.local_client.chat({**body, "stream": False})
                if r.ok and r.body:
                    text = self._content_of_dict(r.body)
                    if _looks_degenerate(text) and self.cloud.configured:
                        self.stats.fallback_count += 1
                        up = self._stream_cloud(body, write, model)
                        if up:
                            self.stats.last_ms = (time.perf_counter() - t0) * 1000
                            return
                    self.stats.local_count += 1
                    write(self._sse(text, model))
                    write(self._sse("", model, finish="stop"))
                    write(b"data: [DONE]\n\n")
                    self.stats.last_ms = (time.perf_counter() - t0) * 1000
                    return
                if self.cloud.configured:
                    self.stats.fallback_count += 1
                    if self._stream_cloud(body, write, model):
                        self.stats.last_ms = (time.perf_counter() - t0) * 1000
                        return
                write(self._sse("[本地不可用]", model, finish="stop"))
                write(b"data: [DONE]\n\n")
                return

            if self._stream_cloud(body, write, model):
                self.stats.cloud_count += 1
                self.stats.last_ms = (time.perf_counter() - t0) * 1000
                return
            # 云端失败 → 本地兜底
            r = self.local_client.chat({**body, "stream": False})
            self.stats.fallback_count += 1
            if r.ok and r.body:
                write(self._sse(self._content_of_dict(r.body), model))
            else:
                write(self._sse(f"[网关错误] {r.error or '无可用后端'}", model, finish="stop"))
            write(self._sse("", model, finish="stop"))
            write(b"data: [DONE]\n\n")
        except Exception as e:  # noqa: BLE001 - 流式里抛异常会让客户端悬挂
            try:
                write(self._sse(f"[网关异常] {type(e).__name__}: {e}", model, finish="stop"))
                write(b"data: [DONE]\n\n")
            except Exception:  # noqa: BLE001
                pass

    def _stream_cloud(self, body: dict[str, Any], write: Callable[[bytes], Any],
                      model: str) -> bool:
        """真透传上游 SSE。返回是否成功建立并完成。"""
        if not self.cloud.configured:
            return False
        resp = self.cloud.open_stream(body)
        if resp is None:
            return False
        try:
            while True:
                chunk = resp.read(4096)
                if not chunk:
                    break
                write(chunk)
            return True
        except Exception:  # noqa: BLE001 - 中途断开：已发出的部分保留，不再补错误
            return True
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _content_of_dict(body: dict[str, Any]) -> str:
        try:
            return str(body["choices"][0]["message"]["content"] or "")
        except (KeyError, IndexError, TypeError):
            return ""

    def _apply_sca(self, req: ChatRequest, body: dict[str, Any],
                   mem_text: str) -> bool:
        """用 SCA 管线塑形上下文。返回 memory 瓦片是否已处理记忆。"""
        from .sca import pipeline as sca_pipeline
        from .sca.adapters import METAS, PRESET_ALIASES, request_to_ir
        from .sca.compose import mass_of as _mass_of
        from .sca.compose import compose

        # IR 必须**先**建：收益要按本次请求的真实规模缩放（`TileMeta.gain_at`），
        # 而这个规模（消息 + 工具 schema）只有 IR 知道。
        ir = request_to_ir(req)
        # 短上下文可选跳过（实测：短任务省 91% 计费 token 但慢 0.3–0.5s，
        # 长任务两头都赢）。用**真实** token 数判断，不用字符近似。
        floor_tokens = float(getattr(self.cfg, "sca_min_context_tokens", 0.0) or 0.0)
        if floor_tokens > 0 and ir.context_tokens < floor_tokens:
            self.sca_stats = {"skipped": "short-context",
                              "context_tokens": ir.context_tokens,
                              "floor": floor_tokens}
            self.sca_applied = False
            return False
        # 稳定前缀的真实规模 = 工具 schema（线上排在消息之前）+ pinned 单元
        # （system）。配置里的 `sca_prefix_tokens` 只是个兜底下限：真实请求的
        # 前缀中位 26 万字符 ≈ 13 万 token，用 1000 会把破前缀罚算成 900，
        # 差两个数量级，等价于"破前缀不要钱"。
        measured_prefix = (float(ir.tools_tokens)
                           + float(sum(u.tokens for u in ir.pinned_units())))
        # 以 IR **实测**为准；配置值只在实测为 0 时作为兜底（历史遗留的保守下限）。
        prefix_tokens = measured_prefix or float(
            getattr(self.cfg, "sca_prefix_tokens", 0.0) or 0.0)
        mode = (self.cfg.sca_mode or "auto").strip().lower()
        sel = None
        if mode == "auto":
            sel = compose(METAS.values(),
                          budget_tokens=float(self.cfg.sca_token_budget),
                          max_local_ms=float(self.cfg.sca_max_local_ms),
                          prefix_tokens=prefix_tokens,
                          prefix_horizon=float(getattr(
                              self.cfg, "sca_prefix_horizon", 1.0)),
                          cache_weight=_effective_cache_weight(self.cfg),
                          context_tokens=float(ir.context_tokens),
                          mass=_mass_of(ir),
                          max_fact_loss=float(getattr(
                              self.cfg, "sca_max_fact_loss", 1.0)))
            known = set(self.sca_registry.names())
            names = [n for n in sel.names if n in known]
            self.sca_stats = {"mode": "auto", "theta": round(sel.shadow_price, 3),
                              "reasons": sel.reasons[:10]}
        else:
            names = [n for n in PRESET_ALIASES.get(mode, ())
                     if n in self.sca_registry.names()]
            self.sca_stats = {"mode": mode}

        # ── 保证层（第一目标）：先把覆盖率下限满足掉，再让它吃掉一部分预算 ──
        assurance_plan = None
        required = tuple(getattr(self.cfg, "sca_assurance_required", ()) or ())
        if required:
            from .sca.assurance import select_assurance
            total_budget = float(self.cfg.sca_token_budget)
            # 用**账面**消耗算剩余预算：`sel.cost.tokens` 里含破前缀机会成本，
            # 拿它去扣预算会把保证层直接算成 0（量级差几个数量级）。
            used = float(getattr(sel, "book_tokens", 0.0)) if sel is not None else 0.0
            slice_budget = min(float(getattr(self.cfg, "sca_assurance_budget",
                                             total_budget)),
                               max(0.0, total_budget - used))
            # 证据：检索到片段才算"能保证召回"，否则 `memory` 声称的 0.7 是自欺
            evidence = {"recall": 1.0 if (mem_text or "").strip() else 0.0}
            min_cov = float(getattr(self.cfg, "sca_assurance_min_coverage", 0.0))
            assurance_plan = select_assurance(
                METAS.values(), required=required, budget_tokens=slice_budget,
                min_coverage=min_cov, evidence=evidence)
            # ── 覆盖率不达标 → 升级（不能明知上下文不够还硬发）──
            from .sca.escalation import (EscalationPolicy, UnmetAction, decide)
            policy = EscalationPolicy.from_config(self.cfg)
            widened = slice_budget
            widen_round = 0
            remedies_tried: list[str] = []
            # 补救预算按**手段数**算，不是按轮次：否则便宜的 `retrieval` 一旦
            # 应用就吃掉了唯一一轮，再也没机会试 `budget`（踩过）。
            max_applied = max(1, policy.max_widen_rounds) * max(
                1, len(policy.remedies))
            # `widen_round=0` 表示"还在不达标、继续要一轮"；**上限由本循环掌握**
            # （按手段数算）。把轮数交给 `decide` 会让它在第一轮后就收敛成终态，
            # 于是后面的手段永远轮不到（踩过）。
            esc = decide(assurance_plan, policy=policy, budget=widened,
                         widen_round=0)
            while esc.action is UnmetAction.WIDEN and widen_round < max_applied:
                widen_round += 1
                applied = ""
                for remedy in policy.remedies:
                    if remedy in remedies_tried:
                        continue
                    if remedy == "retrieval":
                        # 多查几条记忆：几乎免费，先用它而不是先加预算
                        bigger = self._widen_retrieval(req, evidence)
                        if bigger:
                            mem_text, evidence = bigger
                            remedies_tried.append(remedy)
                            applied = remedy
                            break
                    elif remedy == "budget":
                        widened = esc.widened_budget
                        remedies_tried.append(remedy)
                        applied = remedy
                        break
                if not applied:
                    break
                assurance_plan = select_assurance(
                    METAS.values(), required=required, budget_tokens=widened,
                    min_coverage=min_cov, evidence=evidence)
                esc = decide(assurance_plan, policy=policy, budget=widened,
                             widen_round=0)
            if esc.action is UnmetAction.WIDEN:
                # 手段用完仍未达标 → 收敛成终态（照发并标 degraded / local / refuse）
                esc = decide(assurance_plan, policy=policy, budget=widened,
                             widen_round=max(1, policy.max_widen_rounds))
            self.sca_escalation = esc
            names = list(dict.fromkeys(list(names) + assurance_plan.names))
            self.sca_stats["assurance"] = {
                "required": list(required),
                "selected": assurance_plan.names,
                "coverage": {k: round(v, 3)
                             for k, v in assurance_plan.coverage.items()},
                "unmet": assurance_plan.unmet,
                "cost_tokens": round(assurance_plan.cost_tokens, 1),
                "widen_rounds": widen_round,
                "remedies": remedies_tried,
                "evidence": {k: round(v, 2) for k, v in evidence.items()},
                "achievable": {k: round(v, 3)
                               for k, v in assurance_plan.achievable.items()},
                "warnings": assurance_plan.warnings,
                "reasons": assurance_plan.reasons[:6],
            }
            self.sca_stats["escalation"] = {
                "action": esc.action.value,
                "blocked": esc.blocked,
                "degraded": esc.degraded,
                "unmet": list(esc.unmet),
                "reason": esc.reason,
            }

        ctx = {"request": req, "tiles": names,
               "target_chars": self.cfg.context_target_chars,
               "memory_text": mem_text}
        rr = sca_pipeline.run(ir, names, self.sca_registry, ctx)
        body["messages"] = rr.ir.to_messages()
        self.sca_applied = True
        self.stats.last_tiles = ",".join(rr.executed)[:200]
        self.sca_stats.update({
            "executed": rr.executed, "skipped": rr.skipped[:8],
            "errors": rr.errors,
            "tokens_before": rr.tokens_before, "tokens_after": rr.tokens_after,
            "prefix_broken_by": rr.prefix_broken_by,
            "prefix_preserved": rr.prefix_before == rr.prefix_after,
        })
        return "memory" in rr.executed

    def _build_body(self, req: ChatRequest, decision: RouteDecision) -> dict[str, Any]:
        """把请求组装成上游 payload（记忆 → SCP/瓦片 → 工具去重）。流式与非流式共用。

        顺序有讲究：
          1. **先检索记忆**——它要被 SCP 的 delta 用到，必须在建帧之前算好；
             （之前放在建帧之后，NameError 被 except 吞掉，记忆注入静默失效）
          2. 再 SCP 或瓦片；
          3. 最后工具去重（改的是最终 messages）。
        """
        body: dict[str, Any] = {
            "messages": [m.to_dict() for m in req.messages],
            "max_tokens": req.max_tokens, "temperature": req.temperature,
        }
        if req.model:
            body["model"] = req.model
        cm = self.cfg.context_mode
        use_scp = (cm == "scp") or (cm == "auto" and
                                    (len(req.messages) > 8 or req.total_chars > 2000))
        last_user = next((m.content for m in reversed(req.messages)
                          if m.role == "user"), "")

        # ── ① 记忆检索（命中片段只进增量包，不进稳定前缀）──────────────
        mem_text = ""
        if self.cfg.memory_enabled:
            # ⚠️ **先检索、后写入**。反过来的话，本轮的提问会被写进记忆再被检索
            # 回来，于是"相关记忆"里出现问题本身：既浪费 token，又让
            # `evidence["recall"]` 被"自己命中自己"满足——证据门禁直接失效
            # （端到端冒烟里看到的：`## 相关记忆 - [user] 项目代号是什么？`）。
            try:
                mem_text = self.memory.retrieve_text(
                    last_user, k=max(1, int(self.cfg.memory_top_k)),
                    session=req.session)
                self.memory.add_turn(req.session, req.messages, importance=0.5)
            except Exception:  # noqa: BLE001
                mem_text = ""

        # ── ② SCP 或瓦片 ───────────────────────────────────────────
        if use_scp:
            try:
                self.scp.observe_messages(req.messages)
                names = [str(((t or {}).get("function") or {}).get("name") or "")
                         for t in (req.tools or [])]
                frame = self.scp.build(req.messages, task=last_user,
                                       tool_names=[n for n in names if n],
                                       tools=req.tools,
                                       facts_only=self.cfg.scp_facts_only,
                                       memory_text=mem_text)
                body["messages"] = frame.messages
                self.scp_builds += 1
                self.scp_stable_chars = frame.stable_chars
                self.scp_delta_chars = frame.delta_chars
                self.stats.last_tiles = f"scp:{'facts' if frame.facts_only else 'summary'}"
            except Exception:  # noqa: BLE001
                pass
        if req.tools:
            body["tools"] = req.tools
        memory_in_sca = False
        if self.cfg.sca_enabled and self.sca_registry is not None and not use_scp:
            try:
                memory_in_sca = self._apply_sca(req, body, mem_text)
            except Exception as e:  # noqa: BLE001 - SCA 故障必须回退，不能拖垮请求
                self.sca_error = f"{type(e).__name__}: {e}"
                self.sca_applied = False
        if not self.sca_applied and self._tiles_run is not None and not use_scp:
            try:
                from .contract import TileContext
                tiles = self.cfg.effective_tiles()
                if self._tiles_ordered is not None:
                    tiles, _w = self._tiles_ordered(tiles)
                ctx = TileContext(request=req, tiles=tiles,
                                  target_chars=self.cfg.context_target_chars)
                new_req = self._tiles_run(req, ctx)
                body["messages"] = [m.to_dict() for m in new_req.messages]
                self.stats.last_tiles = ",".join(tiles)
            except Exception:  # noqa: BLE001
                pass

        # 非 SCP 路径：记忆作为**尾部 user 消息**追加（尾部不破坏前缀缓存）
        if mem_text and not use_scp and not memory_in_sca:
            body["messages"] = list(body["messages"]) + [
                {"role": "user", "content": mem_text}]
            self.stats.last_tiles = (self.stats.last_tiles + "+mem").lstrip("+")

        # ── ③ 工具结果去重 ─────────────────────────────────────────
        try:
            msgs, dstats = dedupe_tool_results(body["messages"], cache=self.toolcache)
            if dstats.deduped:
                body["messages"] = msgs
                self.tool_dedupe["deduped"] += dstats.deduped
                self.tool_dedupe["saved_chars"] += dstats.saved_chars
        except Exception:  # noqa: BLE001
            pass
        # 观测：最终真正送出去的条数（排查"压缩了却没送出去"这类问题）
        self.sca_stats["sent_msgs"] = len(body["messages"])
        self.sca_stats["sent_chars"] = sum(
            len(m.get("content") or "") for m in body["messages"])
        return body

    # ---------------------------------------------------------------- 控制面
    def config_dict(self) -> dict[str, Any]:
        return self.cfg.to_dict()

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        merged = {**self.cfg.to_dict(), **(patch or {})}
        warn: list[str] = []
        new = GatewayConfig.from_dict(merged, warnings=warn)
        problems = new.validate()
        if problems:
            return {"ok": False, "error": "配置非法", "problems": problems}
        self.cfg = new
        try:
            save_config(new)
        except OSError as e:
            warn.append(f"落盘失败: {e}")
        self.cloud = CloudClient(new.cloud_url, new.cloud_key)
        self.local_client = LocalClient(self.engine)
        return {"ok": True, "config": new.to_dict(), "warnings": warn}

    def stats_dict(self) -> dict[str, Any]:
        d = self.stats.to_dict()
        d["mode"] = self.cfg.mode
        d["tiles"] = self.cfg.tiles
        d["engine"] = self.engine.status().to_dict()
        d["cloudConfigured"] = self.cloud.configured
        d["modules"] = {
            "tiles": self._tiles_run is not None,
            "cache": self.cache is not None,
            "router": self.router is not None,
            "budget": self.budget is not None,
            "plan": self.plan is not None,
            "artifact": self.artifact_layer is not None,
        }
        d["tool_dedupe"] = dict(self.tool_dedupe)
        d["sca"] = {"enabled": bool(self.cfg.sca_enabled),
                    "mode": self.cfg.sca_mode,
                    "registry": (len(self.sca_registry.names())
                                 if self.sca_registry is not None else 0),
                    "applied": self.sca_applied,
                    "error": self.sca_error,
                    **{k: v for k, v in self.sca_stats.items() if k != "reasons"}}
        try:
            d["memory"] = self.memory.stats()
        except Exception:  # noqa: BLE001
            pass
        d["supervisor"] = {"enabled": self.cfg.supervisor_enabled,
                           "rounds": self.supervisor_rounds,
                           "controlCalls": self.supervisor_control_calls,
                           "audit": len(self.control.audit.recent())}
        d["scp"] = {"builds": self.scp_builds, "stable_chars": self.scp_stable_chars,
                    "delta_chars": self.scp_delta_chars,
                    "facts": len(self.scp.facts),
                    "context_mode": self.cfg.context_mode}
        if self.cache is not None:
            try:
                d["cache"] = self.cache.stats()
            except Exception:  # noqa: BLE001
                pass
        if self.budget is not None:
            try:
                st = self.budget.state("default")
                d["budget"] = st.__dict__ if hasattr(st, "__dict__") else st
            except Exception:  # noqa: BLE001
                pass
        return d


# ---------------------------------------------------------------- HTTP 层


def _assurance_headers(resp: Any) -> dict[str, str]:
    """把保证层结论变成响应头（`ChatResponse` 版本）。"""
    meta = (getattr(resp, "meta", None) or {}).get("assurance") or {}
    return _headers_from(meta)


def gw_assurance_headers(gw: "Gateway") -> dict[str, str]:
    """流式响应没有 JSON meta 可放，只能靠头——否则丢了这条信息。"""
    try:
        return _headers_from(gw.assurance_meta())
    except Exception:  # noqa: BLE001
        return {}


def _headers_from(assurance: dict) -> dict[str, str]:
    """只在**有问题**时才加诊断头：正常响应不该被诊断信息污染。

    （否则每一条成功的响应都多几个 header，抓包和日志都变噪音。）
    """
    if not assurance:
        return {}
    unmet = [str(u) for u in (assurance.get("unmet") or [])]
    degraded = bool(assurance.get("degraded")) or bool(unmet)
    if not degraded:
        return {}
    out: dict[str, str] = {"X-Helix-Degraded": "1"}
    if unmet:
        # 头必须是 ASCII 且无逗号歧义，能力名本来就是标识符
        out["X-Helix-Unmet"] = ",".join(unmet)
    cov = assurance.get("coverage") or {}
    if cov:
        out["X-Helix-Coverage"] = ",".join(
            f"{k}={float(v):.2f}" for k, v in sorted(cov.items()))
    return out

def make_handler(gw: Gateway) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # 静音，避免刷屏
            return

        # -- 工具 --------------------------------------------------
        def _send(self, code: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
            payload = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(payload)

        def _stream(self, gw: "Gateway", req: "ChatRequest") -> None:
            """SSE 响应：先写头，再逐块写。无 Content-Length + Connection: close。"""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            for k, v in gw_assurance_headers(gw).items():
                self.send_header(k, v)
            self.end_headers()
            self.close_connection = True
            try:
                gw.stream_chat(req, self.wfile.write)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _body(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            try:
                return json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                return {}

        # -- 路由 --------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            if path in ("/health", "/healthz"):
                return self._send(200, {"ok": True, "engine": gw.engine.status().to_dict()})
            if path == "/v1/models":
                data = [{"id": m, "object": "model", "owned_by": "local"}
                        for m in gw.engine.list_models()]
                if gw.cloud.configured:
                    data.append({"id": "cloud", "object": "model", "owned_by": "cloud"})
                return self._send(200, {"object": "list", "data": data})
            if path in ("/llm/gateway/stats", "/stats"):
                return self._send(200, gw.stats_dict())
            if path == "/llm/config":
                return self._send(200, gw.config_dict())
            if path == "/llm/memory":
                return self._send(200, {"ok": True, "stats": gw.memory.stats(),
                                        "q": self.path.split("q=")[-1] if "q=" in self.path else ""})
            if path == "/llm/local/status":
                return self._send(200, {"ok": True, "state": gw.control.status()})
            if path == "/llm/plan":
                plan = gw.plan.list() if gw.plan is not None else []
                return self._send(200, {"ok": True, "plan": plan})
            return self._send(404, {"ok": False, "error": f"unknown path {path}"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            body = self._body()
            if path == "/v1/chat/completions":
                req = ChatRequest.from_dict(body)
                if not req.messages:
                    return self._send(400, {"ok": False, "error": "messages 不能为空"})
                if req.stream:
                    return self._stream(gw, req)
                resp = gw.chat(req)
                return self._send(200 if resp.ok else 502, resp.to_dict(),
                                  _assurance_headers(resp))
            if path == "/llm/config":
                return self._send(200, gw.update_config(body))
            if path == "/llm/memory":
                return self._send(200, {"ok": True, "stats": gw.memory.stats(),
                                        "q": self.path.split("q=")[-1] if "q=" in self.path else ""})
            if path == "/llm/local/status":
                return self._send(200, {"ok": True, "state": gw.control.status()})
            if path == "/llm/memory":
                action = str(body.get("action") or "add")
                if action == "clear":
                    gw.memory.clear()
                    return self._send(200, {"ok": True, "stats": gw.memory.stats()})
                if action == "retrieve":
                    txt = gw.memory.retrieve_text(str(body.get("query") or ""),
                                                  k=int(body.get("k") or 6))
                    return self._send(200, {"ok": True, "text": txt})
                if action == "cluster":
                    cl = gw.memory.build_clusters()
                    return self._send(200, {"ok": True, "clusters": len(cl)})
                gw.memory.add_episode(str(body.get("session") or "default"),
                                      str(body.get("role") or "user"),
                                      str(body.get("text") or ""),
                                      importance=float(body.get("importance") or 0.5))
                return self._send(200, {"ok": True, "stats": gw.memory.stats()})
            if path == "/llm/local/control":
                action = str(body.get("action") or "")
                if not action:
                    return self._send(400, {"ok": False, "error": "缺少 action"})
                return self._send(200, gw.control.apply(action, body))
            if path == "/llm/plan":
                if gw.plan is None:
                    return self._send(503, {"ok": False, "error": "plan 模块未装载"})
                action = str(body.get("action") or "add")
                if action == "clear":
                    gw.plan.clear()
                    return self._send(200, {"ok": True, "plan": []})
                if action == "add":
                    gw.plan.add(str(body.get("kind") or "note"), str(body.get("text") or ""))
                return self._send(200, {"ok": True, "plan": gw.plan.list()})
            return self._send(404, {"ok": False, "error": f"unknown path {path}"})

    return Handler


def serve(gw: Gateway, *, host: str = "127.0.0.1", port: int = 8137) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), make_handler(gw))
    srv.daemon_threads = True
    return srv
