"""瓦片层（tile pipeline）—— 网关的**唯一原语**。

设计纲领（来自 dsh-ago docs/MODES.md，这里把它做成可校验/可组合的）：

  * **瓦片是唯一原语，模式不是实体**。`PRESET_TILES` 只是"命名过的瓦片集合"，
    `preset()` 把它翻译成排好序的瓦片列表；运行时还能 `register()` 新瓦片。
  * **顺序是可校验的偏序**，不是写死在函数里的 if 链。
    dsh-ago 的 `applyTiles` 把顺序写死，`custom` 只能选子集不能排序；
    这里 `ordered()` 做拓扑排序，配置顺序违反偏序时**纠正 + 告警**，不静默出错。
  * **组合是带约束的优化问题**：`compose()` 在"等效成本预算 + 本地时间上限"下
    按 `收益/代价` 贪心选瓦片。关键教训来自真机实测：
    `tools_off` 账面省 371 token，但打破前缀缓存（命中率 81%→0），
    等效成本 731 反而比 lean 的 296 更贵 —— 所以 `breaks_prefix_cache=True`
    的瓦片必须重罚（见 `effective_cost`）。

与 dsh-ago 的实现差异（都是修 bug，不是改语义）：

  1. 顺序从硬编码变成 `TILE_ORDER_CONSTRAINTS` + 拓扑排序 + 告警。
  2. `middle` 的 tool_call↔tool_result 配对清洗（`_repair_tool_pairs`）**总是执行**：
     参考实现只在缩历史后清洗，但仍可能因为中间段截断留下孤儿 tool 消息；
     这里统一在重组后的消息列表上做一次，避免下游 API 400。
  3. `facts`/`plan` 只追加到**尾部**（保前缀缓存），绝不插到头部。
  4. `local`/`cloudsum` 靠注入回调；未注入/回调失败 → 安全降级为 `rule`，不抛异常。
  5. 事实表不再由压缩摘要重复注入（参考实现的 ruleSummary 会同时往 system 里塞事实表），
     事实表交给独立的 `facts` 瓦片，避免同一份事实出现两次。

依赖约束：只用标准库 + `helix.core.textfeat`（MMR 的多样性用它的 TF-IDF 余弦），
不 import `helix.core.router` / `helix.core.artifacts`。
"""

from __future__ import annotations

import copy
import hashlib
import heapq
import json
import math
import re
import time
from collections import OrderedDict
from functools import lru_cache
from dataclasses import dataclass, replace
from typing import Any, Callable, Sequence

from ..core.textfeat import cosine as _tfidf_cosine
from ..core.textfeat import tfidf_vectors as _tfidf_vectors
from .contract import (
    PREFIX_CACHE_DISCOUNT,
    PRESET_TILES,
    TILE_COSTS,
    TILE_ORDER_CONSTRAINTS,
    ChatRequest,
    Message,
    Tile,
    TileContext,
    TileCost,
)

__all__ = [
    # 注册表
    "register",
    "unregister",
    "available",
    "get_tile",
    "cost",
    "reset_registry",
    # 顺序与组合
    "ordered",
    "preset",
    "compose",
    "effective_cost",
    "estimate_tokens",
    # 流水线
    "run_pipeline",
    "configure",
    # 瓦片语义（单独可测）
    "looks_like_action",
    "extract_facts",
    "cache_key",
    "REQUIRES",
    "CANONICAL_ORDER",
    "ACTION_KEYWORDS",
]


# ---------------------------------------------------------------- 常量

#: `middle` 保留最近几条非 system 消息（参考实现 keepRecent=3）
KEEP_RECENT = 3
#: `tools` 瓦片：最近几条工具输出全留
KEEP_TOOL_OUTPUTS = 2
#: `tools` 瓦片：其余工具输出超过此长度就截断
TOOL_TRUNC_CHARS = 800
TOOL_TRUNC_MARKER = "…[其余工具输出已裁剪]"
#: `middle` 摘要头的标记（与参考实现的 "[历史摘要]" 对齐）
MIDDLE_HEADER = "[历史摘要]"
#: 事实表最多注入多少条
FACT_LIMIT = 20
#: `shrink_tools`：function.description 截断长度
SHRINK_DESC_CHARS = 80


def _fn_schema(tool: Any) -> dict | None:
    """取出承载 `name/description/parameters` 的那个字典。

    **两种线上格式都要认**：
      * OpenAI 兼容层：`{"type":"function","function":{...}}`
      * DSH 内部 / Anthropic 风格：`{"name":...,"description":...,"parameters":{...}}`

    早期只认嵌套写法，遇到扁平 schema 直接跳过 → `shrink_tools` 在真实请求上
    永远返回"工具描述都足够短"、标定收益为 0。真实请求带 72 个扁平 schema
    共 53,885 字符，这个差别不是小数。
    """
    if not isinstance(tool, dict):
        return None
    fn = tool.get("function")
    if isinstance(fn, dict):
        return fn
    if any(k in tool for k in ("name", "description", "parameters")):
        return tool
    return None
#: TextRank/MMR 的句子数上限（O(n²) 保护；正常人机对话远小于此）
MAX_SENTENCES = 300
#: MMR 多样性权重（参考实现 0.35）
MMR_DIVERSITY = 0.35
#: 时间衰减（参考实现 0.25）
RECENCY_LAMBDA = 0.25
#: 本地压缩单次回调输入的字符上限 / 最多几块
LOCAL_CHUNK_CHARS = 4000
LOCAL_MAX_CHUNKS = 6
#: 云端 map-reduce 的单块字符上限 / 最多几块
CLOUD_CHUNK_CHARS = 6000
CLOUD_MAX_CHUNKS = 8

# ---- 代价模型（compose 用；数字来自 dsh-ago 真机实测，见 contract.TileCost）----
#: 打破前缀缓存的等效成本（token）。实测：tools_off 账面省 371，等效成本 731。
CACHE_BREAK_TOKENS = 731.0
#: 每秒本地耗时折合多少 token 的等效成本（本地压缩 30s ≈ 360 token）
LOCAL_SECOND_TOKENS = 12.0
#: 每次额外云调用折合多少 token（固定开销，不含正文）
CLOUD_CALL_TOKENS = 40.0
#: quality_risk=1.0 时的等效 token 代价
QUALITY_RISK_TOKENS = 300.0


# ---------------------------------------------------------------- 注册表

