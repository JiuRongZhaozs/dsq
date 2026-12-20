"""输入加载：HELIX 的两种真源格式 + 自动识别。

格式 1 —— 双跑日志（`helix.runner` 产物，`data/logs/traces.jsonl`）::

    {"trace_id","ts","task":{"text",...},"local":{...},"cloud":{...},
     "decision","cert","outcome","meta"}

格式 2 —— 纯任务清单（如 `data/raw/tasks_real.jsonl`，从 DSH 会话日志抽出的
真实用户任务）::

    {"task_id","ts","session_id","text","source","meta"}

    **没有 model 输出** → 只能算 ρ_rep 与任务侧 H_s_task；p_L / κ / 答案侧
    H_s / 成本比一律 N/A（报告里会写明原因，不伪造数字）。

识别规则逐行判断（允许混合文件）：出现 local/cloud/decision/task 字段 → trace 行；
只有 text（+task_id/session_id/source/meta）→ task 行。坏行跳过并计数。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from helix.core import Side, Task, Trace


@dataclass
class LoadedInput:
    """加载结果：统一成 Trace 列表，再交给 helix.analyze 计算。"""

    kind: str                     # "trace" | "tasks" | "mixed" | "empty"
    traces: list[Trace]
    path: str
    n_lines: int = 0
    n_skipped: int = 0

    @property
    def analysis_kind(self) -> str:
        """给 analyze 的 input_kind：有没有 model 输出决定能不能算后四个数。"""
        if not self.traces:
            return "empty"
        has_output = any((t.local.answer or t.cloud.answer) for t in self.traces)
        return "trace" if has_output else "tasks"

    @property
    def has_model_output(self) -> bool:
        return self.analysis_kind == "trace"

    def summary(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "analysis_kind": self.analysis_kind,
            "n_traces": len(self.traces),
            "n_lines": self.n_lines,
            "n_skipped": self.n_skipped,
            "has_model_output": self.has_model_output,
        }


def _line_kind(d: Any) -> str:
    if not isinstance(d, dict):
        return "bad"
    if ("local" in d) or ("cloud" in d) or ("decision" in d):
        return "trace"
    if isinstance(d.get("task"), dict):
        return "trace"
    if "text" in d:
        return "tasks"
    return "bad"


def _task_line_to_trace(d: dict[str, Any]) -> Trace:
    """任务清单行 → Trace（只有 task，没有 model 输出）。

    用 `meta.not_run=True` 标记"没跑过模型"，避免被当成"本地调用失败"
    而污染 p_L；Side.ok 保持 True 以绕过失败分支。
    """
    task = Task.from_dict(d)          # 只取 text/task_id/session_id/source/skill/ts/meta
    task.text = (d.get("text") or "").strip()
    ts = float(d.get("ts") or task.ts or 0.0)
    meta = dict(d.get("meta") or {})
    meta.update({"pipeline": "helix.analyze.inputs", "not_run": True})
    return Trace(
        trace_id=str(d.get("task_id") or task.task_id),
        ts=ts,
        task=task,
        local=Side(model="", answer="", ok=True, meta={"not_run": True}),
        cloud=Side(model="", answer="", ok=True, meta={"not_run": True}),
        decision="skipped",
        cert={},
        outcome={},
        meta=meta,
    )


def load_input(source: str | Path, input_format: str = "auto") -> LoadedInput:
    """读两种格式，返回统一 Trace 列表。

    input_format: "auto"（默认，逐行识别）| "trace"（强制当双跑日志）|
    "tasks"（强制当任务清单）。
    """
    p = Path(source)
    if input_format not in ("auto", "trace", "tasks"):
        raise ValueError(f"未知 input_format: {input_format!r}")
    loaded = LoadedInput(kind="empty", traces=[], path=str(p))
    if not p.exists():
        return loaded

    kinds: dict[str, int] = {}
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            loaded.n_lines += 1
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                loaded.n_skipped += 1
                continue
            kind = _line_kind(d)
            if kind == "bad":
                loaded.n_skipped += 1
                continue
            if input_format != "auto":
                kind = input_format
            try:
                if kind == "trace":
                    loaded.traces.append(Trace.from_dict(d))
                else:
                    loaded.traces.append(_task_line_to_trace(d))
            except Exception:
                loaded.n_skipped += 1
                continue
            kinds[kind] = kinds.get(kind, 0) + 1

    if not kinds:
        loaded.kind = "empty"
    elif len(kinds) == 1:
        loaded.kind = next(iter(kinds))
    else:
        loaded.kind = "mixed"
    return loaded
