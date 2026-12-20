"""helix.metrics —— 八指标看板 + ACI 在线风险水位（P1 观测层）。

只用标准库。所有数字来自 `data/logs/traces.jsonl`（唯一真源），
拿不到就输出 N/A 并说明原因，绝不编造。

公开 API::

    from helix.metrics import compute_all, load_traces_file, make_demo_traces
    bundle = compute_all(traces)            # 八指标 + ACIResult
    bundle.metrics["autonomy_rate"].value

命令行::

    python3 -m helix.metrics dash --gate --demo
"""

from __future__ import annotations

from .aci import ACIResult, Sample, replay
from .dataset import load_traces_file, make_demo_traces
from .gates import evaluate_gates, g1_conclusion_text
from .indicators import (
    METRIC_ORDER,
    IndicatorBundle,
    Metric,
    cluster_coverage,
    collect_warnings,
    commit_samples,
    compute_all,
    parse_crr,
    percentile,
)
from .report import build_snapshot, render_dashboard, render_json

__version__ = "0.1.0"

__all__ = [
    "ACIResult",
    "Sample",
    "replay",
    "load_traces_file",
    "make_demo_traces",
    "evaluate_gates",
    "g1_conclusion_text",
    "METRIC_ORDER",
    "IndicatorBundle",
    "Metric",
    "cluster_coverage",
    "collect_warnings",
    "commit_samples",
    "compute_all",
    "parse_crr",
    "percentile",
    "build_snapshot",
    "render_dashboard",
    "render_json",
]
