"""ACI（Adaptive Conformal Inference）在线风险水位.

公式（严格按任务定义，不在子模块里改阈值）::

    alpha_{t+1} = alpha_t + gamma * (ALPHA - err_t)      gamma = 0.005

其中 `err_t ∈ {0,1}` 是第 t 条**已提交**样本的真实错误标记，`ALPHA` 是
`helix.core.config.ALPHA` 给出的目标错误率（风险预算）。

语义: err 高于目标 -> alpha 变小（更保守、预测集更大、更少出错）；
      err 低于目标 -> alpha 变大（放松风险预算）。

实现纪律:
  * **按样本时间序递推**：先按 `ts` 升序，同 ts 用 `trace_id` 字典序稳定排序，
    然后逐条更新。不做"批量平均后一步更新"这种假递推。
  * **全量重放**：每次 dash 都从 ALPHA 起按序重放当前全部日志。这样同一份
    traces.jsonl 在任何机器上得到**同一个 alpha**（可复现），也避免增量续跑
    因日志乱序/回填而漂移。
  * **持久化**：结果写 `<state_dir>/aci.json`，含 alpha / 步数 / clamp 次数 /
    上次 alpha，便于跨周观察漂移。
  * alpha 夹在 [ALPHA_MIN, ALPHA_MAX]，触发夹取会计数（不静默截断）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from helix.core import ALPHA, load_json, save_json

GAMMA_ACI = 0.005
ALPHA_MIN = 0.001
ALPHA_MAX = 0.500
KEEP_TAIL = 50


@dataclass(frozen=True)
class Sample:
    """一条已标注的提交样本。err=1 表示提交的答案错误。"""

    ts: float
    trace_id: str
    err: int


@dataclass
class ACIResult:
    alpha: float
    target: float
    gamma: float
    steps: int
    clamped: int
    start_alpha: float
    err_rate: float | None
    tail: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "alpha": round(self.alpha, 6),
            "target_alpha": self.target,
            "gamma": self.gamma,
            "steps": self.steps,
            "clamped": self.clamped,
            "start_alpha": self.start_alpha,
            "err_rate": None if self.err_rate is None else round(self.err_rate, 6),
            "tail": list(self.tail),
        }


def sort_samples(samples: Iterable[Sample]) -> list[Sample]:
    """按时间序排序；同 ts 用 trace_id 保证确定性（跨进程可复现）。"""
    return sorted(samples, key=lambda s: (float(s.ts), str(s.trace_id)))


def replay(
    samples: Iterable[Sample],
    *,
    target: float = ALPHA,
    gamma: float = GAMMA_ACI,
    alpha_min: float = ALPHA_MIN,
    alpha_max: float = ALPHA_MAX,
) -> ACIResult:
    """从 ALPHA 起按样本顺序逐条递推 alpha。"""
    ordered = sort_samples(samples)
    alpha = float(target)
    start = alpha
    clamped = 0
    tail: list[dict[str, Any]] = []
    errs: list[int] = []

    for s in ordered:
        err = 1 if int(s.err) else 0
        errs.append(err)
        before = alpha
        alpha = alpha + gamma * (target - err)  # HERE 是唯一的更新式
        if alpha < alpha_min:
            alpha = alpha_min
            clamped += 1
        elif alpha > alpha_max:
            alpha = alpha_max
            clamped += 1
        entry = {
            "ts": round(float(s.ts), 3),
            "trace_id": s.trace_id,
            "err": err,
            "alpha_before": round(before, 6),
            "alpha_after": round(alpha, 6),
        }
        tail.append(entry)
        if len(tail) > KEEP_TAIL:
            tail.pop(0)

    steps = len(ordered)
    err_rate = (sum(errs) / steps) if steps else None
    return ACIResult(
        alpha=alpha,
        target=float(target),
        gamma=float(gamma),
        steps=steps,
        clamped=clamped,
        start_alpha=start,
        err_rate=err_rate,
        tail=tail,
    )


def load_state(path: str | Path) -> dict[str, Any]:
    """读历史状态；不存在或损坏都返回 {}（观测层绝不因状态文件崩）。"""
    data = load_json(path, default={})
    return data if isinstance(data, dict) else {}


def save_state(
    path: str | Path,
    result: ACIResult,
    *,
    previous_alpha: float | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """持久化 ACI 状态（原子写，由 core.save_json 保证）。"""
    now = time.time()
    payload: dict[str, Any] = {
        "schema": "helix.metrics.aci/1",
        "alpha": round(result.alpha, 6),
        "target_alpha": result.target,
        "gamma": result.gamma,
        "steps": result.steps,
        "clamped": result.clamped,
        "start_alpha": result.start_alpha,
        "err_rate": None if result.err_rate is None else round(result.err_rate, 6),
        "previous_alpha": None if previous_alpha is None else round(float(previous_alpha), 6),
        "updated_at": now,
        "updated_at_iso": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
        "alpha_tail": result.tail[-10:],
        "method": (
            "全量重放：alpha 从 ALPHA 起，按 ts 升序（同 ts 按 trace_id）逐条更新 "
            "alpha += gamma*(ALPHA - err_t)，gamma=0.005，夹在 [0.001, 0.5]"
        ),
    }
    if extra:
        payload.update(extra)
    save_json(path, payload)
    return payload
