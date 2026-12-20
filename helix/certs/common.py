"""检查器的统一返回结构。

设计原则（整个证书引擎的脊梁）：
  * 每个检查器只回答三个值 —— 通过(True) / 不通过(False) / 不适用(None)；
  * 不适用不等于通过：没有证据就不发证（由聚合器体现）；
  * 检查器永不抛异常给上层，畸形输入一律降级为 ok=False/None + notes。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class CheckerResult:
    """一个检查器的结论。

    ok     : True=通过, False=不通过, None=不适用（未提供该检查器/输入不足）
    score  : [0,1] 子分数；None 表示不适用。一致性/信息熵是连续分，schema/assert 是 1/0。
    notes  : 人可读说明（进入 Trace.cert["notes"]，必须能解释"为什么不发证"）
    detail : 结构化细节，只进 CLI --verbose / 调试，不进 cert 字典
    """

    name: str
    ok: bool | None = None
    score: float | None = None
    notes: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def applicable(self) -> bool:
        return self.ok is not None

    def add(self, note: str) -> "CheckerResult":
        if note:
            self.notes.append(str(note))
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "score": self.score,
            "notes": list(self.notes),
            "detail": dict(self.detail),
        }


def nota(name: str, note: str, **detail: Any) -> CheckerResult:
    """构造"不适用"的检查器结果（未提供该检查器，或输入不足以判定）。"""
    return CheckerResult(name=name, ok=None, score=None, notes=[f"{name}: {note}"], detail=detail)


def fail(name: str, note: str, **detail: Any) -> CheckerResult:
    """构造"明确不通过"的检查器结果。"""
    return CheckerResult(name=name, ok=False, score=0.0, notes=[f"{name}: {note}"], detail=detail)


def clamp01(x: float) -> float:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return 0.0
    if x != x:  # NaN
        return 0.0
    return 0.0 if x < 0.0 else (1.0 if x > 1.0 else x)
