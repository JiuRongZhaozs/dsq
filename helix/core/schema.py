"""数据模型：Task / Side / Trace.

Trace 是整个系统的唯一真源（single source of truth）。所有指标、聚类、
门禁判定都从 traces.jsonl 计算，不允许旁路统计。
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any


def _now() -> float:
    return time.time()


def new_id() -> str:
    return uuid.uuid4().hex[:16]


@dataclass
class Side:
    """一次模型调用（本地或云端）。"""

    model: str = ""
    answer: str = ""
    latency_ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    ok: bool = True
    error: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "Side":
        d = d or {}
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class Task:
    """用户任务（输入）。"""

    text: str = ""
    task_id: str = field(default_factory=new_id)
    session_id: str = "default"
    source: str = "cli"          # cli|android|import|synthetic
    skill: str = ""              # 可空白，由 analyze 推断
    ts: float = field(default_factory=_now)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Task":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in (d or {}).items() if k in known})


@dataclass
class Trace:
    """双跑记录：一次任务在本地与云端的完整对照。

    字段约定（子模块必须遵守）:
      decision ∈ {local_commit, escalate, local_commit_after_retry, skipped}
      cert     : {"schema": bool|None, "assert": bool|None,
                  "consistency": bool|None, "entropy": float|None,
                  "passed": bool, "notes": [...]}
      outcome  : {"accepted": bool|None, "verified_correct": bool|None,
                  "user_feedback": str, "escalation_was_needed": bool|None}
    """

    trace_id: str = field(default_factory=new_id)
    ts: float = field(default_factory=_now)
    task: Task = field(default_factory=Task)
    local: Side = field(default_factory=Side)
    cloud: Side = field(default_factory=Side)
    decision: str = "skipped"
    cert: dict[str, Any] = field(default_factory=dict)
    outcome: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    # -- 便捷访问 ------------------------------------------------------
    @property
    def task_id(self) -> str:
        return self.task.task_id

    @property
    def text(self) -> str:
        return self.task.text

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "ts": self.ts,
            "task": self.task.to_dict(),
            "local": self.local.to_dict(),
            "cloud": self.cloud.to_dict(),
            "decision": self.decision,
            "cert": self.cert,
            "outcome": self.outcome,
            "meta": self.meta,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Trace":
        return cls(
            trace_id=d.get("trace_id") or new_id(),
            ts=d.get("ts") or _now(),
            task=Task.from_dict(d.get("task")),
            local=Side.from_dict(d.get("local")),
            cloud=Side.from_dict(d.get("cloud")),
            decision=d.get("decision", "skipped"),
            cert=d.get("cert") or {},
            outcome=d.get("outcome") or {},
            meta=d.get("meta") or {},
        )

    # -- 派生量 --------------------------------------------------------
    def ev_labels(self) -> tuple[bool | None, bool | None]:
        """返回 (本地正确?, 云端正确?)；未知为 None。

        优先用显式标注 verified_correct，其次用 accepted，最后退化为
        "本地与云端答案一致即视为本地正确"（弱标注，仅用于早期引导）。
        """
        loc = self.outcome.get("local_correct")
        cld = self.outcome.get("cloud_correct")
        if loc is not None or cld is not None:
            return (None if loc is None else bool(loc),
                    None if cld is None else bool(cld))
        if self.decision == "local_commit":
            acc = self.outcome.get("accepted")
            if acc is not None:
                return bool(acc), None
        return None, None
