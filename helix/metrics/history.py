"""历史快照与趋势（data/state/dashboard_history.jsonl）。

每次 dash 追加一行快照（demo 落在 data/state/demo/ 下，绝不污染真实历史），
`--trend N` 读最近 N 条，把关键指标的走向用 ↑↓→ 摆出来。

为什么用 append-only JSONL: 与 traces.jsonl 同一套容错哲学（崩溃安全、
坏行跳过、可 tail），不需要任何数据库。
"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any

from helix.core import append_jsonl, iter_jsonl

from .textutil import fmt_value, render_table, trend_arrow

SNAPSHOT_SCHEMA = "helix.metrics.history/1"

# (history key, 展示名, 单位)
TREND_ROWS: tuple[tuple[str, str, str], ...] = (
    ("autonomy_rate", "自主率 ρ", "pct"),
    ("commit_error_rate", "提交错误率", "pct"),
    ("aci_alpha", "ACI alpha", "num"),
    ("invalid_escalation", "无效升级率", "pct"),
    ("cost_mean", "每任务成本", "usd"),
    ("e2e_p50", "e2e p50", "ms"),
    ("e2e_p99", "e2e p99", "ms"),
    ("crr", "CRR", "pct"),
    ("weekly_rho_rep", "周度 ρ_rep", "pct"),
    ("exam", "考卷通过率", "pct"),
)


def _m(snapshot: dict[str, Any], key: str) -> dict[str, Any]:
    metrics = snapshot.get("metrics") or {}
    m = metrics.get(key)
    return m if isinstance(m, dict) else {}


def _value(snapshot: dict[str, Any], key: str) -> float | None:
    v = _m(snapshot, key).get("value")
    return None if v is None else float(v)


def history_record(snapshot: dict[str, Any]) -> dict[str, Any]:
    """从完整快照里抽出趋势需要的扁平记录。"""
    metrics = snapshot.get("metrics") or {}
    lat_stats = (
        (metrics.get("latency") or {}).get("parts", {}).get("stats", {})
        if isinstance(metrics.get("latency"), dict)
        else {}
    )
    e2e = lat_stats.get("e2e") or {}
    cost_parts = (metrics.get("cost_per_task") or {}).get("parts", {})
    values = {
        "autonomy_rate": _value(snapshot, "autonomy_rate"),
        "commit_error_rate": _value(snapshot, "commit_error_rate"),
        "invalid_escalation": _value(snapshot, "invalid_escalation"),
        "crr": _value(snapshot, "crr"),
        "weekly_rho_rep": _value(snapshot, "weekly_rho_rep"),
        "exam": _value(snapshot, "exam"),
        "aci_alpha": (snapshot.get("aci") or {}).get("alpha"),
        "cost_mean": cost_parts.get("mean_usd"),
        "e2e_p50": e2e.get("p50"),
        "e2e_p99": e2e.get("p99"),
    }
    gates = snapshot.get("gates") or {}
    return {
        "schema": SNAPSHOT_SCHEMA,
        "ts": float(snapshot.get("generated_ts") or time.time()),
        "iso": snapshot.get("generated_at", ""),
        "mode": snapshot.get("mode", "unknown"),
        "seed": (snapshot.get("demo") or {}).get("seed"),
        "n_traces": int(snapshot.get("n_traces") or 0),
        "metrics": values,
        "gates": {g: (gates.get(g) or {}).get("conclusion") for g in ("G0", "G1", "G2", "G3")},
    }


def append_history(path: str | Path, record: dict[str, Any]) -> None:
    append_jsonl(path, record)


def load_history(path: str | Path) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        return []
    rows: list[dict[str, Any]] = []
    for obj in iter_jsonl(p):
        if isinstance(obj, dict) and "metrics" in obj:
            rows.append(obj)
    return rows


def _run_label(rec: dict[str, Any]) -> str:
    try:
        label = datetime.fromtimestamp(float(rec.get("ts") or 0)).strftime("%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        label = "?"
    if rec.get("mode") == "demo":
        label += "*"
    return label


def build_trend(records: list[dict[str, Any]], requested: int, path: str | Path) -> dict[str, Any]:
    """最近 N 条快照 -> 趋势数据结构（含展示字符串，JSON 与终端共用）。"""
    requested = max(1, int(requested))
    shown = records[-requested:] if records else []
    runs = [
        {
            "ts": rec.get("ts"),
            "label": _run_label(rec),
            "mode": rec.get("mode"),
            "iso": rec.get("iso"),
            "n_traces": rec.get("n_traces"),
            "g1": (rec.get("gates") or {}).get("G1"),
        }
        for rec in shown
    ]
    rows: list[dict[str, Any]] = []
    for key, label, unit in TREND_ROWS:
        raw: list[float | None] = []
        display: list[str] = []
        prev: float | None = None
        for i, rec in enumerate(shown):
            v = (rec.get("metrics") or {}).get(key)
            v = None if v is None else float(v)
            raw.append(v)
            text = fmt_value(v, unit)
            if i > 0:
                arrow = trend_arrow(v, prev)
                if arrow:
                    text = f"{text} {arrow}"
            display.append(text)
            prev = v if v is not None else prev
        rows.append({"key": key, "label": label, "unit": unit, "values": raw, "display": display})
    note = ""
    if not records:
        note = f"无历史快照：{path}（跑一次 dash 会自动写入；--no-history 会关掉）"
    elif len(records) < requested:
        note = f"历史只有 {len(records)} 次快照（请求最近 {requested} 次）"
    return {
        "path": str(path),
        "requested": requested,
        "available": len(records),
        "runs": runs,
        "rows": rows,
        "note": note,
    }


def render_trend(trend: dict[str, Any]) -> str:
    """趋势表：指标为行、快照为列；每格 = 值 + 相对上一次的箭头。"""
    note = trend.get("note") or ""
    runs = trend.get("runs") or []
    if not runs:
        return "  " + (note or "无历史快照")
    headers = ["指标"] + [str(r["label"]) for r in runs]
    rows = [[r["label"]] + [cell for cell in r["display"]] for r in trend.get("rows") or []]
    table = render_table(headers, rows, ["left"] + ["right"] * len(runs))
    lines = [table]
    lines.append("  图例: ↑ 上升 / ↓ 下降 / → 持平（相对上一次快照）；* = demo 合成数据")
    if note:
        lines.append("  " + note)
    return "\n".join(lines)
