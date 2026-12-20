"""路由：按「预估输出长度」分诊，而不是按「任务难度」。

为什么是这个维度（200 条实测得出，不是设计出来的）：

    输出长度      本地 p50     云端 p50     胜者
    0–8 tok       1,020 ms     2,612 ms    本地
    9–24 tok      3,448 ms     2,958 ms    云端
    25–48 tok     5,287 ms     3,423 ms    云端
    >48 tok       6,701 ms     3,499 ms    云端

本地生成速度约 7.5 tok/s，且**生成占 extract 总延迟的 85%**（prefill 只占小头）。
所以延迟几乎完全由输出 token 数决定，而输出长度在请求发出前就能估——这让路由
从"预测模型能力"（难、易错）降级为"查表 + 比较大小"（确定、可审计）。

已被实测否决的三条路（不要再试）：
  * 紧凑位置数组（砍 token）：准确率 8%
  * 字段 5 → 3：准确率 75% → 58%，延迟仍 4.7 s
  * 接地证书：精确率 80.8%，不足 α=5%

因此本路由的结论是**收缩本地战线**：本地只接短输出任务。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

from .config import T_LOCAL_MS, budget_for
from .schema import Task, Trace

#: 各技能的输出 token 预估（来自本机 200 条实测 p50）。
#: 这些数字必须随模型/量化档重新校准，不能跨设备照搬。
PREDICTED_OUT_TOKENS: dict[str, int] = {
    "classify": 2,
    "label": 2,
    "extract": 48,
    "rewrite": 16,
    "summarize": 22,
}

#: 本地只接这个长度以内的输出。12 token ≈ 1.6 s 生成 + prefill，留出余量。
N_LOCAL_MAX_TOKENS = int(os.getenv("HELIX_N_LOCAL_MAX", "12"))

#: 本地生成速度（tok/s），用于预估延迟。模型/量化变了要重测。
LOCAL_TOK_PER_SEC = float(os.getenv("HELIX_LOCAL_TOK_S", "7.5"))

#: 前缀命中时的 prefill 开销（ms）。
LOCAL_PREFILL_MS = 170.0

#: 技能级策略表 —— 由 helix/tools/simulate_router.py 在真实双跑轨迹上标定得出。
#: 取值：
#:   "local"     本地更准且预算内可达 → 本地
#:   "cloud"     本地明显更差或延迟不可接受 → 云端
#:   "undecided" 判分不可信（自由文本），暂定云端，等接语义判分后重标
#:
#: 依据（200 条实测，本机 Qwen2.5-1.5B）：
#:   classify 本地 57% / 云端 99%  → 本地准确率差，但证书能兜住（提交错误 0%），
#:                                    且顺序校准后自主率 65.7%，保留 local
#:   extract  本地 75% / 云端 59%  → **本地更准**，8s 预算内有效自主 42.9%，保留 local
#:   rewrite  语义判分后 本地 71% / 云端 100% → cloud
#:   summarize 语义判分后 本地 21% / 云端 36% → cloud（都差，但云端更好）
SKILL_STRATEGY: dict[str, str] = {
    # classify：确定性工件未命中时**直接走云端，跳过本地模型**。
    # 实测（70 条）：①定②本地③云 = 71.4% 准确率；①定②云 = 95.7%；全云 = 98.6%。
    # 本地 1.5B 在分类上只有 57–71%，放进链路里是**净负贡献**。
    "classify": "cloud",
    "label": "cloud",
    # extract：本地 75% 反而高于云端 59%，保留本地（受 8s 预算约束）。
    "extract": "local",
    "rewrite": "cloud",
    "summarize": "cloud",
}

#: 各技能的执行层顺序。deterministic = 工件（µs，$0，精确 95%）。
TIER_ORDER: dict[str, tuple[str, ...]] = {
    "classify": ("deterministic", "cloud"),
    "label": ("deterministic", "cloud"),
    "extract": ("deterministic", "local"),
    "rewrite": ("cloud",),
    "summarize": ("cloud",),
}


@dataclass
class RouteDecision:
    target: str                 # "local" | "cloud"
    reason: str
    skill: str = ""
    predicted_out_tokens: int = 0
    estimated_local_ms: float = 0.0
    budget_ms: float = T_LOCAL_MS
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target, "reason": self.reason, "skill": self.skill,
            "predicted_out_tokens": self.predicted_out_tokens,
            "estimated_local_ms": round(self.estimated_local_ms, 1),
            "budget_ms": self.budget_ms, "meta": self.meta,
        }


def predicted_tokens(skill: str | None, task: Task | None = None) -> int:
    """预估输出 token 数。任务自带的 meta.expected_tokens 优先。"""
    if task is not None and isinstance(task.meta, dict):
        v = task.meta.get("expected_tokens")
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
    return PREDICTED_OUT_TOKENS.get((skill or "").strip().lower(), 32)


def estimate_local_ms(n_out: int, *, cached_prefix: bool = True) -> float:
    prefill = LOCAL_PREFILL_MS if cached_prefix else 3000.0
    return prefill + 1000.0 * max(0, n_out) / LOCAL_TOK_PER_SEC


def route(task: Task, *, privacy: bool = False, online: bool = True,
          skill: str | None = None,
          deterministic_layer=None) -> RouteDecision:
    """决定这条任务走本地还是云端。

    优先级（顺序即优先级，高者先）：
      1. 离线            → 本地（无选择）
      2. 隐私域          → 本地（硬约束，不看延迟）
      3. 输出长度 ≤ 阈值 → 本地
      4. 预估延迟 ≤ 预算 → 本地
      5. 其余            → 云端
    """
    sk = (skill or task.skill or "").strip().lower()
    n_out = predicted_tokens(sk, task)
    budget = budget_for(sk)
    est = estimate_local_ms(n_out)
    strategy = SKILL_STRATEGY.get(sk)

    # 第 0 层：确定性工件。命中即提交，不叫模型、不叫云端。
    if deterministic_layer is not None:
        try:
            res = deterministic_layer.resolve(task.text or "")
        except Exception:  # noqa: BLE001 - 工件层故障绝不能拖垮路由
            res = None
        if res is not None and getattr(res, "hit", False):
            return RouteDecision("deterministic", f"工件一致判定：{res.label}",
                                 sk, 0, 0.05, budget,
                                 meta={"label": res.label, "sources": res.sources})

    if not online:
        return RouteDecision("local", "离线：无云端可选", sk, n_out, est, budget)
    if privacy:
        return RouteDecision("local", "隐私约束：数据不得出设备", sk, n_out, est, budget)
    # 技能级策略优先：这是从真实双跑标定出来的，比通用长度规则可靠
    if strategy == "cloud":
        return RouteDecision("cloud", "技能策略=cloud：本地在该技能上不划算",
                             sk, n_out, est, budget)
    if strategy == "undecided":
        # 判分不可信时不做本地化决策，默认云端（更稳），等语义判分接上再重标
        return RouteDecision("cloud", "技能判分不可信（undecided），暂定云端",
                             sk, n_out, est, budget)
    if n_out <= N_LOCAL_MAX_TOKENS:
        if est <= budget:
            return RouteDecision("local", f"短输出 {n_out}≤{N_LOCAL_MAX_TOKENS} tok 且预估 {est:.0f}ms ≤ 预算",
                                 sk, n_out, est, budget)
        return RouteDecision("cloud", f"短输出但预估 {est:.0f}ms 超预算 {budget:.0f}ms",
                             sk, n_out, est, budget)
    if est <= budget:
        note = "（技能未标定，按长度+预算兜底）" if strategy is None else ""
        return RouteDecision("local", f"预估 {est:.0f}ms 在预算内（{n_out} tok）{note}",
                             sk, n_out, est, budget)
    return RouteDecision("cloud", f"预估 {est:.0f}ms 超预算 {budget:.0f}ms（{n_out} tok > {N_LOCAL_MAX_TOKENS}）",
                         sk, n_out, est, budget)


def route_trace(trace: Trace, **kw: Any) -> RouteDecision:
    return route(trace.task, privacy=bool(trace.task.meta.get("private")), **kw)
