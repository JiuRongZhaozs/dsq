"""八指标计算（唯一真源：traces.jsonl 中的 Trace）。

八个指标:
  1. 自主率 ρ        = local_commit / 已决策
  2. 提交错误率      + ACI 在线风险水位 alpha（见 aci.py）
  3. 无效升级率      = escalate 且 local_correct=True / escalate 且 local_correct 已知
  4. 每任务成本      = 均值 + 总额（USD）
  5. p50/p99 时延    本地 / 云端 / 端到端
  6. CRR             = 跑工件覆盖 / 总覆盖（P2 前只从 cert.notes 取，取不到 N/A）
  7. 考卷通过率 / 回归退化数（P3 前 N/A）
  8. 周度 ρ_rep      按 ISO 周分组，MinHash + LSH + Jaccard 聚类，top-k 簇覆盖占比

铁律（比数字本身更重要）:
  * 拿不到数据一律 `N/A` + 明确原因；**绝不**用 0 或猜测填充。
  * 每个指标都带样本量 n；n 小于该指标的最小样本门槛时状态降为 LOW_N
    并在看板上打印"样本不足，结论不可信"。
  * 任何推导（成本按 COST_TABLE 从 tokens 推、e2e 由本地+云端推）都在
    `parts` 里标注来源计数，报告里能一眼看出哪个数字是原始观测、哪个是推导。
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Sequence

from helix.core import (
    ALPHA,
    COST_TABLE,
    T_LOCAL_MS,
    budget_for,
    DEDUPE_TAU,
    TOP_K_CLUSTERS,
    Trace,
    UnionFind,
    jaccard_est,
    lsh_candidate_pairs,
    minhash_signature,
)

from .aci import ACIResult, Sample, replay

DECIDED = frozenset({"local_commit", "escalate", "local_commit_after_retry"})
COMMITTED = frozenset({"local_commit", "local_commit_after_retry"})

STATUS_OK = "OK"
STATUS_LOW_N = "LOW_N"
STATUS_NA = "NO_DATA"

# 各指标的最小可信样本量（低于此值 -> LOW_N，看板打印"样本不足"）
MIN_N_COMMIT = 30          # 自主率 / 提交错误率 / 无效升级率
MIN_N_PERCENTILE = 20      # p50/p99
MIN_N_COST = 20            # 成本
MIN_N_CRR = 10             # CRR
MIN_N_EXAM = 10            # 考卷
MIN_N_WEEK = 10            # 周度 ρ_rep

METRIC_ORDER: tuple[tuple[str, str], ...] = (
    ("autonomy_rate", "自主率 ρ"),
    ("effective_autonomy", "有效自主率"),
    ("cloud_free_autonomy", "云端无关自主率"),
    ("commit_error_rate", "提交错误率"),
    ("invalid_escalation", "无效升级率"),
    ("cost_per_task", "每任务成本"),
    ("latency", "p50/p99 时延"),
    ("crr", "CRR 工件覆盖"),
    ("exam", "考卷/回归"),
    ("weekly_rho_rep", "周度 ρ_rep"),
)
METRIC_LABELS = dict(METRIC_ORDER)

MIN_N_BY_METRIC: dict[str, int] = {
    "autonomy_rate": MIN_N_COMMIT,
    "effective_autonomy": MIN_N_COMMIT,
    "cloud_free_autonomy": MIN_N_COMMIT,
    "commit_error_rate": MIN_N_COMMIT,
    "invalid_escalation": MIN_N_COMMIT,
    "cost_per_task": MIN_N_COST,
    "latency": MIN_N_PERCENTILE,
    "crr": MIN_N_CRR,
    "exam": MIN_N_EXAM,
    "weekly_rho_rep": MIN_N_WEEK,
}


@dataclass
class Metric:
    key: str
    label: str
    value: float | None
    n: int
    unit: str = "ratio"          # ratio|pct|usd|ms|text
    status: str = STATUS_OK
    detail: str = ""             # 表格里的一行口径说明
    reason: str = ""             # 为什么 N/A（仅 NO_DATA）
    parts: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "value": None if self.value is None else float(self.value),
            "n": int(self.n),
            "unit": self.unit,
            "status": self.status,
            "min_n": MIN_N_BY_METRIC.get(self.key),
            "detail": self.detail,
            "reason": self.reason,
            "parts": self.parts,
        }


@dataclass
class IndicatorBundle:
    metrics: dict[str, Metric]
    aci: ACIResult
    extras: dict[str, Any] = field(default_factory=dict)


def _mk(
    key: str,
    value: float | None,
    n: int,
    *,
    unit: str = "ratio",
    status: str = STATUS_OK,
    detail: str = "",
    reason: str = "",
    parts: dict[str, Any] | None = None,
) -> Metric:
    return Metric(
        key=key,
        label=METRIC_LABELS.get(key, key),
        value=value,
        n=int(n),
        unit=unit,
        status=status,
        detail=detail,
        reason=reason,
        parts=parts or {},
    )


def _low_n_status(n: int, min_n: int) -> str:
    return STATUS_OK if n >= min_n else STATUS_LOW_N


def _as_float(x: Any) -> float | None:
    if isinstance(x, bool) or x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if math.isnan(v) or math.isinf(v):
        return None
    return v


# ---------------------------------------------------------------------------
# 标签抽取
# ---------------------------------------------------------------------------


def commit_error_label(trace: Trace) -> tuple[bool | None, str]:
    """提交样本的真实错误标记。

    标签优先级（刻意保守）:
      1. `outcome.local_correct`（金标签，唯一无争议来源）
      2. 已提交样本上的 `outcome.verified_correct`（对最终提交答案的验真）
    刻意**不用** `accepted` 弱标签：用"被接受"定义"正确"会循环论证，把错误率
    系统性压低。宁可 N/A，不要假数字。
    """
    oc = trace.outcome or {}
    local = oc.get("local_correct")
    if local is not None:
        return (not bool(local)), "local_correct"
    if trace.decision in COMMITTED:
        verified = oc.get("verified_correct")
        if verified is not None:
            return (not bool(verified)), "verified_correct"
    return None, ""


def commit_samples(traces: Sequence[Trace]) -> tuple[list[Sample], int, dict[str, int]]:
    """返回 (已标注提交样本, 无法标注的提交数, 标签来源计数)。"""
    samples: list[Sample] = []
    unknown = 0
    sources: dict[str, int] = defaultdict(int)
    for t in traces:
        if t.decision not in COMMITTED:
            continue
        err, src = commit_error_label(t)
        if err is None:
            unknown += 1
            continue
        samples.append(Sample(ts=float(t.ts), trace_id=t.trace_id, err=1 if err else 0))
        sources[src] += 1
    return samples, unknown, dict(sources)


# ---------------------------------------------------------------------------
# 指标 1 / 2 / 3
# ---------------------------------------------------------------------------


def _metric_autonomy(traces: Sequence[Trace]) -> Metric:
    decided = [t for t in traces if t.decision in DECIDED]
    commits = [t for t in decided if t.decision == "local_commit"]
    retry = [t for t in decided if t.decision == "local_commit_after_retry"]
    n = len(decided)
    if n == 0:
        return _mk(
            "autonomy_rate",
            None,
            0,
            unit="pct",
            status=STATUS_NA,
            reason="无已决策样本（decision 全为 skipped 或 trace 为空），无法计算自主率",
        )
    value = len(commits) / n
    alt = (len(commits) + len(retry)) / n
    return _mk(
        "autonomy_rate",
        value,
        n,
        unit="pct",
        status=_low_n_status(n, MIN_N_COMMIT),
        detail=(
            f"{len(commits)}/{n} 提交；含重试口径 {alt * 100:.1f}%（retry={len(retry)}）"
        ),
        parts={
            "local_commit": len(commits),
            "local_commit_after_retry": len(retry),
            "escalate": sum(1 for t in decided if t.decision == "escalate"),
            "decided": n,
            "alt_with_retry": alt,
            "n_definition": "decision ∈ {local_commit, local_commit_after_retry, escalate}",
        },
    )


def e2e_ms_of(t: Trace) -> float | None:
    """端到端时延（毫秒）。口径与 _metric_latency 完全一致，避免两处漂移。"""
    meta = t.meta or {}
    e = _as_float(meta.get("e2e_ms"))
    if e is None:
        e = _as_float(meta.get("total_latency_ms"))
    if e is not None and e > 0:
        return e
    l = _as_float(t.local.latency_ms) or 0.0
    c = _as_float(t.cloud.latency_ms) or 0.0
    if l > 0 and c > 0:
        return l + c if t.decision == "escalate" else max(l, c)
    return None


def _metric_effective_autonomy(traces: Sequence[Trace],
                               budget_ms: float = T_LOCAL_MS) -> Metric:
    """有效自主率 = (本地提交 且 端到端 ≤ budget_ms) / 已决策。

    为什么需要这个指标：raw 自主率不看延迟。实测 raw 35.5%，但 3.5s 预算内只剩 24.3%
    ——本地慢到用户不会等，那部分"自主"是纸面自主。快但错、对但慢，都不算自主。
    """
    decided = [t for t in traces if t.decision in DECIDED]
    n = len(decided)
    if n == 0:
        return _mk(
            "effective_autonomy", None, 0, unit="pct", status=STATUS_NA,
            reason="无已决策样本，无法计算有效自主率",
        )
    commits = [t for t in decided if t.decision == "local_commit"]
    hit, no_latency = [], 0
    per_skill: dict[str, dict[str, Any]] = {}
    for t in decided:
        skill = (t.task.skill or "unknown").strip().lower()
        b = per_skill.setdefault(skill, {"decided": 0, "commits": 0, "effective": 0,
                                         "budget_ms": budget_for(skill)})
        b["decided"] += 1
        if t.decision != "local_commit":
            continue
        b["commits"] += 1
        e = e2e_ms_of(t)
        if e is None:
            no_latency += 1
            continue
        # 预算按技能取：抽取类任务天然比分类慢，用同一个数没有意义
        if e <= budget_for(skill):
            hit.append(t)
            b["effective"] += 1
    for b in per_skill.values():
        b["raw_autonomy"] = b["commits"] / b["decided"] if b["decided"] else None
        b["effective_autonomy"] = b["effective"] / b["decided"] if b["decided"] else None
    value = len(hit) / n
    detail = (f"{len(hit)}/{n} 提交且在预算内（按技能分层）；"
              f"预算内提交占全部提交 {len(hit)}/{len(commits)}"
              + (f"；{no_latency} 条无时延数据被排除" if no_latency else ""))
    return _mk(
        "effective_autonomy", value, n, unit="pct",
        status=_low_n_status(n, MIN_N_COMMIT), detail=detail,
        parts={
            "effective": len(hit),
            "commits": len(commits),
            "decided": n,
            "budget_ms": budget_ms,
            "budgets_by_skill": {k: v["budget_ms"] for k, v in per_skill.items()},
            "by_skill": per_skill,
            "missing_latency": no_latency,
            "raw_autonomy": len(commits) / n,
            "per_commit_ratio": (len(hit) / len(commits)) if commits else None,
        },
    )


def cert_is_cloud_free(t: Trace) -> bool:
    """证书是否不依赖云端。

    为什么必须有这个概念：双跑一致性证书（runner 的 P0 实现）判定"本地==云端"，
    这本身就要调用云端——它一分钱都省不下，不构成自主。
    只要判定依赖云端，自主率就是纸面的。

    约定：Trace.meta["cert_cloud_free"] 显式为 True 才算；缺失一律按 False
    （保守）。将来的确定性检查器（schema/assert/执行）应设 True。
    """
    return bool((t.meta or {}).get("cert_cloud_free") is True)


def _metric_cloud_free_autonomy(traces: Sequence[Trace],
                                budget_ms: float = T_LOCAL_MS) -> Metric:
    """云端无关自主率 = 本地提交 且 证书不依赖云端 且 预算内 / 已决策。"""
    decided = [t for t in traces if t.decision in DECIDED]
    n = len(decided)
    if n == 0:
        return _mk("cloud_free_autonomy", None, 0, unit="pct", status=STATUS_NA,
                   reason="无已决策样本，无法计算云端无关自主率")
    both = [t for t in decided if t.decision == "local_commit" and cert_is_cloud_free(t)]
    hit = [t for t in both if (e := e2e_ms_of(t)) is not None
           and e <= budget_for((t.task.skill or "").lower())]
    by_skill: dict[str, dict[str, Any]] = {}
    for t in decided:
        sk = (t.task.skill or "unknown").strip().lower()
        b = by_skill.setdefault(sk, {"decided": 0, "cloud_free_commits": 0,
                                     "cloud_free_effective": 0})
        b["decided"] += 1
    for t in both:
        sk = (t.task.skill or "unknown").strip().lower()
        by_skill[sk]["cloud_free_commits"] += 1
    for t in hit:
        sk = (t.task.skill or "unknown").strip().lower()
        by_skill[sk]["cloud_free_effective"] += 1
    for b in by_skill.values():
        b["rate"] = b["cloud_free_effective"] / b["decided"] if b["decided"] else None

    value = len(hit) / n
    if not both:
        reason = ("当前所有证书都依赖云端（双跑一致性）：判定本身requires调用云端，"
                  "因此真实自主为 0。这不是数据缺失，是事实。")
        return _mk("cloud_free_autonomy", 0.0, n, unit="pct",
                   status=_low_n_status(n, MIN_N_COMMIT),
                   detail=f"0/{n}：无任何不依赖云端的证书；{reason}",
                   parts={"decided": n, "cloud_free_commits": 0,
                          "cloud_free_effective": 0, "by_skill": by_skill})
    return _mk(
        "cloud_free_autonomy", value, n, unit="pct",
        status=_low_n_status(n, MIN_N_COMMIT),
        detail=f"{len(hit)}/{n} 本地提交且证书不依赖云端且在预算内"
               f"（云端无关提交共 {len(both)} 条）",
        parts={"decided": n, "cloud_free_commits": len(both),
               "cloud_free_effective": len(hit), "budget_ms": budget_ms,
               "by_skill": by_skill},
    )


def _metric_commit_error(
    traces: Sequence[Trace],
    samples: Sequence[Sample],
    unknown: int,
    sources: dict[str, int],
    aci_alpha: float | None = None,
) -> Metric:
    n = len(samples)
    if n == 0:
        return _mk(
            "commit_error_rate",
            None,
            0,
            unit="pct",
            status=STATUS_NA,
            reason=(
                "没有任何已提交样本带真实标签（outcome.local_correct / verified_correct 全空）；"
                "刻意不使用 accepted 弱标签，避免循环论证"
            ),
            parts={"commit_unknown_labels": unknown, "label_sources": sources},
        )
    errs = sum(s.err for s in samples)
    value = errs / n
    return _mk(
        "commit_error_rate",
        value,
        n,
        unit="pct",
        status=_low_n_status(n, MIN_N_COMMIT),
        detail=(
            f"{errs}/{n} 错误 {'+'.join(sorted(sources))}；ACI {aci_alpha:.4f}"
            if aci_alpha is not None
            else f"{errs}/{n} 错误 {'+'.join(sorted(sources))}"
        ),
        parts={
            "errors": errs,
            "commit_unknown_labels": unknown,
            "label_sources": sources,
        },
    )


def _metric_invalid_escalation(traces: Sequence[Trace]) -> Metric:
    esc = [t for t in traces if t.decision == "escalate"]
    known = [t for t in esc if (t.outcome or {}).get("local_correct") is not None]
    n = len(known)
    if n == 0:
        return _mk(
            "invalid_escalation",
            None,
            0,
            unit="pct",
            status=STATUS_NA,
            reason=(
                f"escalate 样本共 {len(esc)} 条，但无一条带 local_correct 标签，"
                "无法判定'本地其实对'"
            ),
            parts={"escalate_total": len(esc), "escalate_unknown": len(esc)},
        )
    invalid = sum(1 for t in known if bool((t.outcome or {}).get("local_correct")))
    value = invalid / n
    return _mk(
        "invalid_escalation",
        value,
        n,
        unit="pct",
        status=_low_n_status(n, MIN_N_COMMIT),
        detail=f"{invalid}/{n} 本地其实对；escalate {len(esc)} 条（{len(esc) - n} 条未标注已排除）",
        parts={
            "invalid": invalid,
            "unknown": len(esc) - n,
            "escalate_total": len(esc),
            "n_definition": "decision==escalate 且 outcome.local_correct 非空",
        },
    )


# ---------------------------------------------------------------------------
# 指标 4：成本
# ---------------------------------------------------------------------------


def side_cost(side) -> tuple[float, str]:
    """单侧成本 (usd, source)，source ∈ explicit|derived|none。

    显式 cost_usd 优先；缺失但 tokens 与 COST_TABLE 都齐全时按 token 计价推导，
    并在报告里标 derived（不把推导值伪装成账单值）。
    """
    explicit = _as_float(getattr(side, "cost_usd", 0.0)) or 0.0
    if explicit > 0:
        return explicit, "explicit"
    tin = int(getattr(side, "tokens_in", 0) or 0)
    tout = int(getattr(side, "tokens_out", 0) or 0)
    if tin or tout:
        rates = COST_TABLE.get(getattr(side, "model", "") or "")
        if isinstance(rates, dict):
            derived = tin / 1e6 * float(rates.get("in", 0.0)) + tout / 1e6 * float(
                rates.get("out", 0.0)
            )
            if derived > 0:
                return derived, "derived"
            # 成本表明确为 0（例如本地电费忽略）也算有依据的数据
            return 0.0, "table_zero"
    return 0.0, "none"


def _metric_cost(traces: Sequence[Trace]) -> Metric:
    total = 0.0
    known = 0
    unknown = 0
    by_side: dict[str, float] = defaultdict(float)
    sources: dict[str, int] = defaultdict(int)
    for t in traces:
        trace_cost = 0.0
        trace_known = False
        for name, side in (("local", t.local), ("cloud", t.cloud)):
            c, src = side_cost(side)
            sources[src] += 1
            if src != "none":
                trace_known = True
                trace_cost += c
                by_side[name] += c
        if trace_known:
            known += 1
            total += trace_cost
        else:
            unknown += 1
    if known == 0:
        return _mk(
            "cost_per_task",
            None,
            0,
            unit="usd",
            status=STATUS_NA,
            reason=(
                "所有 trace 的 cost_usd 均为 0/空，且 tokens 与 COST_TABLE 无法匹配，"
                "没有任何可计价样本"
            ),
            parts={"traces_total": len(traces), "sources": dict(sources)},
        )
    mean = total / known
    return _mk(
        "cost_per_task",
        mean,
        known,
        unit="usd",
        status=_low_n_status(known, MIN_N_COST),
        detail=f"总额 ${total:.6f}；{known}/{len(traces)} 条可计价（cloud ${by_side.get('cloud', 0.0):.6f}）",
        parts={
            "total_usd": total,
            "mean_usd": mean,
            "n_known": known,
            "n_unknown": unknown,
            "by_side": dict(by_side),
            "sources": dict(sources),
        },
    )


# ---------------------------------------------------------------------------
# 指标 5：时延
# ---------------------------------------------------------------------------


def percentile(values: Sequence[float], p: float) -> float | None:
    """nearest-rank 分位数（无插值）：rank = ceil(p/100 * n)。"""
    vals = sorted(float(v) for v in values if v is not None and float(v) > 0)
    if not vals:
        return None
    n = len(vals)
    rank = max(1, min(n, math.ceil(p / 100.0 * n)))
    return vals[rank - 1]


def _latency_stats(values: Sequence[float]) -> dict[str, Any]:
    return {
        "n": len(values),
        "p50": percentile(values, 50),
        "p99": percentile(values, 99),
    }


def _metric_latency(traces: Sequence[Trace]) -> Metric:
    local: list[float] = []
    cloud: list[float] = []
    e2e: list[float] = []
    e2e_explicit = 0
    e2e_derived = 0
    for t in traces:
        l = _as_float(t.local.latency_ms) or 0.0
        c = _as_float(t.cloud.latency_ms) or 0.0
        if l > 0:
            local.append(l)
        if c > 0:
            cloud.append(c)
        meta = t.meta or {}
        e = _as_float(meta.get("e2e_ms"))
        if e is None:
            e = _as_float(meta.get("total_latency_ms"))
        if e is not None and e > 0:
            e2e.append(e)
            e2e_explicit += 1
        elif l > 0 and c > 0:
            # 推导口径：升级是串行（先本地后云端），双跑测算是并行（取大者）
            if t.decision == "escalate":
                e2e.append(l + c)
            else:
                e2e.append(max(l, c))
            e2e_derived += 1
    stats = {
        "local": _latency_stats(local),
        "cloud": _latency_stats(cloud),
        "e2e": _latency_stats(e2e),
    }
    parts = {
        "stats": stats,
        "e2e_sources": {"explicit": e2e_explicit, "derived": e2e_derived},
        "percentile_method": "nearest-rank",
        "e2e_derivation": (
            "meta.e2e_ms 优先；缺失时 escalate=local+cloud，其余=max(local,cloud)"
        ),
    }
    e2e_p50 = stats["e2e"]["p50"]
    n_e2e = stats["e2e"]["n"]
    if e2e_p50 is None:
        any_data = stats["local"]["n"] or stats["cloud"]["n"]
        if not any_data:
            return _mk(
                "latency",
                None,
                0,
                unit="ms",
                status=STATUS_NA,
                reason="所有 trace 的 local/cloud latency_ms 均为 0，无时延样本",
                parts=parts,
            )
        return _mk(
            "latency",
            None,
            stats["e2e"]["n"],
            unit="ms",
            status=STATUS_NA,
            reason=(
                "只有单侧时延：缺少 meta.e2e_ms 且本地/云端没有同时存在，"
                "无法得到端到端时延（本地/云端明细仍见时延表）"
            ),
            parts=parts,
        )
    def _d(v: float | None) -> str:
        return f"{v:.0f}" if v is not None else "N/A"

    detail = (
        f"e2e p50 {e2e_p50:.0f} / p99 {_d(stats['e2e']['p99'])}ms"
        f"（本地 {_d(stats['local']['p50'])} / 云端 {_d(stats['cloud']['p50'])}）"
    )
    return _mk(
        "latency",
        e2e_p50,
        n_e2e,
        unit="ms",
        status=_low_n_status(n_e2e, MIN_N_PERCENTILE),
        detail=detail,
        parts=parts,
    )


# ---------------------------------------------------------------------------
# 指标 6：CRR（只读 cert.notes，取不到就 N/A）
# ---------------------------------------------------------------------------

_RUN_KEYS = (
    "artifact_coverage",
    "run_artifact_coverage",
    "run_coverage",
    "artifact_cov",
    "run_cov",
    "artifacts_covered",
    "covered",
)
_TOTAL_KEYS = ("total_coverage", "total_cov", "coverage_total", "total")
_CRR_STRING_RE = re.compile(r"crr\s*[=:：]\s*([0-9]*\.?[0-9]+)\s*(%?)", re.IGNORECASE)
_PAIR_STRING_RE = re.compile(
    r"(?:artifact[_ ]?coverage|run[_ ]?artifact[_ ]?cov(?:erage)?|工件覆盖|run[_ ]?coverage|coverage)"
    r"\s*[=:：]\s*([0-9]*\.?[0-9]+)\s*(?:/|of|÷)\s*([0-9]*\.?[0-9]+)",
    re.IGNORECASE,
)


def _ratio_from_pair(covered: float, total: float) -> float | None:
    if total <= 0 or covered < 0 or covered > total + 1e-9:
        return None
    r = covered / total
    return r if 0.0 <= r <= 1.0 else None


def _parse_crr_obj(obj: Any) -> tuple[float, float] | None:
    """从 dict 类对象里取 (covered, total)。"""
    if not isinstance(obj, dict):
        return None
    low = {str(k).lower(): v for k, v in obj.items()}
    for rk in _RUN_KEYS:
        if rk in low:
            for tk in _TOTAL_KEYS:
                if tk in low and tk != rk:
                    a, b = _as_float(low[rk]), _as_float(low[tk])
                    if a is not None and b is not None:
                        r = _ratio_from_pair(a, b)
                        if r is not None:
                            return a, b
    crr = _as_float(low.get("crr"))
    if crr is not None and 0.0 <= crr <= 1.0:
        return crr, 1.0
    return None


def parse_crr(trace: Trace) -> tuple[float, float] | None:
    """从 cert.notes / cert 里解析一条 CRR 记录 (covered, total)。

    支持:
      * notes 里的 dict: {"artifact_coverage": 12, "total_coverage": 20}
      * notes 里的字符串: "crr=0.62" / "artifact_coverage=12/20" / "工件覆盖=12/20"
    取不到返回 None —— 不猜、不补。
    """
    cert = trace.cert or {}
    for container in (cert, *(cert.get("notes") or [])):
        if isinstance(container, dict):
            got = _parse_crr_obj(container)
            if got:
                return got
        elif isinstance(container, str):
            m = _PAIR_STRING_RE.search(container)
            if m:
                a, b = _as_float(m.group(1)), _as_float(m.group(2))
                if a is not None and b is not None and _ratio_from_pair(a, b) is not None:
                    return a, b
                continue
            m = _CRR_STRING_RE.search(container)
            if m:
                v = _as_float(m.group(1))
                if v is None:
                    continue
                if m.group(2) == "%":
                    v /= 100.0
                if 0.0 <= v <= 1.0:
                    return v, 1.0
    return None


def _metric_crr(traces: Sequence[Trace]) -> Metric:
    covered_sum = 0.0
    total_sum = 0.0
    ratios: list[float] = []
    for t in traces:
        got = parse_crr(t)
        if got is None:
            continue
        covered, total = got
        covered_sum += covered
        total_sum += total
        ratios.append(covered / total)
    n = len(ratios)
    if n == 0 or total_sum <= 0:
        return _mk(
            "crr",
            None,
            0,
            unit="pct",
            status=STATUS_NA,
            reason=(
                "P2 前无工件数据：cert.notes / cert 中没有任何 artifact coverage 或 crr 记录"
                "（不伪造覆盖数字）"
            ),
            parts={"n_traces": len(traces), "n_with_crr": 0},
        )
    value = covered_sum / total_sum
    return _mk(
        "crr",
        value,
        n,
        unit="pct",
        status=_low_n_status(n, MIN_N_CRR),
        detail=(
            f"pooled {covered_sum:.0f}/{total_sum:.0f}；"
            f"{n} 条 cert.notes 记录，单条范围 {min(ratios) * 100:.1f}–{max(ratios) * 100:.1f}%"
        ),
        parts={
            "covered": covered_sum,
            "total": total_sum,
            "n_records": n,
            "min": min(ratios),
            "max": max(ratios),
            "method": "sum(covered)/sum(total)，来源仅 cert.notes",
        },
    )


# ---------------------------------------------------------------------------
# 指标 7：考卷通过率 / 回归退化数（P3 前 N/A）
# ---------------------------------------------------------------------------


def _metric_exam(traces: Sequence[Trace]) -> Metric:
    rates: list[float] = []
    breaks = 0
    breaks_seen = 0
    for t in traces:
        meta = t.meta or {}
        r = _as_float(meta.get("exam_pass_rate"))
        if r is not None:
            if 0.0 <= r <= 1.0 + 1e-9:
                rates.append(min(1.0, max(0.0, r)))
            else:
                rates.append(min(1.0, max(0.0, r / 100.0)))
        b = _as_float(meta.get("regression_breaks"))
        if b is not None:
            breaks += int(b)
            breaks_seen += 1
    if not rates:
        why = "P3 前无考卷数据：traces.meta 中没有 exam_pass_rate / regression_breaks"
        if breaks_seen:
            why = (
                f"只有回归退化数（{breaks} 次，{breaks_seen} 条 trace），"
                "没有考卷通过率（exam_pass_rate），无法给出通过率"
            )
        return _mk(
            "exam",
            None,
            0,
            unit="pct",
            status=STATUS_NA,
            reason=why,
            parts={"pass_rate_n": 0, "regression_breaks": breaks},
        )
    value = sum(rates) / len(rates)
    n = len(rates)
    return _mk(
        "exam",
        value,
        n,
        unit="pct",
        status=_low_n_status(n, MIN_N_EXAM),
        detail=f"考卷通过率均值；回归退化数 {breaks}（{breaks_seen} 条 trace 报告）",
        parts={
            "pass_rate_mean": value,
            "pass_rate_n": n,
            "regression_breaks": breaks,
            "regression_break_traces": breaks_seen,
        },
    )


# ---------------------------------------------------------------------------
# 指标 8：周度 ρ_rep（MinHash / LSH / UnionFind 全部复用 helix.core）
# ---------------------------------------------------------------------------


def _iso_week(ts: float) -> str:
    dt = datetime.fromtimestamp(float(ts))
    iso = dt.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def cluster_coverage(
    signatures: Sequence[Sequence[int]],
    *,
    tau: float = DEDUPE_TAU,
    top_k: int = TOP_K_CLUSTERS,
) -> dict[str, Any]:
    """MinHash 签名 -> LSH 候选对 -> Jaccard 复核 -> 并查集聚类 -> top-k 覆盖。"""
    n = len(signatures)
    if n == 0:
        return {"n": 0, "clusters": 0, "rho_rep": None, "top_sizes": [], "tau": tau, "top_k": top_k}
    uf = UnionFind(n)
    pairs = lsh_candidate_pairs(signatures)
    for i, j in sorted(pairs):
        if jaccard_est(signatures[i], signatures[j]) >= tau:
            uf.union(i, j)
    groups = uf.groups()
    sizes = sorted((len(v) for v in groups.values()), reverse=True)
    covered = sum(sizes[:top_k])
    return {
        "n": n,
        "clusters": len(groups),
        "rho_rep": covered / n,
        "top_sizes": sizes[:top_k],
        "tau": tau,
        "top_k": top_k,
    }


def _metric_rho_rep(traces: Sequence[Trace]) -> Metric:
    items: list[tuple[Trace, str]] = [
        (t, (t.task.text or "").strip()) for t in traces
    ]
    used = [(t, txt) for t, txt in items if txt]
    empty = len(items) - len(used)
    if not used:
        return _mk(
            "weekly_rho_rep",
            None,
            0,
            unit="pct",
            status=STATUS_NA,
            reason="所有 trace 的 task.text 为空，无法做 MinHash 去重聚类",
            parts={"empty_text": empty},
        )
    sigs = [minhash_signature(txt) for _, txt in used]
    overall = cluster_coverage(sigs)

    week_idx: dict[str, list[int]] = defaultdict(list)
    for i, (t, _txt) in enumerate(used):
        week_idx[_iso_week(t.ts)].append(i)

    weeks: list[dict[str, Any]] = []
    for wk in sorted(week_idx):
        idxs = week_idx[wk]
        res = cluster_coverage([sigs[i] for i in idxs])
        weeks.append(
            {
                "week": wk,
                "n": res["n"],
                "clusters": res["clusters"],
                "rho_rep": res["rho_rep"],
                "top_sizes": res["top_sizes"],
                "low_n": res["n"] < MIN_N_WEEK,
            }
        )
    latest = weeks[-1]
    if latest["rho_rep"] is None:
        return _mk(
            "weekly_rho_rep",
            None,
            latest["n"],
            unit="pct",
            status=STATUS_NA,
            reason=f"最近 ISO 周 {latest['week']} 无有效任务文本",
            parts={"weeks": weeks, "overall": overall, "empty_text": empty},
        )
    detail = (
        f"{latest['week']}：{latest['n']} 条 / {latest['clusters']} 簇；"
        f"全期 {overall['rho_rep'] * 100:.1f}%（n={overall['n']}）"
    )
    return _mk(
        "weekly_rho_rep",
        latest["rho_rep"],
        latest["n"],
        unit="pct",
        status=_low_n_status(latest["n"], MIN_N_WEEK),
        detail=detail,
        parts={
            "weeks": weeks,
            "overall": overall,
            "empty_text": empty,
            "tau": DEDUPE_TAU,
            "top_k": TOP_K_CLUSTERS,
            "method": "MinHash(64)+LSH(16x4)+Jaccard>=tau 并查集，top-k 簇覆盖占比",
        },
    )


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------


def compute_all(traces: Sequence[Trace]) -> IndicatorBundle:
    """一次算完八个指标 + ACI 状态。"""
    samples, unknown, sources = commit_samples(traces)
    aci = replay(samples)
    metrics: dict[str, Metric] = {
        "autonomy_rate": _metric_autonomy(traces),
        "effective_autonomy": _metric_effective_autonomy(traces),
        "cloud_free_autonomy": _metric_cloud_free_autonomy(traces),
        "commit_error_rate": _metric_commit_error(traces, samples, unknown, sources, aci.alpha),
        "invalid_escalation": _metric_invalid_escalation(traces),
        "cost_per_task": _metric_cost(traces),
        "latency": _metric_latency(traces),
        "crr": _metric_crr(traces),
        "exam": _metric_exam(traces),
        "weekly_rho_rep": _metric_rho_rep(traces),
    }
    extras = {
        "n_traces": len(traces),
        "decision_counts": _decision_counts(traces),
        "commit_samples": len(samples),
        "commit_unknown_labels": unknown,
        "label_sources": sources,
        "alpha": aci.alpha,
        "target_alpha": ALPHA,
    }
    return IndicatorBundle(metrics=metrics, aci=aci, extras=extras)


def _decision_counts(traces: Sequence[Trace]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for t in traces:
        counts[t.decision or "unknown"] += 1
    return dict(counts)


def collect_warnings(metrics: dict[str, Metric]) -> list[str]:
    """低样本 / 数据缺失告警（看板最重要的诚实性输出）。"""
    out: list[str] = []
    for key, label in METRIC_ORDER:
        m = metrics.get(key)
        if m is None:
            continue
        if m.status == STATUS_LOW_N:
            out.append(
                f"[{label}] 样本不足：n={m.n}，结论不可信（该指标最小样本门槛见口径说明）"
            )
        elif m.status == STATUS_NA and m.reason:
            out.append(f"[{label}] N/A：{m.reason}")
    return out
