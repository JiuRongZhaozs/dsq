"""分阶段贪心组合器：在预算约束下选出一组瓦片（`auto` 模式的求解器）。

为什么不是"按长度查表"
----------------------
`auto` 要解的是一个带约束的优化问题：

    maximize  Σ gain(t)                      （子模覆盖的线性化）
    s.t.      Σ effective_tokens(t) ≤ B      （等效 token 预算）
              Σ local_ms(t)         ≤ L      （手机上的本地时间硬约束）
              Σ risk(t)             ≤ R
              requires(t) ⊆ S                （前提）
              |S ∩ 互斥组| ≤ 1               （划分拟阵）

三件事必须做对，否则会选出比账面更贵的方案
------------------------------------------
1. **等效成本**：一律用 `TileMeta.effective_cost(prefix_tokens=...)`，不用账面
   `meta.cost.tokens`。`breaks_prefix_cache=True` 的瓦片赔上放弃的 10× 前缀折扣：
   `tools_off` 账面省 371 token，等效成本却是 731 − 371 = 360（再加质量风险），
   用账面值会把它当成"免费甚至负成本"而优先选中。
2. **分阶段贪心**（不是全局贪心）：按 `KIND_ORDER` 逐阶段
   OBSERVE → FETCH → DECIDE → CONTROL → FORM → PERSIST，每阶段只能花**当时的
   剩余预算**。理由：FORM 的收益依赖 FETCH 取到了什么（没取到事实就先压历史，
   压掉的是还没被提取的信息）。全局按 gain/成本 排序会让 FORM 抢先把预算花光，
   轮到 FETCH 时已经没钱，收益模型的前提就不成立了。
3. **划分拟阵**：`exclusive_group` 同组最多选一个，组内按 `gain/等效成本` 降序，
   取第一个**买得起且划算**的成员。组内排序是**全局**的（同组可以跨阶段，
   例如 `memory`(FETCH) / `scp`(FORM)）：比"谁更划算"时只看预算/本地/风险，
   不看 `requires`（否则会把"前提要到更晚阶段才满足"的高密度成员误杀）。
   判定发生在该组**第一个被走到的成员**处；入选者按自己的阶段执行，
   同组其余成员一律跳过 —— 这保证全局至多一个。

影子价格 θ
-----------
`Selection.shadow_price` 与 `select_online` 共用同一个价格函数：

    θ(u) = u / (1 − u)      u = 已用等效 token / 总预算，截断到 [0, 0.999]

它是 LP 松弛里"预算约束的拉格朗日乘子"的近似：乘子的量级正比于
`1/(剩余预算比例)`，所以取 `1/(1−u) − 1` 而不是线性的 `u`（线性在预算接近耗尽时
定价太便宜）。三个端点：u=0 → θ=0（有预算就不设门槛）；u=0.5 → θ=1
（1 token 的收益才值 1 token 的代价）；u→1 → θ→∞（只剩极高密度的瓦片能进）。

`select_online` 用同一 θ 做 O(1)/瓦片的判决：

    gain ≥ θ · 等效 token + μ · local_ms

注意**离线/在线不保证逐条一致**：预算充裕（u≈0）时 θ≈0，两者结论相同；
预算紧张时离线贪心仍会填满剩余预算（背包贪心的正常行为），在线判决更保守 ——
这正是"不预知未来时该保守"的意图，也是 O(1) 判决换来的代价。

复杂度
------
设 n 个瓦片、k 为单阶段内互斥组成员数、d 为依赖深度：
  * 分阶段：每阶段一次稳定拓扑排序 O(n + e)（e ≤ FORM 硬约束数 + requires 边数）；
  * 互斥组：每个成员最多触发一次组内排序 O(k log k)，合计 O(n·k log k)；
  * 前提闭包：`select_online` 的多轮裁剪 ≤ O(n·d)。
总体 O(n·k log k + n·d)，n 是十几个瓦片的量级，微秒级。
"""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

from .kinds import (
    FORM_ORDER_CONSTRAINTS,
    KIND_ORDER,
    Cost,
    Phase,
    Placement,
    TileKind,
    TileMeta,
)

#: 浮点预算比较的容差
_EPS = 1e-9
#: θ 的利用率上限（避免 u=1 时除零、以及 inf·0 的 NaN）
_MAX_UTILIZATION = 0.999

#: 组合器的阶段顺序：Phase A 五段 + Phase B 的 PERSIST。
#: PERSIST 放在最后：它不塑造请求上下文，但它的本地/云端代价是真实资源。
STAGES: tuple[TileKind, ...] = (
    TileKind.OBSERVE,
    TileKind.FETCH,
    TileKind.DECIDE,
    TileKind.CONTROL,
    TileKind.FORM,
    TileKind.PERSIST,
)