TileFn = Callable[[ChatRequest, TileContext], ChatRequest]


@dataclass(frozen=True)
class _FnTile:
    """把普通函数适配成 `Tile` 协议（`name` + `apply`）。"""

    name: str
    fn: TileFn

    def apply(self, req: ChatRequest, ctx: TileContext) -> ChatRequest:
        return self.fn(req, ctx)


#: 瓦片注册表。**不是封闭枚举**：运行时可以 register 更多瓦片。
_REGISTRY: dict[str, Tile] = {}

#: 隐式前置依赖：选前者就要带后者（cache 单独存在没有意义）。
REQUIRES: dict[str, tuple[str, ...]] = {"cache": ("prefix",)}

#: `compose()` 返回的执行顺序（本身已满足 `TILE_ORDER_CONSTRAINTS`，不会再触发纠正告警）。
#: 关键点：`middle` 必须排在 `rule`/`local`/`cloudsum` 之前 —— 否则规则压缩会抢先
#: 把历史压掉，`middle` 的 auto 后端选择（本地 > 云端 > 规则）就永远轮不上了。
CANONICAL_ORDER: tuple[str, ...] = (
    "prefix", "cache", "shrink_tools", "shrink_sys", "tools_off", "tools",
    "middle", "rule", "local", "cloudsum", "facts", "plan",
)
_CANONICAL_INDEX: dict[str, int] = {n: i for i, n in enumerate(CANONICAL_ORDER)}


