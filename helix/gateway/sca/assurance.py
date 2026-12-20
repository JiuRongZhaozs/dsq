"""保证层（assurance）：把"覆盖率"当成第一目标，token 当第二目标。

## 为什么需要它

`compose` 的目标函数是**token**：`gain − 等效成本`。这个目标对塑形瓦片是对的，
但对 `facts` / `plan` / `memory` 完全错——它们花 token 换的是**质量**
（事实在场、计划可见、记忆召回），在 token 口径下永远是净亏，于是被永久判死。
实测：`facts` gain −164 < 成本 20，`plan`/`memory` gain 0 而成本 17/120，
在净亏规则下**一个都选不上**。

## 为什么不给质量编一个 token 汇率

那需要回答"一次记忆召回值多少 token"，谁答都是拍。硬编一个数会把
两种不可比的量塞进同一个标量目标里，之后所有结论都建立在这个拍出来的数上。

## 做法：词法序（lexicographic）双目标

    第一目标：满足 `required` 覆盖率下限（保证层，本模块）
    第二目标：在**剩余**预算下最大化 token 净收益（`compose`）

这正是多目标优化里的**字典序**处理：先满足硬性保证，再在可行域里优化。
好处是：不需要汇率、两级各自的判据都是本来的单位（覆盖率 vs token），
而且"为了保证肯花多少 token"变成一个显式的预算切分，而不是藏起来的系数。

与 `capability.select_guards` 的分工：那条路径收窄**能力边界**（哪些操作允许），
这条路径补**上下文覆盖**（哪些信息必须出现在提示里）。两者都独立于 token 优化。

## 贪心与其近似界

覆盖率是单调次模的（每个能力取"已选集合里的最大覆盖率"），所以在预算约束下
按 `覆盖率增量 / token 成本` 贪心 → 经典的最大覆盖近似 `(1 − 1/e)`
（带基数的预算版本约 `(1 − 1/e)/2`，Khuller–Moss–Naor 1999）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Sequence

from .kinds import Cost, TileMeta

_EPS = 1e-9


@dataclass
class AssurancePlan:
    """保证层的选择结果（与 `compose.Selection` 独立，因为口径不同）。"""

    names: list[str] = field(default_factory=list)
    #: 已选瓦片对各项必需能力达到的最大覆盖率
    coverage: dict[str, float] = field(default_factory=dict)
    #: 仍未达标的必需能力
    unmet: list[str] = field(default_factory=list)
    #: 每项能力在**现有瓦片下**的最大可达覆盖率（与预算无关）。
    #: 用来区分"预算不够"与"根本到不了"——后者是配置错了，会永久显示降级。
    achievable: dict[str, float] = field(default_factory=dict)
    #: 配置层面的问题（如"下限 90% 但最大可达 70%"）
    warnings: list[str] = field(default_factory=list)
    #: 保证层花掉的 token
    cost_tokens: float = 0.0
    #: (瓦片名, 理由)；跳过的一律以"跳过:"开头
    reasons: list[tuple[str, str]] = field(default_factory=list)

    @property
    def total_coverage(self) -> float:
        return sum(self.coverage.values())

    def explain(self, name: str) -> str:
        return next((why for n, why in self.reasons if n == name), "")


def _density(meta: TileMeta) -> float:
    """覆盖率增量 / token 成本（零成本 → 无穷大）。"""
    cost = max(0.0, float(meta.cost.tokens))
    gain = _coverage_of(meta)
    if gain <= 0:
        return 0.0
    return float("inf") if cost <= _EPS else gain / cost


def _assures(meta: TileMeta) -> tuple[str, ...]:
    return tuple(getattr(meta, "assures", ()) or ())


def _coverage_of(meta: TileMeta) -> float:
    """它对所声明的每项能力的**标称覆盖率**（0..1，可靠性）。"""
    return max(0.0, min(1.0, float(getattr(meta, "coverage_gain", 0.0))))


def _effective_coverage(meta: TileMeta, evidence: dict[str, float] | None) -> float:
    """**实际**覆盖率 = 标称覆盖率 × 证据系数。

    为什么必须由证据打折：`memory` 声明能保证 `recall` 0.7，但如果这一轮
    根本没检索到任何片段（`mem_text` 为空），它什么也没保证——声称 0.7 就是
    在自欺。证据系数由调用方给：检索到内容 → 1.0，没检索到 → 0.0。

    这也是"补救"能生效的前提：检索扩大后证据从 0 变 1，覆盖率才会真的上去。
    """
    nominal = _coverage_of(meta)
    if not evidence:
        return nominal
    scale = 1.0
    for cap in _assures(meta):
        if cap in evidence:
            scale = min(scale, max(0.0, min(1.0, float(evidence[cap]))))
    return nominal * scale


def select_assurance(metas: Iterable[TileMeta], *, required: Sequence[str] = (),
                     budget_tokens: float = 0.0,
                     min_coverage: float = 0.0,
                     evidence: dict[str, float] | None = None) -> AssurancePlan:
    """在 `required` 里挑瓦片，尽量把每项必需能力覆盖到 `min_coverage`。

    参数
    ----
    required       必需能力名（例如 `("recall",)`）。空 = 什么都不保证，返回空计划。
    budget_tokens  保证层可用的 token 预算（**第一目标的预算**，由调用方从总预算里
                   切出来；切多少是显式的策略，不是藏在系数里）。
    evidence       能力名 → 证据系数（0..1）。例如 `mem_text` 非空时
                   `{"recall": 1.0}`、为空时 `{"recall": 0.0}`。
                   缺省 None = 不打折（纯按声明算）。
    min_coverage   覆盖率**下限**。0 = 没有下限（在预算内能覆盖多少覆盖多少，
                   这是默认）；>0 时低于它会被列进 `unmet` 报警。
                   注意单个瓦片的 `coverage_gain` 通常 < 1（例如 `memory` 0.7），
                   所以除非有冗余瓦片，下限设成 1.0 必然报"未达标"。
    """
    plan = AssurancePlan()
    required = tuple(dict.fromkeys(str(r) for r in required or ()))
    if not required:
        return plan          # 没有保证需求 → 不乱选（默认不动任何东西）

    plan.coverage = {name: 0.0 for name in required}
    budget = max(0.0, float(budget_tokens))

    # 可达性：不看预算，只看有没有瓦片能保证它。预算不够是**暂时**的，
    # 没有瓦片能保证是**配置错**——两者混在一起会让系统永久显示降级，
    # 谁也不会去查（踩过：min_coverage 设 0.9 而单个瓦片只有 0.7）。
    for meta in metas or ():
        for cap in _assures(meta):
            if cap in plan.coverage:
                plan.achievable[cap] = max(
                    plan.achievable.get(cap, 0.0),
                    _effective_coverage(meta, evidence))
    for cap in required:
        best = plan.achievable.get(cap, 0.0)
        if best + _EPS < min_coverage:
            plan.warnings.append(
                f"{cap}: 下限 {min_coverage:.0%} 不可达（现有瓦片最高 {best:.0%}）")

    # 只保留"能保证某个必需能力"的瓦片
    candidates = [m for m in metas or ()
                  if set(_assures(m)) & set(required)
                  and _effective_coverage(m, evidence) > 0]
    if not candidates:
        plan.unmet = [n for n in required if plan.coverage[n] + _EPS < min_coverage]
        for name in required:
            plan.reasons.append((name, "跳过: 没有瓦片声明能保证这项能力"))
        return plan

    skipped: dict[str, str] = {}
    while True:
        # 覆盖目标：有下限就冲下限，没有下限就"能覆盖多少覆盖多少"（上限 1.0）
        target = min_coverage if min_coverage > 0 else 1.0
        need = [n for n in required if plan.coverage[n] + _EPS < target]
        if not need:
            break
        # 每轮重算边际（次模：已有覆盖率的能力，增量会变小）
        ranked: list[tuple[float, float, str, TileMeta]] = []
        for meta in candidates:
            if meta.name in plan.names or meta.name in skipped:
                continue
            gain = 0.0
            for cap in _assures(meta):
                if cap in plan.coverage and cap in need:
                    gain += max(0.0, _effective_coverage(meta, evidence)
                                - plan.coverage[cap])
            if gain <= _EPS:
                continue
            ranked.append((-_density_after(meta, gain), meta.cost.tokens,
                           meta.name, meta))
        if not ranked:
            break
        ranked.sort()
        _, cost_tokens, name, meta = ranked[0]
        if plan.cost_tokens + cost_tokens > budget + _EPS:
            skipped[name] = (f"跳过: 覆盖 {list(_assures(meta))} 需 "
                             f"{cost_tokens:g} token > 保证层剩余预算 "
                             f"{max(0.0, budget - plan.cost_tokens):g}")
            continue
        plan.names.append(name)
        plan.cost_tokens += cost_tokens
        for cap in _assures(meta):
            if cap in plan.coverage:
                plan.coverage[cap] = max(plan.coverage[cap],
                                         _effective_coverage(meta, evidence))
        plan.reasons.append((name, (
            f"选中: 保证 {list(_assures(meta))}（覆盖 "
            f"{_effective_coverage(meta, evidence):.0%}，"
            f"成本 {cost_tokens:g} token）")))

    plan.unmet = [n for n in required if plan.coverage[n] + _EPS < min_coverage]
    for name in plan.unmet:
        best = plan.achievable.get(name, 0.0)
        if best + _EPS < min_coverage:
            why = (f"（下限不可达：现有瓦片最高只能到 {best:.0%}——"
                   f"要么调低下限，要么加声明该能力的瓦片）")
        elif budget > 0:
            why = f"（预算 {budget:g} token 不足以买到它）"
        else:
            why = "（保证层预算为 0）"
        plan.reasons.append((name, (
            f"未达标: 覆盖率 {plan.coverage[name]:.0%} < {min_coverage:.0%}{why}")))
    for name, why in skipped.items():
        plan.reasons.append((name, why))
    return plan


def _density_after(meta: TileMeta, gain: float) -> float:
    """按**本轮边际**覆盖率算密度（分母仍是它自己的 token 成本）。"""
    cost = max(0.0, float(meta.cost.tokens))
    return float("inf") if cost <= _EPS else gain / cost