# ---------------------------------------------------------------- 结果


@dataclass
class Selection:
    """一次组合的完整结果（选了什么、为什么、花多少、影子价格多少）。"""

    names: list[str]
    phase_a: list[str]
    phase_b: list[str]
    gain: float
    cost: Cost
    #: (瓦片名, 理由)；每个声明过的瓦片恰好一条，跳过的一定以"跳过:"开头。
    reasons: list[tuple[str, str]]
    #: θ：等效 token 的影子价格（gain / token）
    shadow_price: float
    #: 真正从预算里扣掉的**账面** token（不含破前缀机会成本）。
    #: 调用方要算"还剩多少预算"时必须用它，不能用 `cost.tokens`
    #: （那里面含机会成本，量级可能差几个数量级）。
    book_tokens: float = 0.0

    def explain(self, name: str) -> str | None:
        """取某个瓦片的决策理由（没有该瓦片时返回 None）。"""
        for n, why in self.reasons:
            if n == name:
                return why
        return None


# ---------------------------------------------------------------- 影子价格


def shadow_price(used_tokens: float, budget_tokens: float) -> float:
    """θ(u) = u/(1−u)，u = 已用/预算。预算 ≤ 0 或未用预算时返回 0。"""
    if not budget_tokens > 0 or used_tokens <= 0:
        return 0.0
    u = min(float(used_tokens) / float(budget_tokens), _MAX_UTILIZATION)
    return u / (1.0 - u)


# ---------------------------------------------------------------- 小工具


def _kind_of(meta: TileMeta) -> TileKind | None:
    """把 `kind` 归一成枚举（容忍直接传字符串）；未知类型返回 None。"""
    kind = getattr(meta, "kind", None)
    if isinstance(kind, TileKind):
        return kind
    try:
        return TileKind(kind)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return None


def _kind_name(meta: TileMeta) -> str:
    kind = _kind_of(meta)
    return kind.value if kind is not None else str(getattr(meta, "kind", "?"))


def _order_key(meta: TileMeta) -> tuple[int, str]:
    kind = _kind_of(meta)
    return (KIND_ORDER[kind] if kind is not None else 10_000, meta.name)


def _effective(meta: TileMeta, prefix_tokens: float, cache_weight: float,
               horizon: float = 1.0, st: "_State | None" = None) -> Cost:
    """等效成本：**唯一**允许使用的代价口径（含破前缀缓存罚）。

    `horizon` 见 `TileMeta.effective_cost`：一次性破前缀代价按预期剩余轮数摊薄。
    """
    history = 0.0
    if st is not None and st.mass:
        history = float(st.mass.get("history_other", 0.0)) + \
            float(st.mass.get("tool_results", 0.0))
    return meta.effective_cost(prefix_tokens=prefix_tokens,
                               cache_weight=cache_weight, horizon=horizon,
                               history_tokens=history)


#: 瓦片声明的「质量通道」→「载荷桶」的展开。
#:
#: 桶是**互不重叠**的划分（`history_other` / `tool_results` / `system` /
#: `tools_channel`），所以按桶求和不会重复计数。`history` 表示"所有消息"，
#: 它同时覆盖 `history_other` 与 `tool_results`（这两个是 history 的划分）。
TARGET_BUCKETS: dict[str, tuple[str, ...]] = {
    "history": ("history_other", "tool_results"),
    "history_other": ("history_other",),
    "tool_results": ("tool_results",),
    "system": ("system",),
    "tools_channel": ("tools_channel",),
}

#: 标定语料上各载荷桶的**平均质量**（token），用于把标定收益换成"去除率"。
#:
#: 来自 `build_calib_corpus` 的 24 条真实请求（均值）：
#:   history_other 66,111 / tool_results 51,237 / system 0 / tools_channel 15,853
#: 换算出：middle 0.994、shrink_tools 0.622、tools 0.523、tool_dedupe 0.208。
#:
#: 用**率**而不是绝对值，是因为"组合收益"里与规模无关的那部分就在率里：
#: 大请求被压掉的比例和小请求差不多，绝对收益却差几十倍。
REF_MASS: dict[str, float] = {
    "history_other": 66111.0,
    "tool_results": 51237.0,
    "system": 1.0,          # 防除零；语料里没有 system 消息
    "tools_channel": 15853.0,
}


def _expand(meta: TileMeta) -> tuple[str, ...]:
    """瓦片能干掉的载荷桶（去重、保序）。"""
    out: list[str] = []
    for channel in tuple(getattr(meta, "targets", ()) or ()):
        for bucket in TARGET_BUCKETS.get(channel, ()):
            if bucket not in out:
                out.append(bucket)
    return tuple(out)