def register(name: str, fn: Callable[..., Any]) -> None:
    """注册一个瓦片。

    `fn` 可以是 `(ChatRequest, TileContext) -> ChatRequest` 的函数，
    也可以是实现了 `Tile` 协议（有 `.apply`）的对象。重名会覆盖（便于测试与热改）。
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("瓦片名必须是非空字符串")
    key = name.strip()
    apply = getattr(fn, "apply", None)
    if not callable(apply) and not callable(fn):
        raise TypeError(f"瓦片 {key!r} 必须是可调用对象，或实现 apply(req, ctx) 的对象")
    tile: Tile = fn if callable(apply) else _FnTile(key, fn)  # type: ignore[assignment]
    _REGISTRY[key] = tile


def unregister(name: str) -> bool:
    """移除一个瓦片；内置瓦片也可以移除（测试需要干净的注册表）。返回是否真的移除了。"""
    return _REGISTRY.pop(str(name), None) is not None


def available() -> tuple[str, ...]:
    """当前可用瓦片（按注册顺序：12 个内置在前，自定义在后）。"""
    return tuple(_REGISTRY)


def get_tile(name: str) -> Tile | None:
    return _REGISTRY.get(str(name))


def cost(name: str) -> TileCost | None:
    """取一个瓦片的代价画像；没有实测画像（多为自定义瓦片）时返回 None。"""
    return TILE_COSTS.get(str(name))


def reset_registry() -> None:
    """清空并重新注册 12 个内置瓦片（测试隔离用）。"""
    _REGISTRY.clear()
    for tile_name, fn in _BUILTIN_TILES:
        register(tile_name, fn)


# ---------------------------------------------------------------- 顺序（拓扑排序）

def ordered(tiles: Sequence[str]) -> tuple[list[str], list[str]]:
    """按 `TILE_ORDER_CONSTRAINTS` 做**稳定拓扑排序**，返回 (顺序, 告警)。

    - 未注册的瓦片名 → 告警并跳过（不崩）；
    - 重复瓦片 → 去重并告警；
    - 配置顺序违反偏序 → 纠正并逐条告警（这就是"不静默出错"）；
    - 存在环（约束表被改错）→ 退回配置顺序并告警。
    """
    warnings: list[str] = []
    seq: list[str] = []
    for raw in tiles or ():
        name = str(raw)
        if name not in _REGISTRY:
            warnings.append(
                f"瓦片 {name!r} 未注册（register() 后才可用），已跳过；当前可用：{', '.join(available())}"
            )
            continue
        if name in seq:
            warnings.append(f"瓦片 {name!r} 重复出现，已去重")
            continue
        seq.append(name)
    if not seq:
        return [], warnings

    pos = {name: i for i, name in enumerate(seq)}
    # 只考虑两端都在本次集合里的边；去重防止约束表里出现重复边把入度算错。
    edges: list[tuple[str, str]] = []
    seen_edges: set[tuple[str, str]] = set()
    for a, b in TILE_ORDER_CONSTRAINTS:
        if a in pos and b in pos and (a, b) not in seen_edges:
            seen_edges.add((a, b))
            edges.append((a, b))

    for a, b in edges:
        if pos[a] > pos[b]:
            warnings.append(
                f"顺序约束 {a}→{b} 被违反（配置里 {b} 早于 {a}），已纠正为 {a} 在前"
            )

    indeg = {name: 0 for name in seq}
    succ: dict[str, list[str]] = {name: [] for name in seq}
    for a, b in edges:
        succ[a].append(b)
        indeg[b] += 1

    # 小根堆按"配置中的原始下标"取最小 → 稳定的拓扑序（尽量少改动配置）。
    heap: list[tuple[int, str]] = [(pos[n], n) for n in seq if indeg[n] == 0]
    heapq.heapify(heap)
    out: list[str] = []
    while heap:
        _, name = heapq.heappop(heap)
        out.append(name)
        for nxt in succ[name]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                heapq.heappush(heap, (pos[nxt], nxt))

    if len(out) != len(seq):
        stuck = [n for n in seq if n not in set(out)]
        warnings.append(f"瓦片顺序存在环（{', '.join(stuck)}），已退回配置顺序")
        return seq, warnings
    return out, warnings


def preset(name: str) -> tuple[list[str], list[str]]:
    """把一个预设（模式）翻译成排好序的瓦片列表 + 告警。

    未定义的预设 → 退回 `cache`（prefix+cache），并告警，绝不崩。
    """
    warnings: list[str] = []
    tiles = PRESET_TILES.get(str(name))
    if tiles is None:
        warnings.append(f"未知模式 {name!r}，退回 {','.join(PRESET_TILES['cache'])}")
        tiles = PRESET_TILES["cache"]
    resolved, wars = ordered(tiles)
    return resolved, warnings + wars


# ---------------------------------------------------------------- 代价与组合

def estimate_tokens(text: str) -> int:
    """粗估 token：中文 ≈ 1 字 1 token，ASCII ≈ 4 字符 1 token。

    只在 `compose()` 里用来估稳定前缀的规模，不需要精确 —— 但要能区分
    "几十 token 的系统提示" 和 "几百 token 的 agent 系统提示"。
    """
    s = text or ""
    cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    other = len(s) - cjk
    return cjk + (other + 3) // 4


def _gross_cost(c: TileCost, *, prefix_tokens: int, cache_weight: float) -> float:
    """瓦片的"毛代价"（≥0，不含账面节省）。"""
    g = 0.0
    if c.breaks_prefix_cache and cache_weight > 0.0 and prefix_tokens > 0:
        # 破缓存罚：至少要赔上实测的 731；前缀特别大时按 (1-折扣) 放大。
        g += max(CACHE_BREAK_TOKENS, prefix_tokens * (1.0 - PREFIX_CACHE_DISCOUNT)) * cache_weight
    g += c.local_seconds * LOCAL_SECOND_TOKENS
    g += c.cloud_calls * CLOUD_CALL_TOKENS
    g += c.quality_risk * QUALITY_RISK_TOKENS
    return g


def effective_cost(
    name: str,
    *,
    prefix_tokens: int = 0,
    cache_weight: float = 1.0,
) -> float | None:
    """瓦片的**等效成本**（token）：正值 = 比账面更贵，负值 = 净省。

        `等效成本 = 毛代价 − 账面节省`

    例如（prefix_tokens>0、cache_weight=1）：
        tools_off = 731(破缓存) + 45(风险) − 371(账面省) = **+405** → 不划算
        tools     = 0 + 15 − 300 = **−285**                                → 划算

    这就是 docs/MODES.md 里"tools_off 等效成本 731 反而比 lean 的 296 更贵"的可计算版本。
    未注册代价画像的瓦片返回 None。
    """
    c = cost(name)
    if c is None:
        return None
    return _gross_cost(c, prefix_tokens=prefix_tokens, cache_weight=cache_weight) - c.saves_tokens


def compose(
    req: ChatRequest,
    cfg: Any,
    *,
    budget_tokens: float | int | None = None,
    max_local_seconds: float = 0.0,
) -> tuple[list[str], list[str]]:
    """在"等效成本预算 + 本地时间上限"下组合出一组瓦片，返回 (瓦片, 决策理由)。

    这是 `auto` 模式该调的东西 —— 不是"按会话长度查预设表"。

    算法（贪心，够用且可解释）：

      1. 缓存开启时，先放 0 代价的 `prefix`+`cache`（它们是前缀缓存的开关，
         不是节省项，所以不参加收益排序）。
      2. 过滤不可行瓦片：本地耗时 > `max_local_seconds` 的直接排除
         （所以 0 秒上限**永远选不到 local**）；没有代价画像的自定义瓦片也不选。
      3. 其余瓦片按 `收益/代价` 降序（收益 = 等效节省，代价 = 毛代价）贪心加入，
         只在"净收益 ≥ 0"（`等效成本 ≤ 0`）时考虑 —— 账面省得比赔得少的瓦片直接排除。
      4. 每个瓦片的毛代价递减预算；不够就跳过，继续看后面更便宜的。
      5. 最后过一次 `ordered()`，保证返回值满足偏序。

    预算默认取 `cfg.budget_tokens`（网关配置里 0 = 不限），None 且配置为 0 即不设限。
    """
    reasons: list[str] = []
    cache_on = bool(getattr(cfg, "cache_enabled", True))
    explicit_cache = bool(getattr(req, "cache", False))
    cache_weight = 0.0 if not cache_on else (1.5 if explicit_cache else 1.0)
    prefix_text = "\n".join(m.content for m in (req.messages or []) if m.role == "system")
    prefix_tokens = estimate_tokens(prefix_text)

    budget: float | None = None
    if budget_tokens is not None:
        budget = max(0.0, float(budget_tokens))
    else:
        cfg_budget = getattr(cfg, "budget_tokens", 0) or 0
        budget = float(cfg_budget) if cfg_budget > 0 else None
    remaining = float("inf") if budget is None else budget

    picked: list[str] = []
    if cache_on:
        picked.extend(("prefix", "cache"))
        reasons.append(
            f"基线：prefix+cache（0 代价，稳定前缀 {prefix_tokens} token，"
            f"命中后半价 1/{int(1 / PREFIX_CACHE_DISCOUNT)}）"
        )
    else:
        reasons.append("基线：缓存关闭 → 不选 prefix/cache")

    cands: list[tuple[float, float, int, str, float, float]] = []
    for idx, name in enumerate(available()):
        if name in picked:
            continue
        c = cost(name)
        if c is None:
            reasons.append(f"跳过 {name}：未注册代价画像，auto 不猜（custom 可显式启用）")
            continue
        if c.local_seconds > max_local_seconds:
            reasons.append(
                f"跳过 {name}：本地耗时 {c.local_seconds:.0f}s > 上限 {max_local_seconds:.1f}s"
            )
            continue
        eff = effective_cost(name, prefix_tokens=prefix_tokens, cache_weight=cache_weight)
        if eff is None:  # pragma: no cover - cost() 已判过
            continue
        gross = _gross_cost(c, prefix_tokens=prefix_tokens, cache_weight=cache_weight)
        net = -eff
        if net < 0:
            reasons.append(
                f"跳过 {name}：等效成本 {eff:+.0f} > 账面省 {c.saves_tokens}（{c.note}）"
            )
            continue
        if net == 0:
            reasons.append(
                f"跳过 {name}：无净收益（账面省 {c.saves_tokens}，毛代价 {gross:.0f}）"
            )
            continue
        ratio = net / max(1.0, gross)
        cands.append((ratio, net, -idx, name, gross, eff))

    cands.sort(reverse=True)
    for ratio, _net, _neg_idx, name, gross, eff in cands:
        if gross > remaining:
            reasons.append(f"跳过 {name}：需等效成本 {gross:.0f}，预算剩余 {remaining:.0f}")
            continue
        remaining -= gross
        picked.append(name)
        c = cost(name)
        saved = c.saves_tokens if c else 0
        reasons.append(
            f"选中 {name}：账面省 {saved} token，等效成本 {eff:+.0f}，收益/代价 {ratio:.1f}"
        )

    # 隐式前置：选了 cache 却没 prefix（例如缓存关闭时手工选）→ 补上 prefix。
    for name in list(picked):
        for dep in REQUIRES.get(name, ()):
            if dep in _REGISTRY and dep not in picked:
                picked.append(dep)
                reasons.append(f"补前置：{name} 需要 {dep}")

    # 按规范执行顺序输出（稳定排序；未知瓦片保序排在最后）。
    picked.sort(key=lambda n: _CANONICAL_INDEX.get(n, len(CANONICAL_ORDER)))

    resolved, warnings = ordered(picked)
    reasons.extend(f"顺序纠正：{w}" for w in warnings)
    reasons.append("最终瓦片：" + (",".join(resolved) if resolved else "（空）"))
    return resolved, reasons


# ---------------------------------------------------------------- 注入的压缩后端

#: `Callable[[text, target_chars], str | None]`
_local_compress: Callable[[str, int], str | None] | None = None
_cloud_compress: Callable[[str, int], str | None] | None = None


def configure(
    *,
    local_compress: Callable[[str, int], str | None] | None = None,
    cloud_compress: Callable[[str, int], str | None] | None = None,
) -> None:
    """注入 `local`/`cloudsum` 两个瓦片的压缩后端；不传即清空（测试隔离用）。

    后端契约：`(文本, 目标字数) -> 摘要 | None`。
    未注入或后端返回 None/空串/抛异常时，瓦片**安全降级**为 `rule` 压缩，绝不崩。
    """
    global _local_compress, _cloud_compress
    _local_compress = local_compress
    _cloud_compress = cloud_compress


# ---------------------------------------------------------------- 小型工具函数

def _note(ctx: TileContext, name: str, text: str) -> None:
    """记录一条瓦片级说明（排查用，不影响请求）。"""
    notes = ctx.stats.setdefault("tile_notes", [])
    if isinstance(notes, list):
        notes.append(f"{name}: {text}")


def _target_chars(ctx: TileContext) -> int:
    try:
        t = int(ctx.target_chars or 0)
    except (TypeError, ValueError):
        t = 0
    return t if t > 0 else 1200


def _middle_budget(ctx: TileContext) -> int:
    """中间历史的摘要预算：默认 1200×3/4 = 900，与参考实现的 900 对齐。"""
    return max(120, min(900, _target_chars(ctx) * 3 // 4))


def _replace_message(msg: Message, **kw: Any) -> Message:
    return replace(msg, **kw)


def _copy_messages(msgs: Sequence[Message]) -> list[Message]:
    return [
        Message(
            role=m.role,
            content=m.content,
            tool_calls=copy.deepcopy(list(m.tool_calls or [])),
            tool_call_id=m.tool_call_id,
            name=m.name,
        )
        for m in msgs
    ]


def _last_user_text(req: ChatRequest) -> str:
    for m in reversed(req.messages):
        if m.role == "user":
            return m.content or ""
    return ""


# ---------------------------------------------------------------- 事 实 抽 取

_PATH_RE = re.compile(r"/[A-Za-z0-9_./-]{2,}")
# 参考实现用 \b，但 Python 的 \b 是 Unicode 感知的：中文紧邻 "TASK-12" 时
# 中文算 word 字符 → 没有边界 → 永不匹配（Java 的 \b 是 ASCII 边界）。
# 这里显式用 ASCII 边界模拟 Java 行为，保证"标识TASK-12"也能抽出来。
_ID_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z0-9]{1,8}-[A-Z0-9]{2,})(?![A-Za-z0-9])")
_NUM_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(GB|MB|美元|USD|秒|ms|tok/s|核|层)")
_CONSTRAINT_RE = re.compile(r"(预算|上限|延迟|内存|超时|阈值|必须|不能|禁止)[^，。；\n]{0,20}")
_DECISION_RE = re.compile(r"(决定|结论|采用|选择|方案)[^，。；\n]{0,24}")


def extract_facts(text: str) -> "OrderedDict[str, str]":
    """从文本抽五类事实：路径 / 标识 / 数值+单位 / 约束 / 决策。

    与 dsh-ago `ContextEngine.factsOf` 对齐（同样的正则、同样的长度过滤），
    返回 `OrderedDict`（插入序 = 抽取序，便于稳定注入与 diff）。
    """
    out: "OrderedDict[str, str]" = OrderedDict()
    s = text or ""
    if not s:
        return out
    for m in _PATH_RE.finditer(s):
        out[m.group(0)] = "路径"
    for m in _ID_RE.finditer(s):
        out[m.group(1)] = "标识"
    for m in _NUM_RE.finditer(s):
        key = m.group(0).strip()
        if len(key) <= 24:
            out[key] = "数值"
    for m in _CONSTRAINT_RE.finditer(s):
        key = m.group(0).strip()
        if 4 <= len(key) <= 40:
            out[key] = "约束"
    for m in _DECISION_RE.finditer(s):
        key = m.group(0).strip()
        if 4 <= len(key) <= 44:
            out[key] = "决策"
    return out


def _fact_lines(facts: "OrderedDict[str, str]", limit: int = FACT_LIMIT) -> list[str]:
    return [f"- {k} = {v}" for k, v in list(facts.items())[:limit]]


# ---------------------------------------------------------------- 规则摘要（rule）

_SENT_SPLIT = re.compile(r"[。！？!?；;\n]+")
_ASCII_TOK = re.compile(r"[a-z0-9_./\-]+")


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT_SPLIT.split(text or "") if 6 <= len(s.strip()) <= 400]


@lru_cache(maxsize=8192)
def _tokens(s: str) -> tuple[str, ...]:
    """Tokenizer：ASCII 词 + 中文 2-gram（与参考实现一致；单字中文噪声太大）。

    返回 tuple 以便 `lru_cache`（idf / BM25 / TextRank / MMR 会重复对同一批句子分词）。
    """
    low = (s or "").lower()
    toks = _ASCII_TOK.findall(low)
    cjk = "".join(ch for ch in low if "\u4e00" <= ch <= "\u9fff")
    toks.extend(cjk[i:i + 2] for i in range(len(cjk) - 1))
    return tuple(toks)


def _idf_corpus(sents: Sequence[str]) -> dict[str, float]:
    n = max(1, len(sents))
    df: dict[str, int] = {}
    for s in sents:
        for t in set(_tokens(s)):
            df[t] = df.get(t, 0) + 1
    return {t: math.log((n + 1.0) / (d + 0.5)) + 0.5 for t, d in df.items()}


def _bm25(sents: Sequence[str], query: str, idf: dict[str, float]) -> list[float]:
    """BM25（k1=1.5, b=0.75）。"""
    q = set(_tokens(query))
    toks = [_tokens(s) for s in sents]
    avg = max(1.0, sum(len(t) for t in toks) / max(1, len(toks)))
    k1, b = 1.5, 0.75
    out: list[float] = []
    for ts in toks:
        tf: dict[str, int] = {}
        for t in ts:
            tf[t] = tf.get(t, 0) + 1
        score = 0.0
        for t in q:
            f = tf.get(t, 0)
            if not f:
                continue
            denom = f + k1 * (1 - b + b * len(ts) / avg)
            score += (idf.get(t, 0.5) * f * (k1 + 1)) / denom
        out.append(score)
    return out


def _text_rank(
    sents: Sequence[str], damping: float = 0.85, iters: int = 20, eps: float = 1e-6
) -> list[float]:
    """TextRank（句子相似度图上的 PageRank），归一到 [0,1]。

    用**稀疏邻接表**而不是 n×n 稠密矩阵：手机上跑网关时这是毫秒级的差别
    （300 句：稠密 ~400ms → 稀疏 ~100ms），语义与参考实现一致。
    另外加 L1 收敛早停（通常 5–8 轮就收敛，不必跑满 20 轮）。
    """
    n = len(sents)
    if n == 0:
        return []
    sets = [set(_tokens(s)) for s in sents]
    adj: list[list[tuple[int, float]]] = [[] for _ in range(n)]
    for i in range(n):
        si = sets[i]
        li = math.log(len(si) + 1.0)
        for j in range(i + 1, n):
            inter = len(si & sets[j])
            if inter:
                w = inter / (li + math.log(len(sets[j]) + 1.0))
                adj[i].append((j, w))
                adj[j].append((i, w))
    row_sum = [max(1e-9, sum(w for _, w in row)) for row in adj]
    rank = [1.0 / n] * n
    base = (1 - damping) / n
    for _ in range(iters):
        nxt = [base] * n
        for i in range(n):
            carry = damping * rank[i] / row_sum[i]
            if not carry:
                continue
            for j, w in adj[i]:
                nxt[j] += carry * w
        delta = sum(abs(a - b) for a, b in zip(nxt, rank))
        rank = nxt
        if delta < eps:
            break
    mx = max(rank) or 1.0
    return [r / mx for r in rank]


def _mixture_score(sents: Sequence[str], query: str, idf: dict[str, float]) -> list[float]:
    """混合打分：BM25 + TextRank + 指数时间衰减 + 事实密度。"""
    bm = _bm25(sents, query, idf)
    tr = _text_rank(sents)
    n = len(sents)
    out: list[float] = []
    for i, s in enumerate(sents):
        recency = math.exp(-RECENCY_LAMBDA * (n - 1 - i))
        fact_density = min(3, len(extract_facts(s))) / 3.0
        out.append(bm[i] + 0.6 * tr[i] + 0.8 * recency + 0.5 * fact_density)
    return out


def _mmr_select(sents: Sequence[str], scores: Sequence[float], budget_chars: int,
                diversity: float = MMR_DIVERSITY) -> list[int]:
    """MMR 贪心选句：相关性 − λ·已选最大相似度，直到字符预算。

    多样性相似度用 `helix.core.textfeat` 的 TF-IDF 向量余弦（L2 归一化后点积）。
    """
    if not sents:
        return []
    budget = max(1, int(budget_chars))
    n = len(sents)
    vecs = _tfidf_vectors(list(sents))
    chosen: list[int] = []
    used = 0
    alive = [True] * n
    # 增量维护"与已选集合的最大相似度"：每选一句只刷新一次，避免 O(|chosen|) 重算。
    max_sim = [0.0] * n
    while used < budget:
        best, best_val = -1, float("-inf")
        for i in range(n):
            if not alive[i] or len(sents[i]) + used > budget * 1.2:
                continue
            val = scores[i] - diversity * max_sim[i]
            if val > best_val:
                best_val, best = val, i
        if best < 0:
            break
        alive[best] = False
        chosen.append(best)
        used += len(sents[best])
        vbest = vecs[best]
        for i in range(n):
            if alive[i]:
                sim = _tfidf_cosine(vecs[i], vbest)
                if sim > max_sim[i]:
                    max_sim[i] = sim
    return chosen


def _rule_summary_text(text: str, budget_chars: int, query: str = "") -> str:
    """规则摘要：TextRank+BM25+MMR 选句（无模型依赖，0 云成本）。"""
    t = (text or "").strip()
    if not t:
        return ""
    budget = max(1, int(budget_chars))
    if len(t) <= budget:
        return t
    sents = _sentences(t)
    if not sents:
        return t[:budget]
    if len(sents) > MAX_SENTENCES:
        step = len(sents) / float(MAX_SENTENCES)
        sents = [sents[int(i * step)] for i in range(MAX_SENTENCES)]
    idf = _idf_corpus(sents)
    scores = _mixture_score(sents, query or "", idf)
    picked = sorted(_mmr_select(sents, scores, budget))
    out = "。".join(sents[i] for i in picked)
    if not out.strip():
        return t[:budget]
    if len(out) > budget * 1.5:
        out = out[: int(budget * 1.5)]
    return out


# ---------------------------------------------------------------- 配 对 清 洗

def _repair_tool_pairs(msgs: Sequence[Message]) -> tuple[list[Message], int, int]:
    """tool_call ↔ tool_result 配对清洗（下游 API 400 的根源）。

    规则（与 dsh-ago `compressMiddle` 对齐，并补一条 id 必须非空的校验）：

      1. 孤儿 tool 消息（tool_call_id 找不到对应 assistant.tool_calls）→ 丢弃；
      2. assistant 的 tool_calls 里**只要有一个** id 没有对应 tool 结果 →
         去掉整条 tool_calls（保留 content），否则 OpenAI 兼容 API 会 400；
      3. 正常消息原样保留。

    返回 (清洗后的消息, 丢弃的孤儿数, 被剥掉 tool_calls 的条数)。
    """
    call_ids: set[str] = set()
    for m in msgs:
        for tc in m.tool_calls or []:
            cid = str(tc.get("id") or "") if isinstance(tc, dict) else ""
            if cid:
                call_ids.add(cid)
    result_ids = {m.tool_call_id for m in msgs if m.role == "tool" and m.tool_call_id}

    out: list[Message] = []
    dropped = 0
    stripped = 0
    for m in msgs:
        if m.role == "tool":
            if not m.tool_call_id or m.tool_call_id not in call_ids:
                dropped += 1
                continue
            out.append(m)
            continue
        if m.tool_calls:
            need = []
            for tc in m.tool_calls:
                cid = str(tc.get("id") or "") if isinstance(tc, dict) else ""
                need.append(cid)
            if need and all(cid and cid in result_ids for cid in need):
                out.append(m)
            else:
                stripped += 1
                out.append(_replace_message(m, tool_calls=[]))
            continue
        out.append(m)
    return out, dropped, stripped


# ---------------------------------------------------------------- 中 间 压 缩

def _chunked_summarize(
    cb: Callable[[str, int], str | None],
    text: str,
    budget: int,
    chunk_chars: int,
    max_chunks: int,
) -> str | None:
    """按块调用注入的压缩后端；任一块失败即返回 None（由上层回退 rule）。"""
    if not text:
        return None
    if len(text) <= chunk_chars:
        out = cb(text, max(60, budget))
        return out.strip() if isinstance(out, str) and out.strip() else None
    chunks = [text[i:i + chunk_chars] for i in range(0, len(text), chunk_chars)][:max_chunks]
    per = max(60, budget // max(1, len(chunks)))
    parts: list[str] = []
    for ch in chunks:
        out = cb(ch, per)
        if not isinstance(out, str) or not out.strip():
            return None
        parts.append(out.strip())
    return "\n".join(parts)


def _resolve_compressor(
    method: str, ctx: TileContext
) -> tuple[Callable[[str, int], str | None] | None, str, str]:
    """决定用哪个压缩后端，返回 (回调, 方法名, 降级原因)。"""
    active = set(ctx.stats.get("tiles_resolved") or ctx.tiles or ())
    if method == "local":
        if _local_compress is not None:
            return _local_compress, "local", ""
        return None, "rule", "local 压缩回调未注入，降级 rule"
    if method == "cloudsum":
        if _cloud_compress is not None:
            return _cloud_compress, "cloudsum", ""
        return None, "rule", "cloudsum 压缩回调未注入，降级 rule"
    if method == "rule":
        return None, "rule", ""
    # method == "auto"：dsh-ago 的顺序是"本地可用则本地，否则云端，否则规则"
    if "local" in active and _local_compress is not None:
        return _local_compress, "local", ""
    if "cloudsum" in active and _cloud_compress is not None:
        return _cloud_compress, "cloudsum", ""
    if "local" in active or "cloudsum" in active:
        return None, "rule", "local/cloudsum 回调未注入，降级 rule"
    return None, "rule", ""


def _summarize_middle(
    text: str, budget: int, method: str, ctx: TileContext
) -> tuple[str, str, str]:
    """返回 (实际使用的压缩方法, 摘要文本, 说明)。"""
    if len(text) <= budget:
        return "passthrough", text, f"中间历史 {len(text)} 字 ≤ 预算 {budget}，不压缩"
    cb, used, degrade = _resolve_compressor(method, ctx)
    if cb is not None:
        chunk = LOCAL_CHUNK_CHARS if used == "local" else CLOUD_CHUNK_CHARS
        max_chunks = LOCAL_MAX_CHUNKS if used == "local" else CLOUD_MAX_CHUNKS
        try:
            out = _chunked_summarize(cb, text, budget, chunk, max_chunks)
        except Exception as e:  # 注入的后端不可靠，不能拖垮网关
            out = None
            degrade = f"{used} 回调异常（{type(e).__name__}: {e}），降级 rule"
        if out:
            limit = max(60, int(budget * 1.5))
            return used, out[:limit], "注入后端压缩"
        if not degrade:
            degrade = f"{used} 回调返回空，降级 rule"
    summary = _rule_summary_text(text, budget, query=_last_user_text(ctx.request))
    return "rule", summary, degrade or "规则压缩"


def _compress_middle(req: ChatRequest, ctx: TileContext, method: str) -> ChatRequest:
    """`middle`/`rule`/`local`/`cloudsum` 共用的结构压缩。

    保留 system + 最近 `KEEP_RECENT` 条，把中间历史压成一条 `[历史摘要]` user 消息，
    最后做 tool_call↔tool_result 配对清洗（这一步总是执行，避免孤儿 tool 消息 400）。
    """
    stats = ctx.stats
    tile_name = {"local": "local", "cloudsum": "cloudsum", "rule": "rule"}.get(method, "middle")
    if stats.get("middle_done"):
        _note(ctx, tile_name, "跳过：历史已由前面的压缩瓦片处理")
        return req
    msgs = req.messages or []
    if not msgs:
        stats["middle_done"] = True
        _note(ctx, tile_name, "跳过：没有消息")
        return req

    sys_msgs = [m for m in msgs if m.role == "system"]
    others = [m for m in msgs if m.role != "system"]
    if len(others) <= KEEP_RECENT + 1:
        stats["middle_done"] = True
        _note(ctx, tile_name, f"跳过：非 system 消息只有 {len(others)} 条，无需压缩")
        return req

    recent = others[-KEEP_RECENT:]
    middle = others[:-KEEP_RECENT]
    text = "\n".join(m.content for m in middle if m.content).strip()
    budget = _middle_budget(ctx)
    if text:
        used, summary, why = _summarize_middle(text, budget, method, ctx)
    else:
        used, summary, why = "rule", "", "中间历史为空（只有工具/空消息），仅做配对清洗"
    summary = re.sub(r"^##[^\n]*\n", "", summary).strip()

    kept: list[Message] = _copy_messages(sys_msgs)
    kept.append(
        Message(role="user", content=f"{MIDDLE_HEADER}\n{summary}" if summary else MIDDLE_HEADER)
    )
    kept.extend(_copy_messages(recent))
    clean, dropped, stripped = _repair_tool_pairs(kept)

    stats["middle_done"] = True
    stats["middle_method"] = used
    stats["middle_chars"] = len(summary)
    stats["middle_dropped_tool_msgs"] = stats.get("middle_dropped_tool_msgs", 0) + dropped
    stats["middle_stripped_tool_calls"] = stats.get("middle_stripped_tool_calls", 0) + stripped
    _note(ctx, tile_name, f"{used}：{len(text)}→{len(summary)} 字，{why}；"
                          f"丢孤儿 tool {dropped} 条、剥 tool_calls {stripped} 条")
    return replace(req, messages=clean)


# ---------------------------------------------------------------- 12 个内置瓦片

def _tile_prefix(req: ChatRequest, ctx: TileContext) -> ChatRequest:
    """标记瓦片：算并记录稳定前缀的签名（**不改请求**）。"""
    sys_text = "\n".join(m.content for m in req.messages if m.role == "system")
    sig = hashlib.sha256(sys_text.encode("utf-8")).hexdigest()[:16]
    ctx.stats["prefix_sig"] = sig
    ctx.stats["prefix_chars"] = len(sys_text)
    ctx.stats["prefix_tokens"] = estimate_tokens(sys_text)
    ctx.stats["prefix_ok"] = bool(sys_text)
    _note(ctx, "prefix", f"sig={sig} chars={len(sys_text)} tokens≈{estimate_tokens(sys_text)}")
    return req


def cache_key(req: ChatRequest) -> str:
    """请求级缓存键：model + messages + tools 的稳定摘要（与语义缓存无关）。"""
    payload = {
        "model": req.model,
        "messages": [m.to_dict() for m in req.messages],
        "tools": req.tools,
        "max_tokens": req.max_tokens,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _tile_cache(req: ChatRequest, ctx: TileContext) -> ChatRequest:
    """标记瓦片：算并记录缓存键与"是否值得查缓存"（**不改请求**）。"""
    key = cache_key(req)
    ctx.stats["cache_key"] = key
    ctx.stats["cache_requested"] = bool(req.cache)
    ctx.stats["cache_eligible"] = bool(req.messages) and bool(req.messages[-1].content)
    _note(ctx, "cache", f"key={key} requested={bool(req.cache)}")
    return req


def _tile_tools(req: ChatRequest, ctx: TileContext) -> ChatRequest:
    """工具结果裁剪：最近 2 条全留，其余 >800 字截断（agent 会话最大浪费点）。"""
    msgs = req.messages or []
    idx = [i for i, m in enumerate(msgs) if m.role == "tool"]
    if not idx:
        _note(ctx, "tools", "没有 tool 消息")
        return req
    keep = set(idx[-KEEP_TOOL_OUTPUTS:])
    new = list(msgs)
    cut = 0
    for i in idx:
        if i in keep:
            continue
        content = msgs[i].content or ""
        if len(content) > TOOL_TRUNC_CHARS:
            new[i] = _replace_message(
                msgs[i], content=content[:TOOL_TRUNC_CHARS] + TOOL_TRUNC_MARKER
            )
            cut += 1
    if not cut:
        _note(ctx, "tools", f"{len(idx)} 条工具输出都无需裁剪")
        return req
    ctx.stats["tool_outputs_cut"] = cut
    _note(ctx, "tools", f"裁剪 {cut} 条历史工具输出（保留最近 {KEEP_TOOL_OUTPUTS} 条）")
    return replace(req, messages=new)


#: 动作词表（与 dsh-ago `looksLikeAction` 一致；命中即视为"需要工具"）
ACTION_KEYWORDS: tuple[str, ...] = (
    "运行", "执行", "跑", "读", "写", "改", "查", "删", "建", "装", "编译", "构建",
    "测试", "部署", "启动", "停止", "安装", "看", "找", "搜索", "下载", "上传",
    "调用", "命令", "脚本", "文件", "目录", "bash", "shell", "git", "npm", "python",
    "curl", "ls", "cd", "cat", "grep", "build", "test", "run", "install",
)


def looks_like_action(req: ChatRequest) -> bool:
    """动作意图检测：最后一条 user 像"要干活"就保留工具。

    与参考实现的差异：**没有 user 消息时返回 True**（保守保留工具）。
    参考实现返回 false 会剥掉工具，对纯 system/assistant 请求是危险的。
    """
    last = _last_user_text(req)
    if not last:
        return True
    if len(last) > 600:      # 长输入保守保留
        return True
    low = last.lower()
    return any(kw.lower() in low for kw in ACTION_KEYWORDS)


def _tile_tools_off(req: ChatRequest, ctx: TileContext) -> ChatRequest:
    """纯问答轮剥离工具 schema（省 ~400 token，但会破前缀缓存）。"""
    if not req.tools:
        _note(ctx, "tools_off", "没有 tools 可剥")
        return req
    if looks_like_action(req):
        _note(ctx, "tools_off", "检测到动作意图，保留 tools")
        return req
    ctx.stats["tools_dropped"] = True
    _note(ctx, "tools_off", f"剥离 {len(req.tools)} 个工具（纯问答；注意会破前缀缓存）")
    # 注：ChatRequest 没有 tool_choice 字段（OpenAI 兼容层只暴露 tools），
    # 所以这里只需清空 tools；若将来加 tool_choice，必须同步清掉。
    return replace(req, tools=[])


def _tile_middle(req: ChatRequest, ctx: TileContext) -> ChatRequest:
    """中间历史压缩（自动挑后端：local > cloudsum > rule）。"""
    return _compress_middle(req, ctx, "auto")


def _tile_rule(req: ChatRequest, ctx: TileContext) -> ChatRequest:
    """规则压缩：TextRank + BM25 + MMR（0 云成本，兜底能力）。"""
    return _compress_middle(req, ctx, "rule")


def _tile_local(req: ChatRequest, ctx: TileContext) -> ChatRequest:
    """本地 LLM 压缩（用注入的 local_compress；未注入 → 降级 rule）。"""
    return _compress_middle(req, ctx, "local")


def _tile_cloudsum(req: ChatRequest, ctx: TileContext) -> ChatRequest:
    """云端 map-reduce 摘要（用注入的 cloud_compress；未注入 → 降级 rule）。"""
    return _compress_middle(req, ctx, "cloudsum")


def _tile_facts(req: ChatRequest, ctx: TileContext) -> ChatRequest:
    """事实表：以 user 消息**追加到尾部**（不破坏前缀缓存）。"""
    text = "\n".join(m.content for m in req.messages if m.content)
    facts = extract_facts(text)
    if not facts:
        _note(ctx, "facts", "没抽到事实")
        return req
    lines = _fact_lines(facts)
    ctx.stats["facts_count"] = len(facts)
    _note(ctx, "facts", f"注入 {len(lines)} 条事实（尾部）")
    return replace(
        req,
        messages=list(req.messages)
        + [Message(role="user", content="## 事实表（自动抽取）\n" + "\n".join(lines))],
    )


def _tile_plan(req: ChatRequest, ctx: TileContext) -> ChatRequest:
    """共享计划：以 user 消息**追加到尾部**（不破坏前缀缓存）。

    计划由调用方放进 `ctx.stats["plan"]`（也接受 `shared_plan`）；没有就跳过。
    """
    plan = ctx.stats.get("plan") or ctx.stats.get("shared_plan") or ""
    plan = str(plan).strip()
    if not plan:
        _note(ctx, "plan", "没有共享计划")
        return req
    _note(ctx, "plan", f"追加计划 {len(plan)} 字（尾部）")
    return replace(
        req,
        messages=list(req.messages) + [Message(role="user", content="## 共享计划\n" + plan)],
    )


def _strip_parameter_descriptions(node: Any) -> int:
    """递归删 JSON Schema 里的 `description`，返回删掉的条数。"""
    removed = 0
    if not isinstance(node, dict):
        return removed
    if "description" in node:
        node.pop("description", None)
        removed += 1
    props = node.get("properties")
    if isinstance(props, dict):
        for value in props.values():
            removed += _strip_parameter_descriptions(value)
    items = node.get("items")
    if isinstance(items, (dict, list)):
        removed += _strip_parameter_descriptions(items)
    return removed


def _tile_shrink_tools(req: ChatRequest, ctx: TileContext) -> ChatRequest:
    """工具 schema 精简：description 截 80 字 + 递归删参数级 description（保留结构/required）。"""
    if not req.tools:
        _note(ctx, "shrink_tools", "没有 tools")
        return req
    tools = copy.deepcopy(list(req.tools))
    changed = 0
    for t in tools:
        fn = _fn_schema(t)
        if fn is None:
            continue
        desc = fn.get("description")
        if isinstance(desc, str) and len(desc) > SHRINK_DESC_CHARS:
            head = desc[:SHRINK_DESC_CHARS]
            cut = head.rfind("。")
            if cut >= 0:
                head = head[:cut]
            fn["description"] = head + "…"
            changed += 1
        params = fn.get("parameters")
        if isinstance(params, dict):
            changed += _strip_parameter_descriptions(params)
    if not changed:
        _note(ctx, "shrink_tools", "工具描述都足够短")
        return req
    ctx.stats["tools_shrunk_items"] = changed
    _note(ctx, "shrink_tools", f"精简 {changed} 处 description")
    return replace(req, tools=tools)


def _tile_shrink_sys(req: ChatRequest, ctx: TileContext) -> ChatRequest:
    """系统提示压缩：空白归一、去空行、去重行（语义不变，但不改大小写）。"""
    msgs = req.messages or []
    if not any(m.role == "system" for m in msgs):
        _note(ctx, "shrink_sys", "没有 system 消息")
        return req
    new: list[Message] = []
    saved = 0
    for m in msgs:
        if m.role != "system":
            new.append(m)
            continue
        seen: set[str] = set()
        lines: list[str] = []
        for raw in (m.content or "").split("\n"):
            line = raw.strip()
            if not line or line in seen:
                continue
            seen.add(line)
            lines.append(line)
        content = "\n".join(lines)
        if content != (m.content or ""):
            saved += len(m.content or "") - len(content)
        new.append(_replace_message(m, content=content))
    if not saved:
        _note(ctx, "shrink_sys", "system 已经很干净")
        return req
    ctx.stats["system_chars_saved"] = saved
    _note(ctx, "shrink_sys", f"system 省 {saved} 字")
    return replace(req, messages=new)


#: 内置瓦片（注册进 `_REGISTRY` 的 12 个；顺序 = TILE_NAMES）
_BUILTIN_TILES: tuple[tuple[str, TileFn], ...] = (
    ("prefix", _tile_prefix),
    ("cache", _tile_cache),
    ("tools", _tile_tools),
    ("tools_off", _tile_tools_off),
    ("middle", _tile_middle),
    ("facts", _tile_facts),
    ("plan", _tile_plan),
    ("rule", _tile_rule),
    ("local", _tile_local),
    ("cloudsum", _tile_cloudsum),
    ("shrink_tools", _tile_shrink_tools),
    ("shrink_sys", _tile_shrink_sys),
)


# ---------------------------------------------------------------- 流水线

def run_pipeline(req: ChatRequest, ctx: TileContext) -> ChatRequest:
    """按 `ctx.tiles` 的顺序执行瓦片，返回改写后的请求。

    - 先过 `ordered()`：顺序违反偏序会被纠正并记进告警，不静默出错；
    - 未注册的瓦片跳过并告警；
    - 单个瓦片抛异常不会拖垮整条流水线（记进 `errors`，继续下一个）；
    - 全过程写进 `ctx.stats["pipeline"]`（tiles / warnings / errors / 字符数 / 耗时），
      并把最终请求同步回 `ctx.request`。
    """
    resolved, warnings = ordered(ctx.tiles)
    ctx.stats["tiles_resolved"] = list(resolved)
    before = req.total_chars
    errors: dict[str, str] = {}
    applied: list[str] = []
    t0 = time.monotonic()
    out = req
    for name in resolved:
        tile = _REGISTRY.get(name)
        if tile is None:  # ordered() 已过滤，这里只防注册表被并发改动
            warnings.append(f"瓦片 {name!r} 执行时已不在注册表，跳过")
            continue
        try:
            ctx.request = out          # 瓦片里读 ctx.request 时永远是"当前"请求
            out = tile.apply(out, ctx)
        except Exception as e:  # pragma: no cover - 生产防线，测试里用假瓦片覆盖
            errors[name] = f"{type(e).__name__}: {e}"
            _note(ctx, name, f"异常已隔离：{errors[name]}")
            continue
        applied.append(name)
    ctx.request = out
    notes = ctx.stats.get("tile_notes")
    ctx.stats["pipeline"] = {
        "tiles": list(resolved),
        "applied": applied,
        "warnings": list(warnings),
        "errors": dict(errors),
        "notes": list(notes) if isinstance(notes, list) else [],
        "chars_before": before,
        "chars_after": out.total_chars,
        "saved_chars": before - out.total_chars,
        "ms": round((time.monotonic() - t0) * 1000.0, 3),
    }
    return out


#: 模块导入即注册 12 个内置瓦片（顺序与 TILE_NAMES 一致）。
reset_registry()
