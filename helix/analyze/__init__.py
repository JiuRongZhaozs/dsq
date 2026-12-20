"""helix.analyze —— P0 五数测量与 A/B/C 分档。

对外接口::

    from helix.analyze import analyze_traces, render_markdown, write_reports
    res = analyze_traces(traces, source_path="data/logs/traces.jsonl")
    write_reports(res)                       # -> data/reports/p0.md + p0.json

命令行::

    python3 -m helix.analyze report [--traces PATH] [--out DIR]
    python3 -m helix.analyze demo
"""

from .demo import DEMO_N, DEMO_PATH, generate_demo_traces, write_traces  # noqa: F401
from .inputs import LoadedInput, load_input  # noqa: F401
from .numbers import TAU_GRID, analyze_traces  # noqa: F401
from .report import REPORT_NAME, write_reports, render_markdown  # noqa: F401

__all__ = [
    "analyze_traces",
    "load_input",
    "LoadedInput",
    "render_markdown",
    "write_reports",
    "generate_demo_traces",
    "write_traces",
    "TAU_GRID",
    "DEMO_N",
    "DEMO_PATH",
    "REPORT_NAME",
]