def rate_of(meta: TileMeta) -> float:
    """瓦片对目标桶的**去除率**（0..1）= 标定收益 / 标定时目标桶的质量。

    这是与请求规模**无关**的量，也正是可叠加的那个量（次模覆盖函数里
    每个集合元素贡献的覆盖率）；绝对收益由当前请求的桶质量乘出来。
    """
    buckets = _expand(meta)
    if not buckets:
        return 0.0
    denom = sum(REF_MASS.get(b, 0.0) for b in buckets)
    if denom <= 0:
        return 0.0
    return max(0.0, min(1.0, float(meta.gain) / denom))


def _gain(meta: TileMeta, st: "_State") -> float:
    """该瓦片相对**已选集合**的**边际**收益（次模覆盖函数的增量）。

        f(S) = Σ_b  mass[b] · max_{t∈S, b∈targets(t)} rate(t)

    单调次模 ⇒ 按 `gain/等效成本` 贪心有 `(1 − 1/e)` 近似保证
    （Nemhauser–Wolsey–Fisher 1978）。注意"收益可加"的背包近似在这里
    **没有**任何界可用：加性记账在真实语料上高估 132%。

    为什么必须这样：`middle` 把历史去掉 99.4% 之后，`tools` 再"省 2.68 万"
    是不可能的——那段内容已经被删掉了。

    无 `targets` 的瓦片（`facts`/`prefix`/`cache`…）没有可覆盖的质量，
    其收益本来就是加性的，退回 `gain_at`。
    """
    buckets = _expand(meta)
    if not buckets or not st.mass:
        return meta.gain_at(st.context_tokens)
    # 规模下限必须在这里也守住：次模路径用的是"率 × 质量"，绕过了 `gain_at`
    # 对 `min_context_tokens` 的判定。否则 `middle` 会在 1500 token 的短请求上
    # 以 0.994 的率报出一个可观收益，然后**什么都不做**——正是"静默不压缩"。
    if meta.min_context_tokens and st.context_tokens < meta.min_context_tokens:
        return 0.0
    rate = rate_of(meta)
    total = 0.0
    for bucket in buckets:
        delta = rate - st.rates.get(bucket, 0.0)
        if delta > 0:
            total += st.mass.get(bucket, 0.0) * delta
    # **质量折损**：丢了事实的"节省"不是节省——用户得重问一遍，整段 prompt 白花。
    # 期望收益 = 收益 × (1 − 实测事实丢失率)。
    kept = 1.0 - max(0.0, min(1.0, float(getattr(meta, "fact_loss", 0.0) or 0.0)))
    return total * kept


def mass_of(ir) -> dict[str, float]:
    """`ContextIR` → 各**载荷桶**的 token 质量（`compose(mass=...)` 的输入）。

    桶是互不重叠的划分，所以按桶求和不重复计数：
      * `history_other`  消息里除 system / 工具结果之外的部分
      * `tool_results`   工具结果（是 `history` 的子集；单列才能算 `tools` 的边际）
      * `system`         系统提示
      * `tools_channel`  工具 schema（不在 messages 里）
    """
    by_kind: dict[str, float] = {}
    for u in getattr(ir, "units", ()) or ():
        by_kind[u.kind] = by_kind.get(u.kind, 0.0) + float(u.tokens)
    total = float(getattr(ir, "total_tokens", 0.0))
    tool_results = by_kind.get("tool_result", 0.0)
    system = by_kind.get("system", 0.0)
    return {
        "history_other": max(0.0, total - tool_results - system),
        "tool_results": tool_results,
        "system": system,
        "tools_channel": float(getattr(ir, "tools_tokens", 0.0)),
    }


def break_even_cache_weight(meta: TileMeta, *, gain: float,
                            prefix_tokens: float,
                            history_tokens: float = 0.0,
                            horizon: float = 1.0) -> float:
    """它到底在"缓存折扣多大"的时候才划算？返回临界 `cache_weight`。

    破前缀罚 = base · (1 − 1/w) / H（H 对非幂等改写恒为 1）。
    令它等于收益：

        gain = base · (1 − 1/w) / H   ⇒   w* = 1 / (1 − gain·H/base)

    `w < w*` 时罚分小于收益 → 划算；`w > w*` → 净亏。
    `w` 是"命中 token 相对未命中 token 的便宜倍数"（DeepSeek 是 10），
    所以这个数直接把"要不要压缩历史"翻译成一个**价格问题**：
    云端缓存越便宜（w 越大），压缩历史越不划算。

    返回 `inf` 表示怎么罚都不亏（收益 ≥ 全部可毁缓存），0 表示永不划算。
    """
    if not meta.breaks_prefix:
        return math.inf
    base = float(prefix_tokens)
    if meta.placement in (Placement.HISTORY, Placement.ALL):
        base += float(history_tokens)
    if base <= 0:
        return math.inf
    eff_h = max(1.0, horizon) if meta.amortizes else 1.0
    need = float(gain) * eff_h / base
    if need <= 0:
        return 0.0
    if need >= 1.0:
        return math.inf
    return 1.0 / (1.0 - need)


