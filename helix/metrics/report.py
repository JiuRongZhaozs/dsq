"""看板装配与终端渲染（纯 stdlib，无 tabulate / 无颜色转义）。

输出顺序刻意如此:
  1. 结论速览 —— 先给领导能一眼看懂的结论
  2. 八指标总表 —— 每个指标都带 n 和口径
  3. 时延 / 周度 ρ_rep 明细
  4. G1 逐条判据 + ACI alpha + 其他门禁
  5. 告警与 N/A 原因
  6. 口径与方法（把假设钉在报告里，而不是留在脑子里）
  7. 趋势（--trend）
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from helix.core import ALPHA

from . import history
from .gates import (
    STATUS_FAIL,
    STATUS_NA,
    STATUS_PASS,
    describe_failure,
    g1_conclusion_text,
)
from .indicators import (
    METRIC_ORDER,
    MIN_N_BY_METRIC,
    STATUS_LOW_N,
    STATUS_NA as M_STATUS_NA,
    STATUS_OK,
    IndicatorBundle,
)
from .textutil import fmt_value, render_table, wrap_display

PROSE_WIDTH = 86

SNAPSHOT_SCHEMA = "helix.metrics.dashboard/1"

STATUS_CN = {
    STATUS_OK: "OK",
    STATUS_LOW_N: "低样本",
    M_STATUS_NA: "N/A",
}

METHOD_NOTES: tuple[str, ...] = (
    "ρ = local_commit / decision∈{local_commit, local_commit_after_retry, escalate}；skipped 不进分母。"
    "另给出'含重试提交'口径作敏感性参考。",
    "提交错误率：标签优先级 outcome.local_correct > 已提交样本的 outcome.verified_correct；"
    "刻意不用 accepted 弱标签（用'被接受'定义'正确'会循环论证、系统性压低错误率）。",
    "无效升级率：decision==escalate 且 local_correct 已知的样本中，local_correct=True 的占比；"
    "local_correct 未知的升级样本被排除而不是当 0。",
    "成本：显式 cost_usd 优先；缺失时按 helix.core.COST_TABLE 从 tokens 推导并在 parts.sources 标记 derived；"
    "无法计价的任务不计入均值分母。",
    "时延：p50/p99 用 nearest-rank（无插值）；e2e 优先 meta.e2e_ms，缺失时 escalate=local+cloud、"
    "其余=max(local,cloud)，推导条数在 parts.e2e_sources 里计数。",
    "CRR：只读 cert / cert.notes 里的 artifact coverage 或 crr 记录，pooled = sum(covered)/sum(total)；"
    "取不到就 N/A，不伪造覆盖数字。",
    "考卷/回归：只读 traces.meta.exam_pass_rate / regression_breaks；P3 前无数据源即 N/A。",
    "ρ_rep：helix.core 的 MinHash(64) + LSH(16x4) + Jaccard≥0.80 并查集聚类，取覆盖最大的 5 簇 / 当周任务数，"
    "按 ISO 周（本机时区）分组。",
    f"样本门槛：自主率/错误率/升级率 ≥{MIN_N_BY_METRIC['autonomy_rate']}，时延 ≥{MIN_N_BY_METRIC['latency']}，"
    f"成本 ≥{MIN_N_BY_METRIC['cost_per_task']}，CRR ≥{MIN_N_BY_METRIC['crr']}，"
    f"周度 ρ_rep ≥{MIN_N_BY_METRIC['weekly_rho_rep']}；低于门槛标'低样本'并警告结论不可信。",
    f"ACI：alpha_(t+1) = alpha_t + 0.005×(ALPHA−err_t)，ALPHA={ALPHA}；按 ts 升序全量重放（同 ts 按 trace_id），"
    "结果持久化到 <state_dir>/aci.json。",
)


# ---------------------------------------------------------------------------
# 快照装配
# ---------------------------------------------------------------------------


def _now_iso(ts: float | None = None) -> str:
    ts = time.time() if ts is None else ts
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def build_snapshot(
    *,
    mode: str,
    traces: list[Any],
    bundle: IndicatorBundle,
    gates: dict[str, Any],
    source: dict[str, Any],
    load_note: str,
    warnings: list[str],
    demo_info: dict[str, Any] | None = None,
    aci_payload: dict[str, Any] | None = None,
    show_gate_details: bool = True,
    trend: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = time.time()
    return {
        "schema": SNAPSHOT_SCHEMA,
        "generated_ts": now,
        "generated_at": _now_iso(now),
        "mode": mode,
        "demo": demo_info,
        "source": source,
        "load_note": load_note,
        "n_traces": len(traces),
        "decision_counts": bundle.extras.get("decision_counts", {}),
        "metrics": {key: bundle.metrics[key].to_dict() for key, _ in METRIC_ORDER},
        "aci": aci_payload or bundle.aci.to_dict(),
        "gates": gates,
        "warnings": list(warnings),
        "notes": list(METHOD_NOTES),
        "show_gate_details": bool(show_gate_details),
        "trend": trend,
    }


# ---------------------------------------------------------------------------
# 各分节渲染
# ---------------------------------------------------------------------------


def _header(snapshot: dict[str, Any]) -> list[str]:
    mode = snapshot.get("mode", "?")
    if mode == "demo":
        mode_text = "demo / 合成数据（不可作为上线依据）"
    else:
        mode_text = f"真实日志（{snapshot.get('load_note', '')}）"
    counts = snapshot.get("decision_counts") or {}
    decided = sum(counts.get(k, 0) for k in ("local_commit", "local_commit_after_retry", "escalate"))
    lines = [
        "",
        "HELIX 八指标看板 · P1 观测层",
        f"  模式  : {mode_text}",
        f"  轨迹  : {snapshot.get('n_traces', 0)} 条（已决策 {decided} 条）",
        f"  生成  : {snapshot.get('generated_at', '')}",
        f"  来源  : {_source_text(snapshot.get('source') or {})}",
    ]
    demo = snapshot.get("demo") or {}
    if mode == "demo" and demo:
        decisions = demo.get("decisions") or {}
        brief = " ".join(f"{k}={v}" for k, v in sorted(decisions.items()))
        lines.append(
            f"  demo  : n={demo.get('n', '?')} seed={demo.get('seed', '?')} {brief}"
        )
    return lines


def _source_text(source: dict[str, Any]) -> str:
    if source.get("mode") == "demo":
        return f"demo(seed={source.get('seed')})"
    path = source.get("traces_path") or "?"
    state = source.get("state_dir")
    return f"{path} ｜ 状态目录 {state}" if state else str(path)


def _summary(snapshot: dict[str, Any]) -> list[str]:
    metrics = snapshot.get("metrics") or {}
    na = [m["label"] for m in metrics.values() if m["status"] == M_STATUS_NA]
    low = [m["label"] for m in metrics.values() if m["status"] == STATUS_LOW_N]
    g1 = (snapshot.get("gates") or {}).get("G1") or {}
    g1_text = g1_conclusion_text(g1) if g1 else "G1 无法判定（无门禁结果）"
    lines = ["", "-- 结论速览 --"]
    lines.append(f"  {g1_text}")
    ok_n = len(metrics) - len(na)
    lines.append(f"  可算指标: {ok_n}/{len(metrics)}" + (f"；N/A: {'、'.join(na)}" if na else ""))
    if low:
        lines.append(f"  ⚠ 低样本指标: {'、'.join(low)} —— 样本不足，结论不可信")
    warn = snapshot.get("warnings") or []
    lines.append(f"  告警: {len(warn)} 条（见'告警与数据缺失'）")
    if snapshot.get("mode") == "demo":
        lines.append("  ⚠ 本快照来自 --demo 合成轨迹，只验证看板管线，不是真实表现")
    return lines


def _metrics_section(snapshot: dict[str, Any]) -> list[str]:
    rows = []
    for key, label in METRIC_ORDER:
        m = (snapshot.get("metrics") or {}).get(key) or {}
        status = m.get("status", M_STATUS_NA)
        detail = m.get("reason") if status == M_STATUS_NA else m.get("detail", "")
        rows.append(
            [
                label,
                fmt_value(m.get("value"), m.get("unit", "ratio")),
                str(m.get("n", 0)),
                STATUS_CN.get(status, status),
                detail or "",
            ]
        )
    table = render_table(
        ["指标", "值", "n", "状态", "口径 / 说明"],
        rows,
        ["left", "right", "right", "left", "left"],
        max_col_widths=[14, 10, 5, 6, 44],
    )
    return ["", "-- 八指标总表（n 为每个指标自己的有效样本量） --", table]


def _latency_section(snapshot: dict[str, Any]) -> list[str]:
    m = (snapshot.get("metrics") or {}).get("latency") or {}
    parts = m.get("parts") or {}
    stats = parts.get("stats") or {}
    if not stats:
        return []
    rows = []
    src = parts.get("e2e_sources") or {}
    for name, key in (("本地", "local"), ("云端", "cloud"), ("端到端", "e2e")):
        st = stats.get(key) or {}
        source_text = (
            f"显式 {src.get('explicit', 0)} / 推导 {src.get('derived', 0)}"
            if key == "e2e"
            else "观测 latency_ms"
        )
        rows.append(
            [
                name,
                fmt_value(st.get("p50"), "ms"),
                fmt_value(st.get("p99"), "ms"),
                str(st.get("n", 0)),
                source_text,
            ]
        )
    table = render_table(
        ["类别", "p50", "p99", "n", "来源"],
        rows,
        ["left", "right", "right", "right", "left"],
        max_col_widths=[8, 12, 12, 8, 24],
    )
    lines = ["", "-- 时延明细（nearest-rank 分位数，无插值） --", table]
    e2e_note = (
        f"e2e 口径: 显式 {src.get('explicit', 0)} 条 / 推导 {src.get('derived', 0)} 条"
        f"（{parts.get('e2e_derivation', '')}）"
    )
    for chunk in wrap_display(e2e_note, PROSE_WIDTH - 2):
        lines.append("  " + chunk)
    return lines


def _weekly_section(snapshot: dict[str, Any]) -> list[str]:
    m = (snapshot.get("metrics") or {}).get("weekly_rho_rep") or {}
    parts = m.get("parts") or {}
    weeks = parts.get("weeks") or []
    if not weeks:
        return []
    rows = []
    for w in weeks:
        rows.append(
            [
                w.get("week", "?"),
                str(w.get("n", 0)),
                str(w.get("clusters", 0)),
                fmt_value(w.get("rho_rep"), "pct"),
                "低样本" if w.get("low_n") else "OK",
            ]
        )
    overall = parts.get("overall") or {}
    rows.append(
        [
            "全期",
            str(overall.get("n", 0)),
            str(overall.get("clusters", 0)),
            fmt_value(overall.get("rho_rep"), "pct"),
            "—",
        ]
    )
    table = render_table(
        ["ISO 周", "n", "簇数", "ρ_rep", "状态"],
        rows,
        ["left", "right", "right", "right", "left"],
        max_col_widths=[12, 8, 8, 10, 8],
    )
    empty = parts.get("empty_text") or 0
    lines = [
        "",
        "-- 周度 ρ_rep（MinHash+LSH+Jaccard≥%.2f 聚类，top-%s 簇覆盖占比） --"
        % (parts.get("tau", 0.8), parts.get("top_k", "?")),
        table,
    ]
    if empty:
        lines.append(f"  空文本任务 {empty} 条已排除")
    return lines


def _fmt_gate_value(item: dict[str, Any]) -> str:
    value = item.get("value")
    if value is None:
        return "N/A"
    if item.get("unit") == "pct":
        return f"{value * 100:.1f}%"
    if item.get("unit") == "count":
        return f"{value:.0f}"
    return fmt_value(value, "ratio")


def _fmt_gate_threshold(item: dict[str, Any]) -> str:
    op = item.get("op", ">=")
    threshold = item.get("threshold", 0.0)
    if item.get("unit") == "pct":
        return f"{op} {threshold * 100:.0f}%"
    if item.get("unit") == "count":
        return f"{op} {threshold:.0f}"
    return f"{op} {threshold}"


def _fmt_gate_gap(item: dict[str, Any]) -> str:
    if item.get("status") == STATUS_NA:
        return "—"
    gap = item.get("gap")
    if gap is None:
        return "—"
    word = "余量" if item.get("status") == STATUS_PASS else "超出"
    if item.get("unit") == "pct":
        return f"{word} {abs(gap) * 100:.1f}pp"
    return f"{word} {abs(gap):.0f}"


def _gate_section(snapshot: dict[str, Any]) -> list[str]:
    gates = snapshot.get("gates") or {}
    g1 = gates.get("G1") or {}
    if not g1:
        return []
    rows = []
    for it in g1.get("items", []):
        rows.append(
            [
                it.get("label", ""),
                _fmt_gate_threshold(it),
                _fmt_gate_value(it),
                str(it.get("n", 0)),
                it.get("status", "N/A"),
                _fmt_gate_gap(it),
            ]
        )
    table = render_table(
        ["判据", "阈值", "实测", "n", "结论", "缺口"],
        rows,
        ["left", "left", "right", "right", "left", "left"],
        max_col_widths=[18, 10, 10, 6, 6, 12],
    )
    aci = snapshot.get("aci") or {}
    alpha = aci.get("alpha")
    prev = aci.get("previous_alpha")
    lines = ["", "-- G1 门禁（止血层，对照 helix.core.GATES['G1']） --"]
    if snapshot.get("show_gate_details", True):
        lines.append(table)
    lines.append(f"  {g1_conclusion_text(g1)}")
    lines.append("")
    lines.append(
        "  ACI 当前 alpha = %s（目标 %s，gamma=0.005，%s 步，clamp %s 次）"
        % (
            f"{alpha:.4f}" if isinstance(alpha, (int, float)) else "N/A",
            aci.get("target_alpha", ALPHA),
            aci.get("steps", 0),
            aci.get("clamped", 0),
        )
    )
    if isinstance(prev, (int, float)) and isinstance(alpha, (int, float)):
        lines.append(f"  上次持久化 alpha = {prev:.4f} → 本次重放 alpha = {alpha:.4f}")
    for chunk in wrap_display(
        "alpha 是风险水位：错误率高于目标则收紧（alpha 变小），低于目标则放松；"
        "全量重放保证同一份日志得到同一个 alpha。",
        PROSE_WIDTH - 2,
    ):
        lines.append("  " + chunk)
    return lines


def _other_gates_section(snapshot: dict[str, Any]) -> list[str]:
    gates = snapshot.get("gates") or {}
    lines = ["", "-- 其他门禁（P2/P3 前多为 N/A，不当 PASS 用） --"]
    for name in ("G0", "G2", "G3"):
        g = gates.get(name)
        if not g:
            continue
        conclusion = g.get("conclusion")
        if conclusion == STATUS_PASS:
            text = f"{name} PASS"
        elif conclusion == STATUS_FAIL:
            failed = [it for it in g.get("items", []) if it.get("status") == STATUS_FAIL]
            detail = "；".join(describe_failure(it) for it in failed)
            text = f"{name} FAIL —— {detail}"
        else:
            reasons = [it.get("note") or "" for it in g.get("items", []) if it.get("status") == STATUS_NA]
            first = next((r for r in reasons if r), "无数据源")
            text = f"{name} N/A —— {first}"
        chunks = wrap_display(text, PROSE_WIDTH - 4)
        lines.append("  " + chunks[0])
        lines.extend("    " + chunk for chunk in chunks[1:])
    return lines


def _warnings_section(snapshot: dict[str, Any]) -> list[str]:
    warnings = snapshot.get("warnings") or []
    lines = ["", "-- 告警与数据缺失（N/A 一律说明原因，不编数字） --"]
    if not warnings:
        lines.append("  (无)")
    else:
        for w in warnings:
            chunks = wrap_display(w, PROSE_WIDTH - 4)
            lines.append("  - " + chunks[0])
            lines.extend("    " + c for c in chunks[1:])
    return lines


def _notes_section(snapshot: dict[str, Any]) -> list[str]:
    lines = ["", "-- 口径与关键假设 --"]
    for i, note in enumerate(snapshot.get("notes") or [], 1):
        prefix = f"  {i}. "
        chunks = wrap_display(note, PROSE_WIDTH - len(prefix))
        lines.append(f"  {i}. {chunks[0]}")
        lines.extend(" " * len(prefix) + c for c in chunks[1:])
    return lines


def _trend_section(snapshot: dict[str, Any]) -> list[str]:
    trend = snapshot.get("trend")
    if not trend:
        return []
    lines = ["", "-- 趋势（最近快照，↑↓→ 相对上一次） --", history.render_trend(trend)]
    return lines


def render_dashboard(snapshot: dict[str, Any]) -> str:
    lines: list[str] = []
    lines += _header(snapshot)
    lines += _summary(snapshot)
    lines += _metrics_section(snapshot)
    lines += _latency_section(snapshot)
    lines += _weekly_section(snapshot)
    lines += _gate_section(snapshot)
    lines += _other_gates_section(snapshot)
    lines += _warnings_section(snapshot)
    lines += _trend_section(snapshot)
    lines += _notes_section(snapshot)
    lines.append("")
    return "\n".join(lines)


def render_json(snapshot: dict[str, Any]) -> str:
    import json

    return json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=False)
