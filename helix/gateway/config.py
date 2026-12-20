"""网关配置：模式、瓦片、预算、缓存参数。持久化为 JSON（单文件，可 diff、可回滚）。

与 dsh-ago 的差异：
  * dsh-ago 用 SharedPreferences 的 30 多个 `cfg.*` 键，且 `loadConfig` 里有非局部 `return`
    （第 1373 行），fresh install 时后面的键全被跳过。
  * 这里改成**一个 JSON 文件 + 显式字段白名单**：缺字段用默认值，多余字段忽略并告警，
    不存在"提前 return"这种隐式短路。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from .contract import PRESET_TILES, TILE_NAMES

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[1] / "data" / "gateway" / "config.json"

MODES = ("auto", "cache", "memory", "compress", "frugal", "lean", "chat", "local", "hybrid", "custom")
RESIDENCY = ("off", "ondemand", "always")


@dataclass
class GatewayConfig:
    # -- 模式与瓦片 ----------------------------------------------------
    mode: str = "auto"
    #: 上下文策略：auto（短直发 / 长走 SCP）| direct（永远原样）| scp（永远走协议）
    context_mode: str = "auto"
    #: SCP facts-only：不跑本地摘要，只发「稳定前缀 + 当前任务」（实测 8.0× / 0.3s）
    scp_facts_only: bool = True
    tiles: list[str] = field(default_factory=list)
    local_residency: str = "ondemand"    # off | ondemand | always

    # -- 会话规模阈值（决定 auto 选 lean 还是 hybrid/frugal）------------
    long_session_msgs: int = 8
    long_session_chars: int = 2000
    context_target_chars: int = 1200

    # -- 预算（0 = 不限）----------------------------------------------
    budget_tokens: int = 0
    budget_usd: float = 0.0
    budget_wall_ms: int = 0
    price_in_per_m: float = 0.27
    price_out_per_m: float = 1.10
    tokens_per_min: int = 0

    # -- 缓存 ----------------------------------------------------------
    cache_enabled: bool = True
    cache_ttl_s: int = 600
    cache_max: int = 32
    semantic_enabled: bool = True
    semantic_min_sim: float = 0.92
    semantic_margin: float = 0.04
    semantic_verify_polarity: bool = True

    # -- SCA（共享上下文代数）------------------------------------------
    sca_enabled: bool = True
    #: auto = 用 compose 求解；其它值 = PRESET_ALIASES 里的名字
    sca_mode: str = "auto"
    #: 单请求的等效 token 预算（FORM/FETCH 的净消耗上限）
    sca_token_budget: float = 512.0
    sca_max_local_ms: float = 0.0
    #: 稳定前缀规模，用于折算"打破前缀缓存"的罚
    sca_prefix_tokens: float = 1000.0
    #: 破前缀缓存罚的摊薄轮数（**只对幂等改写生效**，见 `TileMeta.amortizes`）。
    #:
    #: 实测（34 条真实会话、2,770 个真实请求，经验生存曲线估
    #: E[剩余轮数 | 已跑 t 轮]）：
    #:   已跑 5 轮 ≈ 132，20 轮 ≈ 117，40 轮 ≈ 123，80 轮 ≈ 213，150 轮 ≈ 283
    #:   无条件中位 94，请求加权均值 199，会话级均值 40
    #: 分布是双峰的（日常对话会话 ~35 轮，自治长跑会话 200–800 轮），
    #: 所以取 96（≈ 中位）作为默认，而不是那个被长会话拉高的均值。
    sca_prefix_horizon: float = 96.0
    #: 云端前缀**命中率**（0..1）。用于把"名义折扣"折成"实际折扣"：
    #:   有效折扣 w_eff = 1 + (w − 1)·命中率
    #:
    #: 为什么必须有这个数：`cache_weight=10` 只在**真的命中**时才值钱。
    #: 实测中位请求上，改写历史的临界点是 `w* ≈ 7.7`——按 w=10 算净亏，
    #: 按"命中率 0 的冷请求"（w_eff=1）算又是纯赚 11 万。同一套瓦片，
    #: 冷热两类请求的正确答案相反，所以命中率不能当成常数 1。
    #:
    #: **实测值 0.97**（`helix/tools/probe_cache.py`，DeepSeek-v4.1-flash，
    #: 上游返回 `usage.prompt_tokens_details.cached_tokens`）：
    #:
    #:   场景                      prompt  cached  命中率
    #:   冷启动（首轮）               2,058       0    0.0%
    #:   正常多轮（尾部只增长）        2,237   2,048   91.6%
    #:   再下一轮                    2,249   2,176   96.8%
    #:   **只在尾部追加记忆块**        2,258   2,176   **96.4%（cached 不降 → 不破）**
    #:   **历史压成一句摘要**          1,957       0   **0.0%（全废）**
    #:   同一摘要再发一次             1,957   1,920   98.1%
    #:
    #: 稳定多轮会收敛到 ≈ 96.8%：尾部恒定有约 64 token（≈ 块粒度）必然未命中，
    #: 所以上限是 `1 − 64/prompt_tokens`（12.7 万 token 的中位请求 ≈ 99.95%）。
    sca_cache_hit_rate: float = 0.97
    #: 保证层（`sca.assurance`）要保证的**上下文覆盖名**。空 = 不启用保证层。
    #:
    #: ⚠️ 与 `capability.Capability` 不是一回事，**不要合并**：
    #:   这里 = "本轮提示里必须出现哪些信息"（质量问题，覆盖率 0..1）；
    #:   那边 = "进程能碰什么路径/host/二进制/系统调用"（安全问题，集合运算）。
    #: 两者只是名字撞了。
    #:
    #: 为什么需要独立一层：`facts`/`plan`/`memory` 花 token 换**质量**
    #: （事实在场、计划可见、记忆召回），在 token 口径下永远是净亏，
    #: 会被 `compose` 的净亏规则永久判死。用词法序处理：
    #:   第一目标 = 满足这里的覆盖率下限（保证层，按覆盖率/token 贪心）
    #:   第二目标 = 在**剩余**预算下最大化 token 净收益（compose）
    #: 这样不需要给"一次召回值多少 token"编任何汇率，两级各用本来的单位。
    sca_assurance_required: tuple[str, ...] = ("recall",)
    #: 保证层可以从总预算里切走多少 token（**显式的预算切分**，而不是隐含系数）。
    sca_assurance_budget: float = 256.0
    #: 覆盖率下限。0 = 预算内能覆盖多少覆盖多少；>0 时低于它**触发升级**
    #: （见 `sca.scalation`）。0.6 = "希望有六成把握能召回相关历史"。
    sca_assurance_min_coverage: float = 0.6
    #: 覆盖未达标时做什么：ignore / widen / local / refuse
    #:
    #: * `widen`（默认）：先扩大保证层预算再选一轮，仍不足则照发并标记 degraded；
    #: * `local`：不发云端，改走本地（本地更懂本地上下文）；
    #: * `refuse`：拒发，并告诉调用方缺哪项能力；
    #: * `ignore`：记录后照发（旧行为）。
    #:
    #: 默认不选 `refuse`：覆盖率下限是**策略**不是物理约束，达不到也常常能答对，
    #: 强行拒绝会把可用性打没。
    sca_unmet_action: str = "widen"
    #: `widen` 的预算放大倍数与最多补救轮数。
    sca_assurance_widen_factor: float = 2.0
    sca_assurance_max_widen_rounds: int = 1
    #: 补救手段顺序：先 `retrieval`（多查几条记忆，几乎免费）
    #: 再 `budget`（实打实多花 token）。
    sca_unmet_remedies: tuple[str, ...] = ("retrieval", "budget")
    #: 允许的最大**实测事实丢失率**（0..1）。`middle` 实测 1.0（长任务中段事实全丢），
    #: `scp` 实测 0.0（事实表保住）。默认 0.3 = 拒绝会丢事实的压缩。
    #:
    #: 为什么这是默认值而不是"不设限"：丢了事实的压缩不是省钱，是**白花钱**——
    #: 用户得重问一遍，整段 prompt 的 token 全废。实测那次 21,122 token 换来的
    #: 是一个错误答案，而 76 token 的 SCP 答对了。
    sca_max_fact_loss: float = 0.3
    #: 上下文小于这个 token 数就**跳过 SCA**（0 = 不跳过）。
    #:
    #: 实测依据（n=12，见 `docs/BENCH-RESULTS.md` 第 3b 节）：短任务（~2.9K token）
    #: 上 SCA 省 91.5% 计费 token，但 p50 延迟从 1741ms 涨到 2251ms——
    #: 因为直传的 2816/2900 token 命中缓存（预填几乎免费），而压缩后的 103 token
    #: 没有可复用前缀，仍要付固定的请求开销。长任务则两头都赢（省 99.4% 且快 1.8×）。
    #: 所以这是个**取舍开关**：交互式短问答可以设 8000，批量任务保持 0。
    sca_min_context_tokens: float = 0.0

    # -- 记忆分层 ------------------------------------------------------
    memory_enabled: bool = True
    memory_top_k: int = 6
    memory_cluster_size: int = 6

    # -- 监督者（云端深控本地）-----------------------------------------
    supervisor_enabled: bool = False
    supervisor_max_rounds: int = 6   # dsh-ago 用 4；真实模型常多调一轮，给到 6

    # -- 路由 ----------------------------------------------------------
    route_policy: str = "sprt"           # off | sprt | bandit
    router_enabled: bool = False
    local_max_out_tokens: int = 256      # 超过则判为非交互级，走云端

    # -- 压缩 ----------------------------------------------------------
    compress_algo: str = "legacy"        # legacy | submod | qaware
    compress_verify: bool = True
    compress_verify_min_ratio: float = 0.6

    # -- 端点 ----------------------------------------------------------
    cloud_url: str = ""
    cloud_key: str = ""
    local_url: str = "http://127.0.0.1:8080/v1"
    embed_url: str = ""                  # 空则用 local_url 的 /embeddings
    embed_model: str = "bge-small-zh-q8.gguf"

    # -- 观测 ----------------------------------------------------------
    trace_enabled: bool = False

    # -- 校验与序列化 --------------------------------------------------
    _KNOWN = None

    def validate(self) -> list[str]:
        """返回问题列表（空 = 合法）。不抛异常，由调用方决定怎么处理。"""
        problems: list[str] = []
        if self.mode not in MODES:
            problems.append(f"mode={self.mode!r} 不在 {MODES}")
        if self.context_mode not in ("auto", "direct", "scp"):
            problems.append(f"context_mode={self.context_mode!r} 不在 ('auto','direct','scp')")
        if self.local_residency not in RESIDENCY:
            problems.append(f"local_residency={self.local_residency!r} 不在 {RESIDENCY}")
        bad = [t for t in self.tiles if t not in TILE_NAMES]
        if bad:
            problems.append(f"未知瓦片 {bad}（允许：{TILE_NAMES}）")
        if self.route_policy not in ("off", "sprt", "bandit"):
            problems.append(f"route_policy={self.route_policy!r} 非法")
        if self.cache_max < 0 or self.cache_ttl_s < 0:
            problems.append("cache_max/cache_ttl_s 不能为负")
        if not (0.0 <= self.semantic_min_sim <= 1.0):
            problems.append("semantic_min_sim 必须在 [0,1]")
        if not (0.0 <= self.semantic_margin <= 0.5):
            problems.append("semantic_margin 必须在 [0,0.5]")
        # 保证层的"必需能力"必须**有瓦片能声明它**，否则这条配置永远达不成、
        # 系统会永久显示降级而没人知道为什么。这一类配置错误应该在启动时就喊出来。
        #
        # （这也是"两处各写一份必需能力声明"问题的实际解法：不合并结构——
        #  `capability` 管操作面、`assurance` 管上下文覆盖，两条轴不可比——
        #  而是在启动期做**一致性校验**，让不一致无法悄悄存在。）
        if self.sca_assurance_required:
            declared: set[str] = set()
            try:
                from .sca.adapters import METAS
                for meta in METAS.values():
                    declared.update(getattr(meta, "assures", ()) or ())
            except Exception:  # noqa: BLE001 - 校验不该因导入失败而崩
                declared = set()
            if declared:
                missing = [c for c in self.sca_assurance_required
                           if c not in declared]
                if missing:
                    problems.append(
                        f"sca_assurance_required 里的 {missing} 没有任何瓦片声明能保证"
                        f"（现有：{sorted(declared)}）——这会导致永久降级")
        if not (0.0 <= self.sca_assurance_min_coverage <= 1.0):
            problems.append("sca_assurance_min_coverage 必须在 [0,1]")
        if self.sca_unmet_action not in ("ignore", "widen", "local", "refuse"):
            problems.append(
                f"sca_unmet_action={self.sca_unmet_action!r} 不在 "
                f"('ignore','widen','local','refuse')")
        if self.sca_cache_hit_rate < 0.0 or self.sca_cache_hit_rate > 1.0:
            problems.append("sca_cache_hit_rate 必须在 [0,1]")
        if self.sca_min_context_tokens < 0:
            problems.append("sca_min_context_tokens 不能为负（0 = 不跳过）")
        return problems

    def effective_tiles(self) -> list[str]:
        """当前请求该用哪些瓦片。

        custom → 用配置的 tiles；auto → 由调用方（router）动态决定；
        其他预设 → 查表；未知 → (prefix, cache)。
        """
        if self.mode == "custom" and self.tiles:
            return list(self.tiles)
        preset = PRESET_TILES.get(self.mode)
        if preset:
            return list(preset)
        return list(PRESET_TILES["cache"])

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("_KNOWN", None)
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, warnings: list[str] | None = None) -> "GatewayConfig":
        """从 dict 构造；未知键写进 warnings，类型不符的键忽略并告警。"""
        known = {f.name: f for f in fields(cls) if f.name != "_KNOWN"}
        kw: dict[str, Any] = {}
        for k, v in (raw or {}).items():
            f = known.get(k)
            if f is None:
                if warnings is not None:
                    warnings.append(f"忽略未知配置键 {k!r}")
                continue
            try:
                if f.type in ("int", int):
                    kw[k] = int(v)
                elif f.type in ("float", float):
                    kw[k] = float(v)
                elif f.type in ("bool", bool):
                    kw[k] = bool(v)
                elif f.type.startswith("list"):
                    kw[k] = [str(x) for x in (v or [])]
                else:
                    kw[k] = str(v)
            except (TypeError, ValueError):
                if warnings is not None:
                    warnings.append(f"配置键 {k!r} 类型不符（{type(v).__name__}），用默认值")
        return cls(**kw)


def load_config(path: str | Path | None = None) -> tuple[GatewayConfig, list[str]]:
    p = Path(path or DEFAULT_CONFIG_PATH)
    warnings: list[str] = []
    if not p.exists():
        return GatewayConfig(), warnings
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        warnings.append(f"配置读取失败（{type(e).__name__}），用默认值: {e}")
        return GatewayConfig(), warnings
    cfg = GatewayConfig.from_dict(raw if isinstance(raw, dict) else {}, warnings=warnings)
    warnings.extend(cfg.validate())
    return cfg, warnings


def save_config(cfg: GatewayConfig, path: str | Path | None = None) -> Path:
    p = Path(path or DEFAULT_CONFIG_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)   # 原子替换：避免半写坏文件
    return p