def _is_free(cost: Cost) -> bool:
    """四维代价全部 ≤ 0（既不吃预算、也不吃本地时间/风险）。"""
    return (cost.tokens <= _EPS and cost.local_ms <= _EPS
            and cost.cloud_calls <= _EPS and cost.risk <= _EPS)


def _profitable(meta: TileMeta, cost: Cost, gain: float) -> bool:
    """选它是否改善目标：正收益，或零收益但完全免费（基础设施标记类）。

    `prefix` / `artifact` 这类瓦片 gain=0、代价=0：它们是"开关"不是"节省项"，
    必须能选；而 gain=0 却有代价（如 `facts` 的 20 token）在目标函数里是纯亏，
    必须跳过 —— 想要它被选中，就得在 `TileMeta.gain` 里给出真实收益。
    """
    if gain > 0:
        return True
    if gain < 0:
        return False
    # 零收益又免费：**只有开关类**（无 targets、不改内容，如 prefix/cache 标记）
    # 才值得跑。压缩类（有 targets）零收益意味着它压不动东西——跑了只会白花时间
    # 并引入质量风险，所以必须跳过（否则会出现"选中了一个什么都不做的瓦片"）。
    if _expand(meta):
        return False
    return _is_free(cost)


def _density(gain: float, cost: Cost) -> float:
    """gain/等效 token。零/负成本（净省）且正收益 → 无穷大（永远优先）。"""
    if gain <= 0:
        return 0.0
    if cost.tokens <= 0:
        return math.inf
    return gain / cost.tokens


def _fmt_density(value: float) -> str:
    return "∞" if value == math.inf else f"{value:g}"


def _group_rank_key(
        meta: TileMeta,
        cost: Cost,
        gain: float) -> tuple[float, float, float, float, float, float, str]:
    """互斥组内的总序：**密度降序 → 绝对收益降序** → 四维代价字典序 → 名字。

    为什么要"密度之后立刻比绝对收益"：零成本瓦片的密度都是 `∞`（分母为 0），
    只靠四维代价与名字决胜会**选出收益更小的那个**——实测踩过：
    `scp`(gain=1740) 与 `middle`(gain=1549) 同组且都零成本，按名字
    `middle` 排在前面，于是选中了它；而 `middle` 在"3 条消息 + 一条巨型日志"
    的输入上**什么都不做**（它要求消息数 > keepRecent+1），`scp` 却能压到 2 条。
    """
    return (-_density(gain, cost), -gain, cost.tokens, cost.local_ms,
            cost.cloud_calls, cost.risk, meta.name)


# ---------------------------------------------------------------- 内部状态


@dataclass
class _State:
    budget_tokens: float
    remaining_tokens: float
    remaining_ms: float
    remaining_risk: float
    prefix_tokens: float
    cache_weight: float
    min_gain: float
    #: 破前缀一次性代价的摊薄轮数（见 `TileMeta.effective_cost`）
    prefix_horizon: float = 1.0
    #: 允许的最大事实丢失率（0..1）。1.0 = 不设限
    max_fact_loss: float = 1.0
    #: 本次请求的输入规模（消息 + 工具 schema），用于把 gain 缩放到真实规模
    context_tokens: float = 0.0
    #: 各载荷桶的 token 质量（history_other / tool_results / system / tools_channel）
    mass: dict[str, float] = field(default_factory=dict)
    #: 每个桶当前已被选集合达到的最大去除率
    rates: dict[str, float] = field(default_factory=dict)
    selected: dict[str, TileMeta] = field(default_factory=dict)
    decided: dict[str, str] = field(default_factory=dict)
    group_choice: dict[str, str] = field(default_factory=dict)
    reasons: list[tuple[str, str]] = field(default_factory=list)
    order: list[str] = field(default_factory=list)
    gain: float = 0.0
    cost: Cost = Cost()
    #: 真正从预算里扣掉的**账面** token（不含破前缀机会成本）。
    #: 调用方要算"还剩多少预算"时必须用它，不能用 `cost.tokens`。
    book_tokens: float = 0.0

    @property
    def used_tokens(self) -> float:
        return self.budget_tokens - self.remaining_tokens

    @property
    def theta(self) -> float:
        return shadow_price(self.used_tokens, self.budget_tokens)


