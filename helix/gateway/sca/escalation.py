"""覆盖率未达标时的升级决策（`unmet` → 行动，而不是硬发）。

## 为什么需要这一层

`assurance` 会算出"必需的上下文覆盖没达标"（例如要求 `recall` 0.6，
但预算只够 0），可它**只是报了警**，请求照样发给云端。一个明知上下文不够的
回答比慢一点更糟：模型会自信地编。

## 四个动作

| 动作 | 做什么 | 代价 |
|---|---|---|
| `ignore` | 记录后照发 | 质量风险自担（旧的默认行为） |
| `widen` | 扩大保证层预算再选一轮 | 多花 token，一次 |
| `local` | 不发云端，改走本地 | 本地更懂本地上下文；质量换速度 |
| `refuse` | 拒发云端，返回"缺哪项能力" | 用户会看到失败，但不会看到编造 |

默认 `widen`：先试更贵的检索，还不行再照发并标记 `degraded`。
把 `sca_unmet_action` 设成 `local`/`refuse` 才是严格模式。

## 为什么不是"总是 refuse"

覆盖率下限是个**策略**而不是物理约束：`recall` 0.6 只意味着"希望有 60% 把握
能召回相关历史"，达不到也常常能答对。默认强行拒绝会把可用性打没，
所以默认是"先补救、再降级标记"，严格与否交给配置。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class UnmetAction(str, Enum):
    """覆盖率不达标时的动作。"""

    IGNORE = "ignore"
    WIDEN = "widen"
    LOCAL = "local"
    REFUSE = "refuse"


_ALIASES = {
    "ignore": UnmetAction.IGNORE, "none": UnmetAction.IGNORE,
    "widen": UnmetAction.WIDEN, "retry": UnmetAction.WIDEN,
    "local": UnmetAction.LOCAL,
    "refuse": UnmetAction.REFUSE, "reject": UnmetAction.REFUSE,
}


def parse_action(value: str | UnmetAction | None) -> UnmetAction:
    """容忍配置里的拼写差异；无法识别时退回 `widen`（保守但不是静默忽略）。"""
    if isinstance(value, UnmetAction):
        return value
    return _ALIASES.get(str(value or "").strip().lower(), UnmetAction.WIDEN)


#: 补救手段（按顺序尝试；"扩大预算"永远排在最后，因为它最贵且最钝）
REMEDY_RETRIEVAL = "retrieval"     # 提高检索 k、放宽阈值，重新取上下文
REMEDY_BUDGET = "budget"           # 扩大保证层 token 预算
REMEDIES: tuple[str, ...] = (REMEDY_RETRIEVAL, REMEDY_BUDGET)


@dataclass(frozen=True)
class EscalationPolicy:
    """升级策略。`max_widen_rounds` 限制"再试一次"的次数，避免无限加预算。

    `remedies` 是补救顺序。**先检索后预算**：检索只是多查几条记忆（几乎免费），
    而加预算是实打实多花 token；先用便宜的。

    ⚠️ 早期只有 `budget` 一种手段，于是"上下文不够"的唯一解就是加钱——
    而真正缺的信息通常不在预算里，在**没被检索出来**里。
    """

    action: UnmetAction = UnmetAction.WIDEN
    widen_factor: float = 2.0
    max_widen_rounds: int = 1
    remedies: tuple[str, ...] = REMEDIES

    @classmethod
    def from_config(cls, cfg) -> "EscalationPolicy":
        return cls(
            action=parse_action(getattr(cfg, "sca_unmet_action", "widen")),
            widen_factor=max(1.0, float(getattr(
                cfg, "sca_assurance_widen_factor", 2.0) or 2.0)),
            max_widen_rounds=max(0, int(getattr(
                cfg, "sca_assurance_max_widen_rounds", 1) or 0)),
            remedies=tuple(getattr(cfg, "sca_unmet_remedies", REMEDIES)
                           or REMEDIES),
        )


@dataclass(frozen=True)
class Escalation:
    """一次升级决策的结果。"""

    action: UnmetAction
    unmet: tuple[str, ...] = ()
    coverage: dict[str, float] = field(default_factory=dict)
    #: `widen` 时建议的新预算；其它动作为 0
    widened_budget: float = 0.0
    #: 人话理由（进日志/`sca_stats`）
    reason: str = ""

    @property
    def blocked(self) -> bool:
        """是否**禁止**把这次请求发给云端。"""
        return self.action in (UnmetAction.LOCAL, UnmetAction.REFUSE)

    @property
    def degraded(self) -> bool:
        """是否带着"覆盖不足"继续发（要记录，不能静默）。"""
        return self.action is UnmetAction.IGNORE and bool(self.unmet)


def decide(plan, *, policy: EscalationPolicy, budget: float,
           widen_round: int = 0) -> Escalation:
    """由保证层的结果决定下一步。

    `widen_round` 是已经补救过几轮（调用方维护）：达到 `max_widen_rounds`
    后不再建议 `widen`，而是降级为 `ignore`（标记 degraded）或策略指定的动作。
    """
    unmet = tuple(getattr(plan, "unmet", ()) or ())
    coverage = dict(getattr(plan, "coverage", {}) or {})
    if not unmet:
        return Escalation(action=UnmetAction.IGNORE, coverage=coverage,
                          reason="覆盖达标")

    detail = "、".join(f"{c}={coverage.get(c, 0.0):.0%}" for c in unmet)
    if policy.action is UnmetAction.WIDEN:
        if widen_round < policy.max_widen_rounds:
            return Escalation(
                action=UnmetAction.WIDEN, unmet=unmet, coverage=coverage,
                widened_budget=max(0.0, float(budget)) * policy.widen_factor,
                reason=f"覆盖未达标（{detail}）→ 扩大保证层预算 "
                       f"×{policy.widen_factor:g} 再试一次")
        # 补不上了：不要再拦路，但必须留痕
        return Escalation(
            action=UnmetAction.IGNORE, unmet=unmet, coverage=coverage,
            reason=f"覆盖未达标（{detail}），已补救 {widen_round} 轮仍不足 → "
                   f"照发并标记 degraded")
    if policy.action is UnmetAction.LOCAL:
        return Escalation(
            action=UnmetAction.LOCAL, unmet=unmet, coverage=coverage,
            reason=f"覆盖未达标（{detail}）→ 不发云端，改走本地")
    if policy.action is UnmetAction.REFUSE:
        return Escalation(
            action=UnmetAction.REFUSE, unmet=unmet, coverage=coverage,
            reason=f"覆盖未达标（{detail}）→ 拒发，缺少能力："
                   f"{'、'.join(unmet)}")
    return Escalation(action=UnmetAction.IGNORE, unmet=unmet, coverage=coverage,
                      reason=f"覆盖未达标（{detail}）→ 按策略忽略")
