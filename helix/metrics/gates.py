"""门禁判定：把指标对到 helix.core.GATES 的阈值上。

门禁状态只有三种:
  PASS       有数据、样本够、达阈值
  FAIL       有数据、样本够、不达阈值
  N/A        没数据或样本不足 —— **绝不把 N/A 当 PASS**，也不当 FAIL 去骂人

G1（止血层）是 P1 的验收门禁，必须逐条给出判据、阈值、实测、n、缺口；
G0 只看日志量，G2/G3 在 P2/P3 前天然无数据源（N/A 并说明）。
"""

from __future__ import annotations

from typing import Any, Sequence

from helix.core import GATES, Trace

STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"
STATUS_NA = "N/A"

OP_TEXT = {">=": ">=", "<=": "<=", "==": "=="}


def _cmp(value: float, op: str, threshold: float) -> bool:
    if op == ">=":
        return value >= threshold
    if op == "<=":
        return value <= threshold
    if op == "==":
        return abs(value - threshold) < 1e-12
    raise ValueError(f"unsupported op: {op}")


def _item(
    gate: str,
    key: str,
    label: str,
    *,
    op: str,
    threshold: float,
    value: float | None,
    n: int,
    min_n: int = 0,
    unit: str = "pct",
    why: str = "",
    context: str = "",
) -> dict[str, Any]:
    if value is None:
        status = STATUS_NA
        note = why or "无数据"
        gap = None
    elif n < min_n:
        status = STATUS_NA
        note = f"样本不足：n={n} < {min_n}，不可判定（{why or '需更多样本'}）"
        gap = None
    else:
        passed = _cmp(float(value), op, float(threshold))
        status = STATUS_PASS if passed else STATUS_FAIL
        note = ""
        if unit in ("pct",):
            gap = (value - threshold) if op == ">=" else (value - threshold)
        else:
            gap = value - threshold
    return {
        "gate": gate,
        "key": key,
        "label": label,
        "op": op,
        "threshold": float(threshold),
        "value": None if value is None else float(value),
        "n": int(n),
        "min_n": int(min_n),
        "unit": unit,
        "status": status,
        "note": note,
        "gap": gap,
        "context": context,
    }