def _skip(meta: TileMeta, why: str, st: _State) -> None:
    st.reasons.append((meta.name, why))
    st.decided[meta.name] = "skipped"


def _requires_reject(meta: TileMeta, st: _State) -> str | None:
    """前提不满足的原因（与阶段无关，只在真正执行前判定）。"""
    missing = [req for req in meta.requires if req not in st.selected]
    if missing:
        return (f"跳过: 前置瓦片 {'、'.join(missing)} 未选中"
                f"（requires 未满足）")
    return None


def _budget_reject(meta: TileMeta, cost: Cost, st: _State) -> str | None:
    """与阶段无关的"买不起/不划算"原因：本地、风险、预算、收益门槛。

    互斥组比"谁更划算"时只能看这些（不能看 `requires`：它是 FORM 成员可能
    在更晚阶段才满足的前提，现在判它不满足会把本该等它的高密度成员误杀）。
    """
    # 质量门禁优先于预算：一个是"买不起"，一个是"买了也没用"。
    fl = float(getattr(meta, "fact_loss", 0.0) or 0.0)
    if fl > st.max_fact_loss + _EPS:
        return (f"跳过: 实测事实丢失率 {fl:.0%} 超过上限 "
                f"{st.max_fact_loss:.0%}（丢了事实的压缩不算省，用户得重问）")
    if cost.local_ms > st.remaining_ms + _EPS:
        return (f"跳过: 本地耗时 {cost.local_ms:g}ms > 剩余本地预算 "
                f"{max(0.0, st.remaining_ms):g}ms"
                f"（本地时间是手机上的硬约束；max_local_ms=0 时任何本地瓦片都不选）")
    if cost.risk > st.remaining_risk + _EPS:
        return (f"跳过: 质量风险 {cost.risk:g} > 剩余风险预算 "
                f"{max(0.0, st.remaining_risk):g}")
    # 预算只看**账面消耗**（真花出去的 token），不看破前缀罚。
    #
    # 为什么必须分开这两个口袋：破前缀是**机会成本**（本来能省下的折扣没了），
    # 不是"多花了多少 token"。把它塞进预算检查，会让一笔 10 万 token 的机会成本
    # 去撞一个 512 token 的预算——量级差三个数量级，结果就是组合器在默认配置下
    # **什么都选不了**（实测：长任务上 SCA 一个瓦片都没跑，看着像"没生效"）。
    # 机会成本该进的是**净收益比较**（gain vs 等效成本），那条在下面。
    if meta.cost.tokens > st.remaining_tokens + _EPS:
        return (f"跳过: 账面成本 {meta.cost.tokens:g} token > 剩余预算 "
                f"{max(0.0, st.remaining_tokens):g} token")
    gain = _gain(meta, st)
    # 收益与等效成本**同单位**（等效 token），所以净收益 = gain − cost。
    # 净亏的瓦片不该为了"把预算填满"而被选中——这正是"压缩 vs 前缀缓存"
    # 那笔账的落点：缓存折扣高时，改写历史的代价会超过它省下的 token。
    #
    # ⚠️ 只对 **FORM**（塑形）成立。理由：
    #   * DECIDE/CONTROL 的 gain 是**覆盖率/概率**（0..1），与 token 不可比；
    #   * FETCH（`facts`/`plan`/`memory`）花的是 token、换的是**质量**
    #     （记忆召回、计划可见性），那笔账必须由覆盖率层（`capability`）算，
    #     不能拿 token 净收益判死。
    if (meta.kind is TileKind.FORM
            and cost.tokens > _EPS and gain + _EPS < cost.tokens):
        extra = cost.tokens - meta.cost.tokens
        note = (f"；其中破前缀缓存罚 +{extra:g}（放弃缓存折扣，"
                f"账面 {meta.cost.tokens:g} → 等效 {cost.tokens:g}）"
                if extra > _EPS else "")
        return (f"跳过: 净亏（收益 {gain:g} < 等效成本 {cost.tokens:g} token{note}）")
    if gain + _EPS < st.min_gain:
        return f"跳过: gain={gain:g} < min_gain={st.min_gain:g}"
    if not _profitable(meta, cost, gain):
        return (f"跳过: gain={gain:g} 但等效成本非零"
                f"（token {cost.tokens:g} / 本地 {cost.local_ms:g}ms / "
                f"云调用 {cost.cloud_calls:g} / 风险 {cost.risk:g}）"
                f"→ 选了只花预算、不改善目标")
    return None


