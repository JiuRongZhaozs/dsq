"""P0 五个决定性数字的计算。

口径（与 CONTRACT.md / task-2 对齐）:

1. ρ_rep  —— 前 TOP_K_CLUSTERS 个任务簇覆盖的**调用实例**占比（按簇大小加权），
             必须给 tau 敏感性（0.6/0.7/0.8/0.9）。
2. H_s    —— 按任务簇分组，簇内"答案模板"（helix.core.template_of）的归一化熵。
             H_s < H0 且 n >= N_MIN 的簇才进"值得训练"清单。
3. κ     —— 符号压缩保真度代理：本地答案 vs 云端答案"是否支撑同一决策"
             = 模板相似度 + 关键实体集合 Jaccard，整体报 Cohen κ 与原始一致率。
4. p_L    —— 本地成功率，标注优先级 local_correct > verified_correct >
             accepted（仅 local_commit 决策）> 弱标注（模板一致且实体一致）。
5. 成本比 —— 均摊 c_L : c_A : c_v，并用 a > (c_L+c_v)/c_A 判投机是否划算。

所有输入只有 traces（唯一真源），本模块不新建第二份统计。
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Sequence

from helix.core import (
    ALPHA,
    COST_TABLE,
    DEDUPE_TAU,
    H0,
    KAPPA_MIN,
    LSH_BANDS,
    LSH_ROWS,
    N_MIN,
    N_PERM,
    TOP_K_CLUSTERS,
    Trace,
    entropy,
    normalized_entropy,
    template_of,
)

from .clustering import (
    Clustering,
    build_signatures,
    cluster_sensitivity,
    coverage,
    lsh_recall,
)

# ---------------------------------------------------------------- 常量

TAU_GRID: tuple[float, ...] = (0.6, 0.7, 0.8, 0.9)

# "是否支撑同一决策"的判定阈值（代理口径，写进报告）
TEMPLATE_SIM_MIN = 0.70       # 模板序列相似度下限（相等时为 1.0）
ENTITY_JACCARD_MIN = 0.50     # 关键实体集合 Jaccard 下限

# 成本敏感性：把本地边际成本按云端单价的百分比折算
LOCAL_COST_FRACTIONS: tuple[float, ...] = (0.0, 0.05, 0.10, 0.25)

_NUM_RE = re.compile(r"\d[\d.,:/%\-]*")
_ID_RE = re.compile(r"[a-z_][a-z0-9_./\-]{2,}")


# ---------------------------------------------------------------- 记录层

@dataclass
class Record:
    """一条 trace 的分析视图（只读派生量，便于测试）。"""

    idx: int
    text: str
    local_ok: bool
    cloud_ok: bool
    local_answer: str
    cloud_answer: str
    local_template: str
    cloud_template: str
    local_entities: frozenset[str]
    cloud_entities: frozenset[str]
    decision: str
    accepted: bool | None
    label: bool | None
    label_source: str
    cost_local: float
    cost_local_basis: str
    cost_cloud: float
    cost_cloud_basis: str
    lat_local: float
    lat_cloud: float
    toks_local: tuple[int, int]
    toks_cloud: tuple[int, int]


def entities_of(s: str) -> frozenset[str]:
    """抽"关键实体"：数字（含日期/金额/百分比）+ 标识符（文件名、变量名等）。

    中文实体识别在本环境不可行（无分词、无模型），因此这里刻意只取
    **决策敏感的字面量**：数字和标识符。两侧都为空时退化为"空集=一致"，
    报告局限里会写明这一点。
    """
    t = (s or "").lower()
    out: set[str] = set()
    for m in _NUM_RE.finditer(t):
        v = m.group(0).strip(".,:/%-")
        if v:
            out.add(v)
    for m in _ID_RE.finditer(t):
        out.add(m.group(0))
    return frozenset(out)


def jaccard_sets(a: frozenset[str], b: frozenset[str]) -> float:
    if not a and not b:
        return 1.0
    union = a | b
    if not union:
        return 1.0
    return len(a & b) / len(union)


def template_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def _estimate_cost(side, is_local: bool) -> tuple[float, str]:
    """成本：优先用日志里实测 cost_usd，否则按 COST_TABLE x tokens 估算。"""
    if side.cost_usd and side.cost_usd > 0:
        return float(side.cost_usd), "measured"
    entry = COST_TABLE.get(side.model)
    if entry is None:
        entry = COST_TABLE["local" if is_local else "deepseek-chat"]
    est = (side.tokens_in * entry["in"] + side.tokens_out * entry["out"]) / 1_000_000.0
    return est, "estimated"


def _local_label(tr: Trace, local_tpl: str, cloud_tpl: str,
                 local_ent: frozenset[str], cloud_ent: frozenset[str]) -> tuple[bool | None, str]:
    """标注优先级：local_correct > verified_correct > accepted > 弱标注。"""
    if (tr.meta or {}).get("not_run"):
        # 任务清单行（只有 task.text）：没跑过模型，绝不记为失败
        return None, "no_model_output"
    oc = tr.outcome or {}
    loc = oc.get("local_correct")
    if loc is not None:
        return bool(loc), "local_correct"
    ver = oc.get("verified_correct")
    if ver is not None and tr.decision in ("local_commit", "local_commit_after_retry"):
        return bool(ver), "verified_correct"
    if not tr.local.ok:
        return False, "local_call_failed"
    acc = oc.get("accepted")
    if acc is not None and tr.decision in ("local_commit", "local_commit_after_retry"):
        return bool(acc), "accepted"
    if local_tpl and cloud_tpl:
        weak = (local_tpl == cloud_tpl
                and jaccard_sets(local_ent, cloud_ent) >= ENTITY_JACCARD_MIN)
        return weak, "weak"
    return None, "unlabeled"


def build_records(traces: Sequence[Trace], *, no_output: bool = False) -> list[Record]:
    """把 Trace 压成分析记录。

    no_output=True 表示输入只有任务文本（如 data/raw/tasks_real.jsonl），
    没有 model 输出：此时不产生任何标注、成本、延迟，p_L/κ 只能是 N/A。
    """
    out: list[Record] = []
    for i, tr in enumerate(traces):
        lt = template_of(tr.local.answer) if tr.local.answer else ""
        ct = template_of(tr.cloud.answer) if tr.cloud.answer else ""
        le = entities_of(tr.local.answer)
        ce = entities_of(tr.cloud.answer)
        if no_output:
            label, src = None, "no_model_output"
            cl, clb, ca, cab = 0.0, "none", 0.0, "none"
        else:
            label, src = _local_label(tr, lt, ct, le, ce)
            cl, clb = _estimate_cost(tr.local, is_local=True)
            ca, cab = _estimate_cost(tr.cloud, is_local=False)
        out.append(Record(
            idx=i,
            text=tr.text or "",
            local_ok=(False if no_output else bool(tr.local.ok)),
            cloud_ok=(False if no_output else bool(tr.cloud.ok)),
            local_answer=tr.local.answer or "",
            cloud_answer=tr.cloud.answer or "",
            local_template=lt,
            cloud_template=ct,
            local_entities=le,
            cloud_entities=ce,
            decision=tr.decision or "skipped",
            accepted=(None if (tr.outcome or {}).get("accepted") is None
                      else bool((tr.outcome or {}).get("accepted"))),
            label=label,
            label_source=src,
            cost_local=cl,
            cost_local_basis=clb,
            cost_cloud=ca,
            cost_cloud_basis=cab,
            lat_local=(0.0 if no_output else float(tr.local.latency_ms or 0.0)),
            lat_cloud=(0.0 if no_output else float(tr.cloud.latency_ms or 0.0)),
            toks_local=(int(tr.local.tokens_in or 0), int(tr.local.tokens_out or 0)),
            toks_cloud=(int(tr.cloud.tokens_in or 0), int(tr.cloud.tokens_out or 0)),
        ))
    return out


# ---------------------------------------------------------------- 1. rho_rep

def rho_rep(main: Clustering, top_k: int,
            tau_grid: Sequence[float],
            clusterings: dict[float, Clustering]) -> dict[str, Any]:
    cov = coverage(main, top_k)
    sens = []
    for t in tau_grid:
        c = clusterings[float(t)]
        cc = coverage(c, top_k)
        sens.append({
            "tau": float(t),
            "rho": round(cc["rho"], 4),
            "n_clusters": cc["n_clusters"],
            "top_sizes": cc["top_sizes"],
            "pair_mode": c.pair_mode,
            "lsh_recall_at_tau": round(lsh_recall(float(t)), 3),
        })
    return {
        "value": round(cov["rho"], 4),
        "top_k": top_k,
        "top_sizes": cov["top_sizes"],
        "covered": cov["covered"],
        "n": cov["n"],
        "n_clusters": cov["n_clusters"],
        "clusters_needed_for_50pct": cov["clusters_needed_for_50pct"],
        "clusters_needed_for_70pct": cov["clusters_needed_for_70pct"],
        "tau": main.tau,
        "pair_mode": main.pair_mode,
        "n_candidate_pairs": main.n_candidate_pairs,
        "n_accepted_pairs": main.n_accepted_pairs,
        "sensitivity": sens,
    }


# ---------------------------------------------------------------- 2. H_s

@dataclass
class ClusterStats:
    cluster_id: int
    n: int
    share: float
    n_solution: int
    n_from_cloud: int
    h_s: float | None            # 答案侧目标行为熵；无 model 输出时为 None
    h_raw: float
    n_templates: int
    top_template: str
    top_template_share: float
    h_s_task: float              # 任务侧代理熵：簇内任务文本模板的归一化熵
    n_task_templates: int
    top_task_template_share: float
    p_l: float | None
    n_labeled: int
    n_weak: int
    local_ok_rate: float
    cloud_ok_rate: float
    example_task: str

    @property
    def trainable(self) -> bool:
        return (self.h_s is not None and self.h_s < H0 and self.n >= N_MIN)

    @property
    def underpowered(self) -> bool:
        return (self.h_s is not None and self.h_s < H0 and self.n < N_MIN)

    @property
    def shortfall(self) -> int:
        return max(0, N_MIN - self.n)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "n": self.n,
            "share": round(self.share, 4),
            "n_solution": self.n_solution,
            "n_from_cloud": self.n_from_cloud,
            "h_s": None if self.h_s is None else round(self.h_s, 4),
            "h_raw_nats": round(self.h_raw, 4),
            "n_templates": self.n_templates,
            "top_template": self.top_template,
            "top_template_share": round(self.top_template_share, 4),
            "h_s_task": round(self.h_s_task, 4),
            "n_task_templates": self.n_task_templates,
            "top_task_template_share": round(self.top_task_template_share, 4),
            "p_l": None if self.p_l is None else round(self.p_l, 4),
            "n_labeled": self.n_labeled,
            "n_weak_labels": self.n_weak,
            "local_ok_rate": round(self.local_ok_rate, 4),
            "cloud_ok_rate": round(self.cloud_ok_rate, 4),
            "example_task": self.example_task,
            "trainable": self.trainable,
            "underpowered": self.underpowered,
            "shortfall_to_n_min": self.shortfall,
            "verdict": ("无答案数据（不可判定）" if self.h_s is None
                        else ("值得训练" if self.trainable
                              else ("低熵但样本不足" if self.underpowered
                                    else "不值得训练"))),
        }


def hs_table(records: Sequence[Record], main: Clustering,
             has_model_output: bool = True) -> dict[str, Any]:
    """按簇算 H_s 与 p_L，并分出"值得训练 / 边界 / 不值得训练"三栏。

    has_model_output=False（只有任务文本的输入）时，答案侧 H_s 不可判定，
    退化为任务侧代理 H_s_task，并用 unknown 桶明确标注"无答案数据"。
    """
    stats: list[ClusterStats] = []
    for cluster in main.clusters:
        members = [records[i] for i in cluster.members]
        # 目标行为标签：优先云端答案（参考行为），云端不可用再退回本地
        labels: list[str] = []
        n_from_cloud = 0
        if has_model_output:
            for r in members:
                if r.cloud_ok and r.cloud_template:
                    labels.append(r.cloud_template)
                    n_from_cloud += 1
                elif r.local_ok and r.local_template:
                    labels.append(r.local_template)
        if labels:
            # clamp: normalized_entropy 对单点质量返回 -0.0，避免报告里出现 "-0.000"
            h_s = max(0.0, normalized_entropy(labels))
            counts: dict[str, int] = {}
            for x in labels:
                counts[x] = counts.get(x, 0) + 1
            h_raw = max(0.0, entropy(counts.values()))
            top_tpl, top_cnt = max(counts.items(), key=lambda kv: (kv[1], kv[0]))
            top_share = top_cnt / len(labels)
            n_templates = len(counts)
        else:
            h_s = None
            h_raw, top_tpl, top_share, n_templates = 0.0, "", 0.0, 0

        # 任务侧代理熵：同一簇内"任务说法"的集中度（无需 model 输出）
        task_labels = [template_of(r.text) for r in members if r.text]
        if task_labels:
            h_s_task = max(0.0, normalized_entropy(task_labels))
            tcounts: dict[str, int] = {}
            for x in task_labels:
                tcounts[x] = tcounts.get(x, 0) + 1
            top_task_share = max(tcounts.values()) / len(task_labels)
            n_task_templates = len(tcounts)
        else:
            h_s_task, top_task_share, n_task_templates = 0.0, 0.0, 0

        labeled = [r for r in members if r.label is not None]
        p_l = (sum(1 for r in labeled if r.label) / len(labeled)) if labeled else None
        stats.append(ClusterStats(
            cluster_id=cluster.cluster_id,
            n=cluster.size,
            share=cluster.size / main.n if main.n else 0.0,
            n_solution=len(labels),
            n_from_cloud=n_from_cloud,
            h_s=h_s,
            h_raw=h_raw,
            n_templates=n_templates,
            top_template=top_tpl[:60],
            top_template_share=top_share,
            h_s_task=h_s_task,
            n_task_templates=n_task_templates,
            top_task_template_share=top_task_share,
            p_l=p_l,
            n_labeled=len(labeled),
            n_weak=sum(1 for r in members if r.label_source == "weak"),
            local_ok_rate=sum(1 for r in members if r.local_ok) / len(members) if members else 0.0,
            cloud_ok_rate=sum(1 for r in members if r.cloud_ok) / len(members) if members else 0.0,
            example_task=next((r.text for r in members if r.text), "")[:60],
        ))

    trainable = [s.to_dict() for s in stats if s.trainable]
    underpowered = [s.to_dict() for s in stats if s.underpowered]
    unknown = [s.to_dict() for s in stats if s.h_s is None]
    not_trainable = [s.to_dict() for s in stats
                     if not s.trainable and not s.underpowered and s.h_s is not None]
    return {
        "clusters": [s.to_dict() for s in stats],
        "trainable": trainable,
        "underpowered": underpowered,
        "not_trainable": not_trainable,
        "unknown": unknown,
        "h_s_available": bool(has_model_output and any(s.h_s is not None for s in stats)),
        "n_trainable": len(trainable),
        "n_underpowered": len(underpowered),
        "n_not_trainable": len(not_trainable),
        "n_unknown": len(unknown),
        "h0": H0,
        "n_min": N_MIN,
        "normalization": "normalized_entropy(labels) = H/lg(n)，n=簇内可用答案数",
        "task_normalization": "H_s_task = 同一公式，但 labels 是簇内任务文本模板（任务侧代理）",
    }


# ---------------------------------------------------------------- 3. kappa

def kappa_measure(records: Sequence[Record]) -> dict[str, Any]:
    """本地 vs 云端在"是否支撑同一决策"上的一致度（Cohen κ + 原始一致率）。"""
    pairs: list[tuple[Record, bool, float, float]] = []
    excluded = 0
    for r in records:
        if not (r.local_ok and r.cloud_ok):
            excluded += 1
            continue
        if not (r.local_template and r.cloud_template):
            excluded += 1
            continue
        tsim = template_similarity(r.local_template, r.cloud_template)
        ej = jaccard_sets(r.local_entities, r.cloud_entities)
        agree = tsim >= TEMPLATE_SIM_MIN and ej >= ENTITY_JACCARD_MIN
        pairs.append((r, agree, tsim, ej))

    n = len(pairs)
    if n == 0:
        return {"value": None, "p_observed": None, "p_expected": None,
                "n_pairs": 0, "n_excluded": excluded,
                "gate": KAPPA_MIN, "gate_pass": False,
                "mean_template_similarity": None, "mean_entity_jaccard": None,
                "thresholds": {"template_sim_min": TEMPLATE_SIM_MIN,
                               "entity_jaccard_min": ENTITY_JACCARD_MIN},
                "note": "没有可比较的本地/云端答案对"}
    p_o = sum(1 for _, a, _, _ in pairs if a) / n
    # 机会一致率：以"模板"为类别，两侧边缘分布的内积
    local_counts: dict[str, int] = {}
    cloud_counts: dict[str, int] = {}
    for r, _, _, _ in pairs:
        local_counts[r.local_template] = local_counts.get(r.local_template, 0) + 1
        cloud_counts[r.cloud_template] = cloud_counts.get(r.cloud_template, 0) + 1
    p_e = sum((local_counts.get(t, 0) / n) * (cloud_counts.get(t, 0) / n)
              for t in set(local_counts) | set(cloud_counts))
    if p_e >= 1.0:
        kappa = None
    else:
        kappa = (p_o - p_e) / (1.0 - p_e)
    return {
        "value": None if kappa is None else round(kappa, 4),
        "p_observed": round(p_o, 4),
        "p_expected": round(p_e, 4),
        "n_pairs": n,
        "n_excluded": excluded,
        "gate": KAPPA_MIN,
        "gate_pass": bool(kappa is not None and kappa >= KAPPA_MIN),
        "mean_template_similarity": round(sum(t for _, _, t, _ in pairs) / n, 4),
        "mean_entity_jaccard": round(sum(j for _, _, _, j in pairs) / n, 4),
        "thresholds": {"template_sim_min": TEMPLATE_SIM_MIN,
                       "entity_jaccard_min": ENTITY_JACCARD_MIN},
        "note": "代理指标：模板一致+实体一致≈支撑同一决策；不区分'压缩损失'与'模型能力差'",
    }


# ---------------------------------------------------------------- 4. p_L

def p_local(records: Sequence[Record], main: Clustering,
            has_model_output: bool = True) -> dict[str, Any]:
    labeled = [r for r in records if r.label is not None]
    n_all = len(records)
    n_labeled = len(labeled)
    if n_labeled == 0:
        return {"value": None, "n_labeled": 0, "n_total": n_all,
                "n_unlabeled": n_all, "sources": {}, "weak_share": None,
                "weak_share_of_all": None, "by_cluster": [],
                "reason": "no_model_output" if not has_model_output else "no_labels",
                "note": ("输入只有任务文本、没有 model 输出，p_L 不可判定"
                         if not has_model_output
                         else "没有任何可用标注（无 outcome、无 accepted、无双侧答案）")}
    correct = sum(1 for r in labeled if r.label)
    p = correct / n_labeled
    sources: dict[str, int] = {}
    for r in labeled:
        sources[r.label_source] = sources.get(r.label_source, 0) + 1
    weak = sources.get("weak", 0)
    by_cluster = []
    for cluster in main.clusters:
        members = [records[i] for i in cluster.members if records[i].label is not None]
        if not members:
            by_cluster.append({
                "cluster_id": cluster.cluster_id,
                "n": cluster.size,
                "n_labeled": 0,
                "p_l": None,
                "weak_share": None,
            })
            continue
        c = sum(1 for r in members if r.label)
        w = sum(1 for r in members if r.label_source == "weak")
        by_cluster.append({
            "cluster_id": cluster.cluster_id,
            "n": cluster.size,
            "n_labeled": len(members),
            "p_l": round(c / len(members), 4),
            "weak_share": round(w / len(members), 4),
        })
    return {
        "value": round(p, 4),
        "n_labeled": n_labeled,
        "n_total": n_all,
        "n_unlabeled": n_all - n_labeled,
        "n_correct": correct,
        "sources": sources,
        "weak_share": round(weak / n_labeled, 4),
        "weak_share_of_all": round(weak / n_all, 4) if n_all else None,
        "by_cluster": by_cluster,
        "note": "标注优先级 local_correct > verified_correct > accepted > 弱标注(模板+实体一致)",
    }


# ---------------------------------------------------------------- 5. 成本比

def cost_analysis(records: Sequence[Record], p_l: dict[str, Any],
                  verifier_cost_frac: float = 0.0) -> dict[str, Any]:
    """均摊 c_L : c_A : c_v，判定投机是否划算（a > (c_L+c_v)/c_A）。"""
    n = len(records)
    if n == 0:
        return {"c_L": None, "c_A": None, "c_v": None, "ratio": None,
                "a": None, "threshold_a": None, "worthwhile": None,
                "reason": "no_traces", "bases": {},
                "note": "无轨迹，成本无法计算"}
    c_l = sum(r.cost_local for r in records) / n
    c_a = sum(r.cost_cloud for r in records) / n
    bases = {
        "c_L": _basis_summary(records, "cost_local_basis"),
        "c_A": _basis_summary(records, "cost_cloud_basis"),
    }
    # 验证器成本：P0 阶段证书检查是本地确定性代码，无模型调用 → 0 USD。
    # 允许按 c_A 的比例建模（--verifier-cost-frac），用来做敏感性。
    c_v = max(0.0, verifier_cost_frac) * c_a
    a = p_l.get("value")
    a_strict = (sum(1 for r in records
                    if r.decision in ("local_commit", "local_commit_after_retry"))
                / n)
    no_cost_data = c_a <= 0 and all(
        (r.cost_local <= 0 and r.cost_cloud <= 0) for r in records)
    if c_a > 0 and a is not None:
        threshold = (c_l + c_v) / c_a
        spec_cost = c_l + c_v + (1.0 - a) * c_a
        saving = 1.0 - spec_cost / c_a
        worthwhile = bool(a > threshold)
    else:
        threshold = None
        spec_cost = None
        saving = None
        worthwhile = None

    # 敏感性：本地边际成本按云端单价的百分比折算（含电费/折旧的粗代理）
    sens = []
    for frac in LOCAL_COST_FRACTIONS:
        cl_f = frac * c_a
        thr = (cl_f + c_v) / c_a if c_a > 0 else None
        spec_f = (cl_f + c_v + (1.0 - a) * c_a) if (c_a > 0 and a is not None) else None
        sens.append({
            "local_price_frac": frac,
            "c_L": round(cl_f, 8),
            "threshold_a": None if thr is None else round(thr, 4),
            "worthwhile": None if (thr is None or a is None) else bool(a > thr),
            "saving_fraction": (None if (spec_f is None or c_a <= 0)
                                else round(1.0 - spec_f / c_a, 4)),
        })

    # 观测口径成本（双跑日志：本地+云端都跑了）与部署口径（当前决策）
    meas = sum(r.cost_local + r.cost_cloud for r in records) / n
    deployed = sum(
        r.cost_local + (r.cost_cloud if r.decision in ("escalate", "local_commit_after_retry")
                        else 0.0)
        for r in records) / n

    lat_l = _mean([r.lat_local for r in records if r.lat_local > 0])
    lat_a = _mean([r.lat_cloud for r in records if r.lat_cloud > 0])
    exp_lat = (None if (lat_l is None or lat_a is None or a is None)
               else lat_l + (1.0 - a) * lat_a)

    return {
        "c_L": round(c_l, 8),
        "c_A": round(c_a, 8),
        "c_v": round(c_v, 8),
        "bases": bases,
        "ratio": (None if c_a <= 0 else {
            "c_L": round(c_l / c_a, 4), "c_A": 1.0, "c_v": round(c_v / c_a, 4)}),
        "a": a,
        "a_strict_commit_rate": round(a_strict, 4),
        "threshold_a": None if threshold is None else round(threshold, 4),
        "worthwhile": worthwhile,
        "speculative_cost": None if spec_cost is None else round(spec_cost, 8),
        "cloud_only_cost": round(c_a, 8),
        "saving_fraction": None if saving is None else round(saving, 4),
        "cost_sensitivity": sens,
        "latency": {
            "local_ms": None if lat_l is None else round(lat_l, 1),
            "cloud_ms": None if lat_a is None else round(lat_a, 1),
            "local_over_cloud": (None if (lat_l is None or not lat_a)
                                 else round(lat_l / lat_a, 4)),
            "expected_speculative_ms": None if exp_lat is None else round(exp_lat, 1),
        },
        "measurement_cost_per_task": round(meas, 8),
        "deployed_policy_cost_per_task": round(deployed, 8),
        "reason": "no_cost_data" if no_cost_data else None,
        "note": ("输入没有 token/cost 数据（纯任务清单），成本比不可判定"
                 if no_cost_data else
                 "c_v 默认 0：P0 证书检查是本地确定性代码，无模型调用；local 单价取 COST_TABLE=0"),
    }


def _basis_summary(records: Sequence[Record], attr: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in records:
        b = getattr(r, attr)
        out[b] = out.get(b, 0) + 1
    return out


def _mean(xs: Sequence[float]) -> float | None:
    return (sum(xs) / len(xs)) if xs else None


def is_mock_trace(tr: Trace) -> bool:
    """runner 的 mock 适配器会在 meta 里标 mock=True / adapters 含 mock。"""
    for obj in (tr.meta, tr.local.meta, tr.cloud.meta):
        if not isinstance(obj, dict):
            continue
        if obj.get("mock") is True:
            return True
        adapters = obj.get("adapters")
        if isinstance(adapters, dict) and any("mock" in str(v).lower()
                                              for v in adapters.values()):
            return True
    return False


# ---------------------------------------------------------------- 分档

def _hs_txt(c: dict[str, Any]) -> str:
    h = c.get("h_s")
    return "H_s=N/A" if h is None else f"H_s={h:.2f}"


def classify(rho: float | None, n: int, kappa: dict[str, Any],
             hs: dict[str, Any], has_model_output: bool = True) -> dict[str, Any]:
    """A/B/C 分档 + 一句话判断 + 三条具体建议。

    has_model_output=False（只有任务清单）时仍按 ρ_rep 给出方向性档位，
    但结论置信度标为低，并在建议里把"补 model 输出"放第一位。
    """
    if rho is None or n == 0:
        return {
            "code": "N/A",
            "rho_used": rho,
            "reason": "没有可用任务，无法判定 ρ_rep，不能分档。",
            "headline": "数据不足，先跑 helix.runner 或 `python3 -m helix.analyze demo` 验证管线。",
            "recommendations": [
                "先积累至少 200 条双跑轨迹（G0 下限），再重跑本报告。",
                "用 demo 子命令确认 analyze 管线与报告格式无误。",
                "确认 traces.jsonl 的 outcome 至少覆盖 local_correct 或 accepted，否则 p_L 只能弱标注。",
            ],
            "confidence": "无",
        }
    if rho > 0.70:
        code = "A"
        headline = (f"ρ_rep={rho:.2f} > 0.70：任务高度重复，值得做「本地化 + 技能结晶」，"
                    f"把云端降到升级/校准角色。")
    elif rho >= 0.40:
        code = "B"
        headline = (f"ρ_rep={rho:.2f} ∈ [0.40, 0.70]：任务半结构化，只对头部簇做局部本地化，"
                    f"其余维持云端直跑 + 本地验证。")
    else:
        code = "C"
        headline = (f"ρ_rep={rho:.2f} < 0.40：任务长尾/一次性占比高，不值得做本地生成替代，"
                    f"只做「本地验证器/路由器」这一层。")
    recs = _recommendations(code, rho, n, kappa, hs, has_model_output)
    confidence = _confidence(n, kappa)
    if not has_model_output:
        confidence = ("低：只有任务侧输入（无 model 输出），仅 ρ_rep 与 H_s_task 可用，"
                      "其余数字 N/A，档位只作方向参考")
    return {
        "code": code,
        "rho_used": rho,
        "reason": _reason(code, rho, n, kappa, hs, has_model_output),
        "headline": headline,
        "recommendations": recs,
        "confidence": confidence,
    }


def _reason(code: str, rho: float, n: int, kappa: dict[str, Any],
            hs: dict[str, Any], has_model_output: bool = True) -> str:
    parts = [f"ρ_rep={rho:.2f}（tau=0.80）"]
    parts.append(f"样本 n={n}" + ("（未达 G0=200，结论仅参考）" if n < 200 else "（已达 G0）"))
    if not has_model_output:
        hts = [c["h_s_task"] for c in hs.get("clusters", []) if c["n"] >= 2]
        parts.append("输入只有任务文本：没有 model 输出，p_L/κ/H_s 不可判定")
        if hts:
            parts.append(f"任务侧 H_s_task 最低 {min(hts):.2f}（仅 n≥2 的簇）")
        else:
            parts.append("样本里没有重复任务，任务侧熵也无从比较")
        return "；".join(parts) + "。"
    k = kappa.get("value")
    parts.append("κ=" + ("N/A" if k is None else f"{k:.2f}")
                 + ("，过 0.90 门禁（可用符号信道）" if kappa.get("gate_pass")
                    else "，未过 0.90 门禁（符号信道关闭）"))
    parts.append(f"H_s<H0 的簇 {hs.get('n_trainable', 0)} 个可训 / "
                 f"{hs.get('n_underpowered', 0)} 个低熵但样本不足")
    return "；".join(parts) + "。"


def _recommendations(code: str, rho: float, n: int, kappa: dict[str, Any],
                     hs: dict[str, Any], has_model_output: bool = True) -> list[str]:
    top = [c for c in hs.get("clusters", [])[:3]]
    top_desc = "、".join(
        f"#{c['cluster_id']}「{c['example_task'][:14]}」(n={c['n']})"
        for c in top) or "（无）"
    need = max(0, N_MIN - max([c["n"] for c in hs.get("clusters", [])] or [0]))
    under = hs.get("underpowered", [])
    low_ent = [c for c in hs.get("clusters", []) if c.get("h_s") is not None
               and c["h_s"] < H0]
    if not has_model_output:
        top_cover = (sum(c["n"] for c in top) / n) if n else 0.0
        by_task = sorted([c for c in hs.get("clusters", []) if c["n"] >= 3],
                         key=lambda c: c["h_s_task"])[:3]
        task_desc = "、".join(
            f"#{c['cluster_id']}「{c['example_task'][:12]}」(n={c['n']},"
            f"H_s_task={c['h_s_task']:.2f})" for c in by_task) or "（无 n≥3 的簇）"
        return [
            f"先补 model 输出：用 `helix.runner` 对头部簇 {top_desc} 补采双跑日志；"
            f"没有 p_L/κ/H_s，「值得训练」无法判定，本档位（Plan {code}）只是方向。",
            f"按 ρ_rep={rho:.2f} 排补采优先级：前 {len(top)} 个簇覆盖 "
            f"{top_cover:.0%} 的任务，先把它们补到 n≥{N_MIN}，再谈长尾。",
            f"任务侧 H_s_task 最低的簇优先做技能候选：{task_desc}。"
            "任务说法集中只说明输入像同一技能，是否可训还要看答案侧 H_s 与 p_L。",
        ]
    if code == "A":
        return [
            f"把头部簇 {top_desc} 作为 L1 技能候选，先接证书引擎 + ACI 灰盒（α={ALPHA}），"
            f"不要把「可训」当成已训。",
            f"补采样本：最大簇离 N_MIN={N_MIN} 还差 {need} 条；"
            f"{len(under)} 个低熵簇在样本补齐前只做观察，不做蒸馏。",
            "云端不撤：保留 escalate 路径，把 G1 的自主率目标（≥0.45）与 p_L 一起监控；"
            "成本上投机已划算，真正的瓶颈是本地延迟与 κ 门禁。",
        ]
    if code == "B":
        names = "、".join(
            f"#{c['cluster_id']}「{c['example_task'][:12]}」(n={c['n']},{_hs_txt(c)})"
            for c in low_ent[:3]) or "（暂无低熵簇）"
        return [
            f"只对低熵簇做结晶：{names}；其余任务保持「云端直跑 + 本地证书验证」，"
            "不要全量本地化。",
            f"用 MinHash 指纹给重复任务去重后再补采，把头部簇样本推到 N_MIN={N_MIN}"
            f"（当前最大簇还差 {need} 条）。",
            "符号压缩信道暂缓："
            + ("κ 已过门禁，可先做小流量 A/B。" if kappa.get("gate_pass")
               else f"κ={kappa.get('value')} < {KAPPA_MIN} 门禁，只能走自然语言短答 + 证书，"
                    "先优化压缩协议再谈信道。"),
        ]
    return [
        f"放弃「本地生成替代」：ρ_rep={rho:.2f} 说明长尾占大头，"
        "本地模型只做验证器/路由器，省的是错误升级而不是生成成本。",
        "用 benchmark 选型表挑最小可用 guard 模型（1B~1.5B Q4），"
        "目标是降 escalate 误判率（G1 invalid_escalation ≤ 0.20）。",
        "先改产品侧：把入口模板化、引导重复任务，让 ρ_rep 涨到 0.4 以上再谈蒸馏；"
        "同时把 p_L 的标注覆盖率补上（现在有相当比例是弱标注）。",
    ]


def _confidence(n: int, kappa: dict[str, Any]) -> str:
    if n < 60:
        return "低（n<60，任何分档都不可当决策依据）"
    if n < 200:
        return "低-中（未达 G0=200，只能看方向）"
    if kappa.get("value") is None:
        return "中（n 够，但 κ 无有效比较对）"
    return "中-高（n≥200；仍有标注弱、聚类代理两层不确定性）"


# ---------------------------------------------------------------- 汇总入口

def analyze_traces(traces: Sequence[Trace], *,
                   source_path: str = "",
                   tau: float = DEDUPE_TAU,
                   top_k: int = TOP_K_CLUSTERS,
                   tau_grid: Sequence[float] = TAU_GRID,
                   verifier_cost_frac: float = 0.0,
                   mode: str = "real",
                   input_kind: str | None = None) -> dict[str, Any]:
    """从 traces 算出完整 P0 结果（JSON 友好的 dict）。

    input_kind:
      * "trace" —— 双跑日志（有 local/cloud 输出）：五数齐全；
      * "tasks" —— 纯任务清单（如 data/raw/tasks_real.jsonl）：只能算
        ρ_rep 与任务侧 H_s_task，p_L/κ/H_s/成本比给 N/A；
      * None    —— 自动判断（有任一 model 答案即按 trace 处理）。
    """
    if input_kind is None:
        if not traces:
            input_kind = "empty"
        elif any((tr.local.answer or tr.cloud.answer) for tr in traces):
            input_kind = "trace"
        else:
            input_kind = "tasks"
    has_model_output = input_kind == "trace"
    records = build_records(traces, no_output=not has_model_output)
    n = len(records)
    n_mock = sum(1 for tr in traces if is_mock_trace(tr))
    texts = [r.text for r in records]
    signatures = build_signatures(texts)

    grid = sorted({round(float(t), 2) for t in tau_grid} | {round(float(tau), 2)})
    clusterings = cluster_sensitivity(signatures, grid)
    main = clusterings[round(float(tau), 2)]

    rho = rho_rep(main, top_k, grid, clusterings)
    hs = hs_table(records, main, has_model_output=has_model_output)
    kappa = kappa_measure(records)
    p_l = p_local(records, main, has_model_output=has_model_output)
    cost = cost_analysis(records, p_l, verifier_cost_frac=verifier_cost_frac)
    tier = classify(rho["value"] if n else None, n, kappa, hs,
                    has_model_output=has_model_output)

    warnings = _warnings(n, rho, kappa, p_l, cost, hs, has_model_output)
    if n_mock:
        warnings.insert(0, f"{n_mock}/{n} 条轨迹来自 mock 适配器（meta.mock=true）："
                           "五数反映的是 mock 分布，不能当作真实机型/模型的结论。")
    limitations = _limitations(main, n, kappa, p_l, hs, has_model_output)
    gates = {
        "G0_min_traces": {"need": 200, "have": n, "pass": n >= 200},
        "kappa_min": {"need": KAPPA_MIN, "have": kappa.get("value"),
                      "pass": (None if kappa.get("n_pairs", 0) == 0
                               else bool(kappa.get("gate_pass")))},
        "n_min_per_skill": {"need": N_MIN, "max_cluster": max(
            [c["n"] for c in hs["clusters"]] or [0]),
            "pass": (None if not hs.get("h_s_available")
                     else any(c["trainable"] for c in hs["clusters"]))},
    }
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "traces_path": source_path,
            "n_traces": n,
            "n_mock": n_mock,
            "mock_adapter": n_mock > 0,
            "input_kind": input_kind,
            "has_model_output": has_model_output,
            "mode": "empty" if n == 0 else mode,
        },
        "config": {
            "tau": round(float(tau), 2),
            "tau_grid": grid,
            "top_k": top_k,
            "H0": H0,
            "N_MIN": N_MIN,
            "KAPPA_MIN": KAPPA_MIN,
            "ALPHA": ALPHA,
            "DEDUPE_TAU": DEDUPE_TAU,
            "TOP_K_CLUSTERS": TOP_K_CLUSTERS,
            "n_perm": N_PERM,
            "lsh_bands": LSH_BANDS,
            "lsh_rows": LSH_ROWS,
            "template_sim_min": TEMPLATE_SIM_MIN,
            "entity_jaccard_min": ENTITY_JACCARD_MIN,
        },
        "clustering": main.as_dict(),
        "rho_rep": rho,
        "hs": hs,
        "kappa": kappa,
        "p_L": p_l,
        "cost": cost,
        "tier": tier,
        "gates": gates,
        "warnings": warnings,
        "limitations": limitations,
        "five_numbers": {
            "rho_rep": rho["value"],
            "h_s_min": min([c["h_s"] for c in hs["clusters"]
                            if c.get("h_s") is not None], default=None),
            "h_s_task_min": min([c["h_s_task"] for c in hs["clusters"]
                                 if c["n"] >= 2], default=None),
            "h_s_trainable": len(hs["trainable"]),
            "h_s_available": hs.get("h_s_available", False),
            "kappa": kappa.get("value"),
            "p_L": p_l.get("value"),
            "cost_ratio_cL_over_cA": (cost.get("ratio") or {}).get("c_L"),
            "speculative_worthwhile": cost.get("worthwhile"),
        },
    }


def _warnings(n: int, rho: dict, kappa: dict, p_l: dict,
              cost: dict, hs: dict, has_model_output: bool = True) -> list[str]:
    out: list[str] = []
    if n == 0:
        return ["没有轨迹：所有数字为空，报告只说明方法。"]
    if n < 200:
        out.append(f"n={n} < G0 要求 200：五数只能看方向，不能作为门禁判定。")
    if not has_model_output:
        out.append("没有 model 输出：p_L、κ、答案侧 H_s、成本比均为 N/A；"
                   "「值得训练」不可判定，只能给方向性档位。")
        if rho["pair_mode"] == "lsh":
            out.append("聚类只用 LSH 候选对（n 过大），tau 低时可能漏近邻对，ρ_rep 偏低。")
        return out
    weak = p_l.get("weak_share")
    if weak is not None and weak > 0.3:
        out.append(f"弱标注占比 {weak:.0%}：p_L 依赖「本地/云端答案模板+实体一致」代理，"
                   "语义等价但表述不同的答案会被算错，p_L 可能被低估。")
    if kappa.get("value") is not None and not kappa.get("gate_pass"):
        out.append(f"κ={kappa['value']} < {KAPPA_MIN}：按计划不允许用符号压缩信道。")
    if cost.get("worthwhile") is False:
        out.append("成本上投机不划算（a 未超过 (c_L+c_v)/c_A），收益只能来自质量/延迟。")
    if n and not any(c["trainable"] for c in hs["clusters"]):
        out.append(f"没有任何簇同时满足 H_s<{H0} 且 n≥{N_MIN}："
                   "「值得训练」为空是阈值约束，不代表任务不可训。")
    if rho["pair_mode"] == "lsh":
        out.append("聚类只用 LSH 候选对（n 过大），tau 低时可能漏近邻对，ρ_rep 偏低。")
    return out


def _limitations(main: Clustering, n: int, kappa: dict,
                 p_l: dict, hs: dict, has_model_output: bool = True) -> list[str]:
    out = [
        "ρ_rep 的簇是 MinHash/LSH 近似重复聚类（k=3 词级 shingle），"
        "语义相同但措辞不同的任务未必同簇，可能低估重复度；tau 敏感性表给了下界估计。",
        "H_s 用 normalized_entropy 归一（除以 lg n），n 越大的簇机械性偏低；"
        "报告同时给 raw nats 与模板数，判断时以两者共同解读为准。",
        "H_s 的标签取云端答案模板（参考行为）；云端失败时才退回本地答案，"
        "因此它度量的是「任务类型的行为集中度」，不是本地模型的一致性。",
        "κ 是代理指标：模板序列相似度 + 数字/标识符实体 Jaccard，"
        "无法识别「语义等价但用词不同」，且混淆了压缩损失与模型能力差异。",
        "p_L 依赖标注质量：优先 local_correct，其次 accepted，最后弱标注；"
        "弱标注比例高时 p_L 只能当先验。",
        "成本只用 COST_TABLE 与 token 估算，本地电费/折旧按 0 处理；"
        "c_v 默认 0（证书检查是本地确定性代码），已给本地价格折算的敏感性表。",
        "双跑日志里云端每条都跑过，观测成本含测量开销；部署成本按 decision 重算，"
        "两者不可混用。",
        "聚类用并查集传递闭包，单链传播可能把 A~B、B~C 并成 {A,B,C}（即使 A、C 不相似），"
        "tau 越低越明显。",
    ]
    if main.pair_mode == "lsh":
        out.append(f"本次 n={n} 超过全对比较上限，聚类仅基于 LSH 候选对。")
    if not has_model_output:
        out.extend([
            "纯任务清单输入（无 model 输出）：p_L、κ、答案侧 H_s、成本比都无法计算，"
            "本报告只回答「任务重复度」与「任务说法集中度」，不能回答「值不值得训练」。",
            "H_s_task 是任务文本模板的归一化熵，只说明输入侧的集中度；"
            "答案侧 H_s 需要 model 输出（helix.runner 双跑）。",
            "任务清单没有 outcome 标注，无法校正「用户是否接受」这类质量信号。",
        ])
    return out
