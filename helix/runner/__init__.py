"""HELIX 双跑管线（L0 观测层）。

对外 API::

    from helix.runner import build_adapters, run_task, run_batch, emit_trace

    local, cloud = build_adapters(mock=True)
    trace = run_task("把这段话总结成一句话：...", local, cloud)
    emit_trace(trace)                     # -> helix/data/logs/traces.jsonl

命令行::

    python3 -m helix.runner ask --text "..." --mock
    python3 -m helix.runner replay --file tasks.jsonl --mock
    python3 -m helix.runner ingest --file traces_import.jsonl
    python3 -m helix.runner demo
"""

from ._version import __version__
from .adapters import (
    Adapter,
    AdapterError,
    CloudOpenAIAdapter,
    LocalHTTPAdapter,
    MockAdapter,
    build_adapters,
    estimate_tokens,
)
from .oracle import (
    KIND_LABELS,
    KINDS,
    answer_matches,
    canonical_answer,
    detect_kind,
    difficulty_of,
    grade_answer,
)
from .pipeline import (
    BatchResult,
    answers_agree,
    call_side,
    cost_for,
    emit_trace,
    ingest_file,
    load_tasks_file,
    run_batch,
    run_task,
    summarize,
    write_run_summary,
)
from .synth import DEMO_COUNT, make_demo_tasks

__all__ = [
    "Adapter",
    "AdapterError",
    "BatchResult",
    "CloudOpenAIAdapter",
    "DEMO_COUNT",
    "KINDS",
    "KIND_LABELS",
    "LocalHTTPAdapter",
    "MockAdapter",
    "__version__",
    "answer_matches",
    "answers_agree",
    "build_adapters",
    "call_side",
    "canonical_answer",
    "cost_for",
    "detect_kind",
    "difficulty_of",
    "emit_trace",
    "estimate_tokens",
    "grade_answer",
    "ingest_file",
    "load_tasks_file",
    "make_demo_tasks",
    "run_batch",
    "run_task",
    "summarize",
    "write_run_summary",
]