def _reject(meta: TileMeta, cost: Cost, st: _State) -> str | None:
    """完整可行性/划算性判定；可行时返回 None。检查顺序即"最该先说的理由"。"""
    return _requires_reject(meta, st) or _budget_reject(meta, cost, st)


def _take(meta: TileMeta, cost: Cost, st: _State, note: str = "") -> None:
    before = st.used_tokens
    penalty = cost.tokens - meta.cost.tokens
    pen = (f"，含破前缀罚 +{penalty:g}"
           if meta.breaks_prefix_cache and penalty > _EPS else "")
    gain = _gain(meta, st)
    rate = rate_of(meta)
    for bucket in _expand(meta):
        if rate > st.rates.get(bucket, 0.0):
            st.rates[bucket] = rate
    st.selected[meta.name] = meta
    st.gain += gain
    st.cost = st.cost + cost
    st.remaining_tokens -= meta.cost.tokens     # 预算按**账面**扣（见 `_budget_reject`）
    st.book_tokens += meta.cost.tokens
    st.remaining_ms -= cost.local_ms
    st.remaining_risk -= cost.risk
    st.order.append(meta.name)
    st.reasons.append((meta.name, (
        f"选中: {_kind_name(meta)} 阶段{note}，gain={gain:g}，"
        f"等效成本 {cost.tokens:g} token{pen}"
        f"（密度 {_fmt_density(_density(gain, cost))}），"
        f"预算 {before:g}→{st.used_tokens:g}/{st.budget_tokens:g}，"
        f"θ={st.theta:.3g}；剩余 {max(0.0, st.remaining_tokens):g} token / "
        f"{max(0.0, st.remaining_ms):g}ms / 风险 {max(0.0, st.remaining_risk):g}")))
    st.decided[meta.name] = "selected"


# ---------------------------------------------------------------- 阶段内顺序


def _stage_order(stage: Sequence[TileMeta], kind: TileKind | None, *,
                 prefix_tokens: float,
                 cache_weight: float,
                 prefix_horizon: float = 1.0) -> list[TileMeta]:
    """阶段内的拓扑序：前置边 + FORM 硬约束边，**可行者中密度最高**的先出队。

    这就是"成本效益贪心"（背包贪心）在偏序下的版本：密度 = gain/等效 token。
    只用名字排序会让低密度瓦片抢走预算，把一个高密度瓦片饿死。

    跨阶段的 requires 不在这里处理（由 `_reject` 用"已选中集合"兜住），
    环（约束表被改错）则把剩余瓦片按名字补在后面，交给 `_reject` 跳过 —— 不崩。
    """
    by_name = {meta.name: meta for meta in stage}
    names = set(by_name)
    succ: dict[str, set[str]] = {name: set() for name in names}
    indeg: dict[str, int] = {name: 0 for name in names}

    def priority(name: str) -> tuple[float, str]:
        cost = _effective(by_name[name], prefix_tokens, cache_weight,
                          prefix_horizon)
        return (-_density(by_name[name].gain, cost), name)

    def add_edge(before: str, after: str) -> None:
        if before in names and after in names and before != after \
                and after not in succ[before]:
            succ[before].add(after)
            indeg[after] += 1

    for meta in stage:
        for req in meta.requires:
            add_edge(req, meta.name)
    if kind is TileKind.FORM:
        # FORM 永不可交换：硬约束顺序必须体现在执行顺序里。
        for before, after, _why in FORM_ORDER_CONSTRAINTS:
            add_edge(before, after)

    heap = [priority(name) for name in names if indeg[name] == 0]
    heapq.heapify(heap)
    out: list[TileMeta] = []
    while heap:
        _, name = heapq.heappop(heap)
        out.append(by_name[name])
        for nxt in sorted(succ[name]):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                heapq.heappush(heap, priority(nxt))
    if len(out) != len(stage):
        done = {meta.name for meta in out}
        out.extend(sorted((meta for meta in stage if meta.name not in done),
                          key=lambda meta: meta.name))
    return out


# ---------------------------------------------------------------- 组合