def _summarize(gate: str, items: Sequence[dict[str, Any]], note: str) -> dict[str, Any]:
    failed = [it for it in items if it["status"] == STATUS_FAIL]
    missing = [it for it in items if it["status"] == STATUS_NA]
    if failed:
        conclusion = STATUS_FAIL
    elif missing:
        conclusion = STATUS_NA
    else:
        conclusion = STATUS_PASS
    return {
        "gate": gate,
        "note": note,
        "items": list(items),
        "conclusion": conclusion,
        "failed": [it["label"] for it in failed],
        "undetermined": [it["label"] for it in missing],
    }


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def evaluate_gates(
    metrics: dict[str, Any],
    n_traces: int,
    traces: Sequence[Trace] | None = None,
) -> dict[str, Any]:
    """返回 {G0, G1, G2, G3}。metrics 是 key->Metric 的 dict。"""
    traces = list(traces or [])

    def mval(key: str) -> tuple[float | None, int]:
        m = metrics.get(key)
        if m is None or getattr(m, "value", None) is None:
            return None, 0
        return float(m.value), int(m.n)

    # ---------------- G0: 数据量 ----------------
    g0_cfg = GATES.get("G0", {})
    g0 = _summarize(
        "G0",
        [
            _item(
                "G0",
                "min_traces",
                "轨迹条数",
                op=">=",
                threshold=float(g0_cfg.get("min_traces", 200)),
                value=float(n_traces),
                n=int(n_traces),
                unit="count",
                why="没有任何 trace",
            )
        ],
        g0_cfg.get("note", ""),
    )

    # ---------------- G1: 止血层（P1 验收） ----------------
    g1_cfg = GATES.get("G1", {})
    rho, n_rho = mval("autonomy_rate")
    eff, n_eff = mval("effective_autonomy")
    cf, n_cf = mval("cloud_free_autonomy")
    inv, n_inv = mval("invalid_escalation")
    g1 = _summarize(
        "G1",
        [
            _item(
                "G1",
                "autonomy_rate",
                "自主率 ρ",
                op=">=",
                threshold=float(g1_cfg.get("autonomy_rate", 0.45)),
                value=rho,
                n=n_rho,
                min_n=30,
                unit="pct",
                why="无已决策样本",
                context="local_commit / 已决策",
            ),
            _item(
                "G1",
                "effective_autonomy",
                "有效自主率",
                op=">=",
                threshold=float(g1_cfg.get("effective_autonomy", 0.40)),
                value=eff,
                n=n_eff,
                min_n=30,
                unit="pct",
                why="无已决策样本",
                context="本地提交且端到端 ≤ 预算（T_LOCAL_MS）",
            ),
            _item(
                "G1",
                "cloud_free_autonomy",
                "云端无关自主率",
                op=">=",
                threshold=float(g1_cfg.get("cloud_free_autonomy", 0.05)),
                value=cf,
                n=n_cf,
                min_n=30,
                unit="pct",
                why="无已决策样本",
                context="证书完全不依赖云端的本地提交占比（真自主）",
            ),
            _item(
                "G1",
                "invalid_escalation",
                "无效升级率",
                op="<=",
                threshold=float(g1_cfg.get("invalid_escalation", 0.20)),
                value=inv,
                n=n_inv,
                min_n=30,
                unit="pct",
                why="无带 local_correct 标签的 escalate 样本",
                context="升级了但本地其实对",
            ),
        ],
        g1_cfg.get("note", ""),
    )

    # ---------------- G2: 结晶层（P2 前无数据源） ----------------
    g2_cfg = GATES.get("G2", {})
    baseline = [
        float(t.meta["baseline_autonomy_rate"])
        for t in traces
        if isinstance(t.meta, dict) and isinstance(t.meta.get("baseline_autonomy_rate"), (int, float))
    ]
    gain = None if (rho is None or not baseline) else rho - _mean(baseline)  # type: ignore[operator]
    artifact_rates = [
        float(t.meta["artifact_pass_rate"])
        for t in traces
        if isinstance(t.meta, dict) and isinstance(t.meta.get("artifact_pass_rate"), (int, float))
    ]
    artifact_pass = _mean(artifact_rates)
    g2 = _summarize(
        "G2",
        [
            _item(
                "G2",
                "autonomy_gain",
                "自主率增益",
                op=">=",
                threshold=float(g2_cfg.get("autonomy_gain", 0.10)),
                value=gain,
                n=len(baseline),
                min_n=1,
                unit="pct",
                why="P2 前无基线：traces.meta 中没有 baseline_autonomy_rate",
            ),
            _item(
                "G2",
                "artifact_pass_rate",
                "工件通过率",
                op=">=",
                threshold=float(g2_cfg.get("artifact_pass_rate", 0.60)),
                value=artifact_pass,
                n=len(artifact_rates),
                min_n=10,
                unit="pct",
                why="P2 前无工件数据：traces.meta 中没有 artifact_pass_rate",
            ),
        ],
        g2_cfg.get("note", ""),
    )

    # ---------------- G3: 适配层（P3 前无数据源） ----------------
    g3_cfg = GATES.get("G3", {})
    exam_value, exam_n = mval("exam")
    exam_metric = metrics.get("exam")
    breaks = None
    if exam_metric is not None and getattr(exam_metric, "parts", None):
        breaks = exam_metric.parts.get("regression_breaks")
    skills = sorted({(t.task.skill or "").strip() for t in traces if (t.task.skill or "").strip()})
    g3 = _summarize(
        "G3",
        [
            _item(
                "G3",
                "exam_pass",
                "考卷通过率",
                op=">=",
                threshold=float(g3_cfg.get("exam_pass", 1.0)),
                value=exam_value,
                n=exam_n,
                min_n=10,
                unit="pct",
                why="P3 前无考卷数据（traces.meta 无 exam_pass_rate）",
            ),
            _item(
                "G3",
                "regression_break",
                "回归退化数",
                op="<=",
                threshold=float(g3_cfg.get("regression_break", 0)),
                value=None if breaks is None else float(breaks),
                n=exam_n,
                min_n=1,
                unit="count",
                why="P3 前无回归记录（traces.meta 无 regression_breaks）",
            ),
            _item(
                "G3",
                "min_skills",
                "固化技能数",
                op=">=",
                threshold=float(g3_cfg.get("min_skills", 3)),
                value=None,
                n=0,
                min_n=1,
                unit="count",
                why=(
                    "P3 前无固化技能数据（Task.skill 只表示任务分类，不等于已固化技能）"
                ),
                context=(f"观测到 {len(skills)} 个 Task.skill 取值" if skills else "无 task.skill"),
            ),
        ],
        g3_cfg.get("note", ""),
    )

    return {"G0": g0, "G1": g1, "G2": g2, "G3": g3}


def g1_conclusion_text(g1: dict[str, Any]) -> str:
    """G1 一句话结论（供终端/报告复用）。"""
    conclusion = g1["conclusion"]
    if conclusion == STATUS_FAIL:
        parts = []
        for it in g1["items"]:
            if it["status"] == STATUS_FAIL:
                parts.append(describe_failure(it))
        return "G1 总结论: FAIL —— " + "；".join(parts)
    if conclusion == STATUS_PASS:
        return "G1 总结论: PASS —— 两条判据全部达标"
    reasons = []
    for it in g1["items"]:
        if it["status"] == STATUS_NA:
            reasons.append(f"{it['label']}：{it['note'] or '无数据'}")
    return "G1 总结论: 无法判定（N/A）—— " + "；".join(reasons)


def describe_failure(item: dict[str, Any]) -> str:
    """FAIL 判据的人话描述：方向词必须和 op 语义一致（>= 没说清就用"不足"）。"""
    value = item["value"]
    threshold = item["threshold"]
    gap = abs(item.get("gap") or 0.0)
    if item["unit"] == "pct":
        if item["op"] == ">=":
            return (
                f"{item['label']} {value * 100:.1f}% < {threshold * 100:.0f}%"
                f"（差 {gap * 100:.1f} 个百分点）"
            )
        return (
            f"{item['label']} {value * 100:.1f}% > {threshold * 100:.0f}%"
            f"（超出 {gap * 100:.1f} 个百分点）"
        )
    if item["op"] == ">=":
        return f"{item['label']} {value:.0f} < {threshold:.0f}（差 {gap:.0f}）"
    return f"{item['label']} {value:.0f} > {threshold:.0f}（超出 {gap:.0f}）"