def compose(metas: Iterable[TileMeta], *, budget_tokens: float,
            max_local_ms: float = 0.0, max_risk: float = 0.0,
            prefix_tokens: float = 0.0, min_gain: float = 0.0,
            cache_weight: float = 10.0, prefix_horizon: float = 1.0,
            context_tokens: float = 0.0,
            mass: Mapping[str, float] | None = None,
            max_fact_loss: float = 1.0) -> Selection:
    """在预算约束下分阶段贪心选瓦片。

    参数
    ----
    metas          瓦片声明（只读；`TileMeta`）。
    budget_tokens  等效 token 预算（**要求**显式给出；0 = 只能选零/负成本瓦片）。
    max_local_ms   累计本地耗时上限（默认 0 = 不接受任何本地耗时）。
    max_risk       累计质量风险上限（默认 0 = 不接受任何风险）。
    prefix_tokens  稳定前缀的规模，用于折算破前缀缓存罚（`effective_cost`）。
    min_gain       收益下限（低于它的瓦片跳过）。
    cache_weight   前缀折扣的倍数（默认 10，与 `TileMeta.effective_cost` 一致）。

    返回 `Selection`：`names` 是**执行顺序**（阶段序 + FORM 约束序），
    `reasons` 对每个声明过的瓦片给一条理由（选中的以"选中:"开头，
    跳过的一定以"跳过:"开头 —— "为什么没选 X"必须能从结果里直接读到）。
    """
    unique: dict[str, TileMeta] = {}
    for meta in metas or ():
        unique.setdefault(meta.name, meta)  # 重名保留第一个声明（注册表已去重）
    declared = list(unique.values())

    st = _State(
        budget_tokens=float(budget_tokens),
        remaining_tokens=float(budget_tokens),
        remaining_ms=float(max_local_ms),
        remaining_risk=float(max_risk),
        prefix_tokens=float(prefix_tokens),
        cache_weight=float(cache_weight),
        min_gain=float(min_gain),
        prefix_horizon=max(1.0, float(prefix_horizon)),
        context_tokens=float(context_tokens),
        mass=dict(mass or {}),
        max_fact_loss=max(0.0, min(1.0, float(max_fact_loss))),
    )

    # 互斥组：**全局**建索引（同组可能跨阶段，如 memory(FETCH) / scp(FORM)）。
    groups: dict[str, list[TileMeta]] = {}
    for meta in declared:
        if meta.exclusive_group:
            groups.setdefault(meta.exclusive_group, []).append(meta)

    for kind in STAGES:
        stage = [meta for meta in declared if _kind_of(meta) is kind]
        for meta in _stage_order(stage, kind,
                                 prefix_tokens=st.prefix_tokens,
                                 cache_weight=st.cache_weight,
                                 prefix_horizon=st.prefix_horizon):
            if meta.name in st.decided:
                continue
            cost = _effective(meta, st.prefix_tokens, st.cache_weight,
                              st.prefix_horizon, st)

            group = meta.exclusive_group
            if group:
                chosen = st.group_choice.get(group)
                if chosen:
                    d_win = _density(_gain(st.selected[chosen], st),
                                     _effective(st.selected[chosen],
                                                st.prefix_tokens,
                                                st.cache_weight,
                                                st.prefix_horizon, st))
                    _skip(meta, (f"跳过: 互斥组 {group} 已选 {chosen}"
                                 f"（同组最多一个；本瓦片密度 "
                                 f"{_fmt_density(_density(_gain(meta, st), cost))}，"
                                 f"入选者密度 {_fmt_density(d_win)}）"), st)
                    continue

                # 组内排序是全局的：只按"买得起/划算"（不看 requires，见
                # `_budget_reject` 的说明）排，取第一个可行者。
                ranked = sorted(groups[group], key=lambda m: _group_rank_key(
                    m, _effective(m, st.prefix_tokens, st.cache_weight,
                                  st.prefix_horizon, st), _gain(m, st)))
                best: TileMeta | None = None
                best_cost: Cost | None = None
                first_reason: str | None = None
                for cand in ranked:
                    cand_cost = _effective(cand, st.prefix_tokens,
                                           st.cache_weight, st.prefix_horizon, st)
                    why = _budget_reject(cand, cand_cost, st)
                    if why is None:
                        best, best_cost = cand, cand_cost
                        break
                    if first_reason is None:
                        first_reason = f"{cand.name}: {why}"
                if best is None or best_cost is None:
                    _skip(meta, (f"跳过: 互斥组 {group} 内没有可行成员"
                                 f"（最优候选也不可行 → {first_reason}）"), st)
                    continue
                if best.name != meta.name:
                    d_best = _density(_gain(best, st), best_cost)
                    d_self = _density(_gain(meta, st), cost)
                    how = ("密度更高" if d_best > d_self else
                           "密度相同，按四维代价字典序/名字决胜")
                    _skip(meta, (f"跳过: 互斥组 {group} 选 {best.name}"
                                 f"（{how}：{_fmt_density(d_best)} vs "
                                 f"{_fmt_density(d_self)}；同组最多一个）"), st)
                    continue
                why = _requires_reject(meta, st)
                if why is not None:
                    # 组内最划算的是自己，但前提还没满足：让组保持"未定案"，
                    # 让后面真正可行的成员（或本瓦片在后续阶段）再争一次。
                    _skip(meta, why, st)
                    continue
                _take(meta, cost, st, note=(
                    f"（互斥组 {group} 内 gain/等效成本 最高，密度 "
                    f"{_fmt_density(_density(_gain(meta, st), cost))}）"))
                st.group_choice[group] = meta.name
                continue

            why = _reject(meta, cost, st)
            if why is not None:
                _skip(meta, why, st)
                continue
            _take(meta, cost, st)

    # 兜底：未知 kind 等任何漏网瓦片也必须有一条"跳过"理由。
    for meta in declared:
        if meta.name not in st.decided:
            _skip(meta, (f"跳过: kind={_kind_name(meta)!r} 不属于任何已知阶段"
                         f"（{', '.join(k.value for k in STAGES)}）"), st)

    phase_a = [name for name in st.order
               if unique[name].phase is Phase.A]
    phase_b = [name for name in st.order
               if unique[name].phase is Phase.B]
    return Selection(names=list(st.order), phase_a=phase_a, phase_b=phase_b,
                     gain=st.gain, cost=st.cost, book_tokens=st.book_tokens,
                     reasons=list(st.reasons),
                     shadow_price=shadow_price(st.used_tokens,
                                               st.budget_tokens))


# ---------------------------------------------------------------- 在线判决


def select_online(metas: Iterable[TileMeta], *, theta: float, mu: float,
                  prefix_tokens: float = 0.0, cache_weight: float = 10.0,
                  prefix_horizon: float = 1.0,
                  context_tokens: float = 0.0,
                  min_gain: float = 0.0,
                  max_local_ms: float = math.inf,
                  max_risk: float = math.inf) -> list[str]:
    """O(1)/瓦片的价格判决：`gain ≥ θ·等效token + μ·local_ms`。

    用途：流式/在线场景下无法预知后面的瓦片，用 `compose` 算出的 θ（或
    `shadow_price(已用, 预算)`）当门槛，避免早期低密度瓦片把预算吃光。

    * 同组（`exclusive_group`）只保留 `gain/等效成本` 最高的成员（与 `compose`
      同一套排序键，跨阶段也按全局比较）；
    * `requires` 用闭包裁剪：依赖被价格判决拒掉 → 依赖者也拒掉（至多 O(n·d) 轮）；
    * **不**做硬 token 预算截断（在线拿不到全局预算），这由离线 `compose` 负责；
      但可选的 `max_local_ms` / `max_risk` 是**单瓦片**上限：调用方传
      `max_local_ms=0` 就能复现"0 本地时间预算"的离线结论（累计预算仍需调用方
      自己递减后传入）；
    * 返回按 `(KIND_ORDER, 名字)` 排序的瓦片名（稳定的执行顺序候选）。
    """
    unique: dict[str, TileMeta] = {}
    for meta in metas or ():
        unique.setdefault(meta.name, meta)

    theta = float(theta)
    mu = float(mu)
    admitted: dict[str, tuple[TileMeta, Cost]] = {}
    group_best: dict[str, tuple[tuple, TileMeta, Cost]] = {}

    horizon = max(1.0, float(prefix_horizon))
    ctx_tokens = float(context_tokens)
    for meta in unique.values():
        cost = _effective(meta, prefix_tokens, cache_weight, horizon)
        gain = meta.gain_at(ctx_tokens)
        if gain + _EPS < min_gain:
            continue
        if cost.local_ms > max_local_ms + _EPS:
            continue
        if cost.risk > max_risk + _EPS:
            continue
        if not _profitable(meta, cost, gain):
            continue
        price = theta * cost.tokens + mu * cost.local_ms
        if gain + _EPS < price:
            continue
        if not meta.exclusive_group:
            admitted[meta.name] = (meta, cost)
            continue
        key = _group_rank_key(meta, cost, gain)
        current = group_best.get(meta.exclusive_group)
        if current is None or key < current[0]:
            group_best[meta.exclusive_group] = (key, meta, cost)

    for _key, meta, cost in group_best.values():
        admitted[meta.name] = (meta, cost)

    changed = True
    while changed:
        changed = False
        for name in [n for n, (meta, _c) in admitted.items()
                     if any(req not in admitted for req in meta.requires)]:
            del admitted[name]
            changed = True

    return [name for name, (_meta, _cost) in
            sorted(admitted.items(), key=lambda kv: _order_key(kv[1][0]))]


__all__ = ["STAGES", "Selection", "compose", "select_online", "shadow_price"]
