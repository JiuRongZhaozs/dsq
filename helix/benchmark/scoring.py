"""打分与排序：coverage / cost / latency / ram，三条排序 + 一个综合分。

指标口径（全部可解释、可复算）：

* coverage        = 判据通过的任务数 / 任务总数（``evalset.judge``）；错误调用记不通过
* cost_per_task    = 每任务的**等效电费**（USD）。COST_TABLE 把本地成本记 0，
                     所以这里用「功耗 × 延迟 × 电价」的电量代理成本，属建模值。
* p50 / p99         = 成功调用的 wall-clock 延迟分位数（最近秩法；p99 在 80 样本上
                     等价于最大值，置信度低，报告里有说明）
* est_ram / total  = 权重 + 运行时开销 + KV cache；对照本机可用内存判定能不能装下
* 三条排序          = coverage 优先 / coverage÷cost 优先 / coverage÷latency 优先
* 综合分            = 三条指标各自 min-max 归一后加权（默认 0.5 / 0.3 / 0.2），只对
                     **装得下的候选**计算 —— 装不下的不进推荐，只进"如果无视内存"的对照
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from typing import Any

from . import capability as cap
from . import evalset
from .providers import Generation, provider_for

EPS_COST = 1e-9          # USD，避免除零
EPS_LAT = 1e-3           # 秒
DEFAULT_WEIGHTS = {"coverage": 0.50, "cost": 0.30, "latency": 0.20}

# 敏感性分析：换几组权重看推荐会不会翻
WEIGHT_VARIANTS = (
    ("默认 0.5/0.3/0.2", {"coverage": 0.50, "cost": 0.30, "latency": 0.20}),
    ("覆盖加权 0.7/0.2/0.1", {"coverage": 0.70, "cost": 0.20, "latency": 0.10}),
    ("延迟加权 0.4/0.2/0.4", {"coverage": 0.40, "cost": 0.20, "latency": 0.40}),
    ("成本加权 0.4/0.5/0.1", {"coverage": 0.40, "cost": 0.50, "latency": 0.10}),
)


def percentile(values: list[float], q: float) -> float:
    """最近秩法分位数（不插值），q ∈ [0,100]。"""
    if not values:
        return 0.0
    s = sorted(values)
    if q <= 0:
        return s[0]
    if q >= 100:
        return s[-1]
    k = max(0, min(len(s) - 1, math.ceil(q / 100.0 * len(s)) - 1))
    return s[k]


@dataclass
class CandidateResult:
    candidate: dict
    ram: dict
    fit: dict
    n: int = 0
    correct: int = 0
    coverage: float = 0.0
    coverage_by_type: dict[str, float] = field(default_factory=dict)
    expected_coverage: float | None = None
    errors: int = 0
    cost_usd: float = 0.0
    energy_j: float = 0.0
    p50_ms: float = 0.0          # 平衡四类工作负载后的 p50（见 run_candidate 注释）
    p99_ms: float = 0.0          # 四类 p99 的最大值（尾部由最慢类型决定）
    mean_ms: float = 0.0
    lat_by_type: dict[str, dict] = field(default_factory=dict)
    value_cost: float = 0.0        # coverage / (cost + ε)
    value_latency: float = 0.0     # coverage / (p50_s + ε)
    composite: float | None = None
    ranks: dict[str, int] = field(default_factory=dict)
    min_ctx: int | None = None
    rows: list[dict] = field(default_factory=list)

    @property
    def id(self) -> str:
        return self.candidate.get("id", "")

    @property
    def feasible(self) -> bool:
        return self.fit.get("status") in ("ok", "tight")

    def to_public_dict(self) -> dict:
        d = {
            "id": self.id,
            "name": self.candidate.get("name"),
            "family": self.candidate.get("family"),
            "params_b": self.candidate.get("params_b"),
            "quant": self.candidate.get("quant"),
            "est_ram_gb": self.candidate.get("est_ram_gb"),
            "ram": self.ram,
            "ram_total_gb": self.ram.get("total_gb"),
            "fit": self.fit,
            "feasible": self.feasible,
            "min_ctx_to_fit": self.min_ctx,
            "n_tasks": self.n,
            "coverage": round(self.coverage, 4),
            "expected_coverage": (None if self.expected_coverage is None
                                  else round(self.expected_coverage, 4)),
            "coverage_by_type": {k: round(v, 4) for k, v in self.coverage_by_type.items()},
            "correct": self.correct,
            "errors": self.errors,
            "cost_usd_per_task": self.cost_usd,
            "energy_j_per_task": round(self.energy_j, 2),
            "coverage_per_micro_usd": (round(self.coverage / (self.cost_usd * 1e6), 3)
                                       if self.cost_usd > 0 else None),
            "coverage_per_second": round(self.value_latency, 3),
            "p50_ms": round(self.p50_ms, 1),
            "p99_ms": round(self.p99_ms, 1),
            "mean_ms": round(self.mean_ms, 1),
            "lat_by_type": self.lat_by_type,
            "composite": (None if self.composite is None else round(self.composite, 2)),
            "ranks": self.ranks,
        }
        return d


@dataclass
class BenchmarkRun:
    results: list[CandidateResult]
    items: list[dict]
    dataset: dict
    device: dict
    provider: dict
    data_source: str
    data_source_label: str
    seed: int
    weights: dict
    warnings: list[str] = field(default_factory=list)
    generated_at: str = ""


# ---------------------------------------------------------------- 单候选评测


def run_candidate(provider, candidate: dict, items: list[dict], budget_gb: float) -> CandidateResult:
    ram = cap.ram_estimate(candidate["est_ram_gb"], candidate["params_b"], ctx=2048)
    fit = cap.fit_verdict(ram["total_gb"], budget_gb)
    res = CandidateResult(candidate=candidate, ram=ram, fit=fit,
                          min_ctx=cap.min_ctx_to_fit(candidate["est_ram_gb"],
                                                     candidate["params_b"], budget_gb))
    type_hits: dict[str, int] = {t: 0 for t in cap.TYPE_KEYS}
    type_n: dict[str, int] = {t: 0 for t in cap.TYPE_KEYS}
    lat_ok: list[float] = []
    lat_by_type: dict[str, list[float]] = {t: [] for t in cap.TYPE_KEYS}
    energies: list[float] = []
    p_expected: list[float] = []

    for item in items:
        t = item.get("type")
        gen: Generation = provider.generate(item["prompt"], meta={"item": item})
        judged = evalset.judge(item, gen.answer)
        row = {
            "id": item.get("id"),
            "type": t,
            "difficulty": item.get("difficulty"),
            "ok": gen.ok,
            "error": gen.error,
            "answer": gen.answer,
            "latency_ms": gen.latency_ms,
            "tokens_in": gen.tokens_in,
            "tokens_out": gen.tokens_out,
            "correct": bool(judged["correct"]) and gen.ok,
            "reason": judged["reason"],
        }
        if gen.ok:
            row["p_correct"] = gen.meta.get("p_correct")
            row["intended_correct"] = gen.meta.get("intended_correct")
            if row.get("p_correct") is not None:
                p_expected.append(float(row["p_correct"]))
        t = t if t in type_n else cap.TYPE_EXTRACTION
        type_n[t] += 1
        if row["correct"]:
            type_hits[t] += 1
        if gen.ok:
            lat_ok.append(gen.latency_ms)
            lat_by_type.setdefault(t, []).append(gen.latency_ms)
            energies.append(cap.energy_j(gen.latency_ms, candidate["est_ram_gb"]))
        res.rows.append(row)

    res.n = len(items)
    res.correct = sum(1 for r in res.rows if r["correct"])
    res.errors = sum(1 for r in res.rows if not r["ok"])
    res.coverage = res.correct / res.n if res.n else 0.0
    res.coverage_by_type = {k: (type_hits[k] / type_n[k] if type_n[k] else 0.0)
                            for k in type_hits}
    res.expected_coverage = (sum(p_expected) / len(p_expected)) if p_expected else None
    res.energy_j = sum(energies) / len(energies) if energies else 0.0
    res.cost_usd = cap.energy_cost_usd(res.energy_j)
    # 延迟分位数必须**按任务类型分层**再汇总：
    # 四类任务的生成长度差 15 倍（分类 3 token vs 改写 34 token），把 80 条样本混在一起
    # 算 p50，中位数恰好落在「短任务簇 / 长任务簇」的交界上，同参数量的两个模型都能差 50%
    # —— 那是统计假象，不是模型差异。所以用「四类 p50 的中位数」作为平衡工作负载下的典型延迟，
    # 用「四类 p99 的最大值」作为尾部延迟（尾部由最慢的任务类型决定）。
    res.lat_by_type = {
        t: {"p50": round(percentile(v, 50), 1),
            "p99": round(percentile(v, 99), 1),
            "mean": round(sum(v) / len(v), 1) if v else 0.0,
            "n": len(v)}
        for t, v in lat_by_type.items()
    }
    type_p50 = [d["p50"] for d in res.lat_by_type.values() if d["n"]]
    type_p99 = [d["p99"] for d in res.lat_by_type.values() if d["n"]]
    res.p50_ms = statistics.median(type_p50) if type_p50 else 0.0
    res.p99_ms = max(type_p99) if type_p99 else 0.0
    res.mean_ms = (sum(lat_ok) / len(lat_ok)) if lat_ok else 0.0
    res.value_cost = res.coverage / (res.cost_usd + EPS_COST)
    res.value_latency = res.coverage / (res.p50_ms / 1000.0 + EPS_LAT)
    return res


# ---------------------------------------------------------------- 排序 / 综合分


def _minmax(values: list[float]) -> list[float]:
    if not values:
        return []
    lo, hi = min(values), max(values)
    if hi - lo <= 1e-12:
        return [1.0 for _ in values]
    return [(v - lo) / (hi - lo) for v in values]


def _rank_group(results: list[CandidateResult], key, reverse: bool = True) -> dict[str, int]:
    ordered = sorted(results, key=key, reverse=reverse)
    return {r.id: i + 1 for i, r in enumerate(ordered)}


def apply_rankings(results: list[CandidateResult], weights: dict | None = None) -> list[CandidateResult]:
    """给所有候选算三条排序的 rank；综合分只对装得下的候选计算。"""
    w = dict(DEFAULT_WEIGHTS if weights is None else weights)
    # 三条排序在**全部候选**上算，这样读者能看到「3B coverage 第一但装不下」
    results.sort(key=lambda r: (-r.coverage, r.ram["total_gb"]))
    rk_cov = _rank_group(results, key=lambda r: (r.coverage, -r.ram["total_gb"]))
    rk_cost = _rank_group(results, key=lambda r: r.value_cost)
    rk_lat = _rank_group(results, key=lambda r: r.value_latency)
    for r in results:
        r.ranks = {"coverage": rk_cov[r.id],
                   "value_cost": rk_cost[r.id],
                   "value_latency": rk_lat[r.id]}

    feasible = [r for r in results if r.feasible]
    if not feasible:
        feasible = list(results)          # 全装不下：退化成全候选比，报告会显式说明
    cov_n = _minmax([r.coverage for r in feasible])
    cost_n = _minmax([r.value_cost for r in feasible])
    lat_n = _minmax([r.value_latency for r in feasible])
    for i, r in enumerate(feasible):
        score = (w.get("coverage", 0.5) * cov_n[i]
                 + w.get("cost", 0.3) * cost_n[i]
                 + w.get("latency", 0.2) * lat_n[i])
        r.composite = round(100.0 * score, 2)
    for r in results:
        if r not in feasible:
            r.composite = None
    feasible.sort(key=lambda r: (-r.composite, r.ram["total_gb"]))
    return feasible


# ---------------------------------------------------------------- 附加分析


def quant_loss_table(results: list[CandidateResult]) -> list[dict]:
    """同模型不同量化的对照：量化到底买到/丢掉了什么。"""
    groups: dict[str, list[CandidateResult]] = {}
    for r in results:
        groups.setdefault(r.candidate.get("name", ""), []).append(r)
    out = []
    for name, group in groups.items():
        if len(group) < 2:
            continue
        group.sort(key=lambda r: cap.quant_bits(r.candidate.get("quant", "Q4_K_M")))
        lo, hi = group[0], group[-1]
        d_cov = (hi.coverage - lo.coverage) * 100
        d_ram = hi.ram["total_gb"] - lo.ram["total_gb"]
        d_p50 = ((hi.p50_ms - lo.p50_ms) / lo.p50_ms * 100) if lo.p50_ms else 0.0
        d_cost = ((hi.cost_usd - lo.cost_usd) / lo.cost_usd * 100) if lo.cost_usd else 0.0
        out.append({
            "name": name,
            "low_quant": {"quant": lo.candidate.get("quant"), "coverage": round(lo.coverage, 4),
                          "ram_total_gb": lo.ram["total_gb"], "p50_ms": round(lo.p50_ms, 1),
                          "cost_usd": lo.cost_usd},
            "high_quant": {"quant": hi.candidate.get("quant"), "coverage": round(hi.coverage, 4),
                           "ram_total_gb": hi.ram["total_gb"], "p50_ms": round(hi.p50_ms, 1),
                           "cost_usd": hi.cost_usd},
            "delta_coverage_pp": round(d_cov, 2),
            "delta_ram_gb": round(d_ram, 2),
            "delta_p50_pct": round(d_p50, 1),
            "delta_cost_pct": round(d_cost, 1),
            "pp_per_extra_gb": (round(d_cov / d_ram, 2) if d_ram > 1e-9 else None),
        })
    return out


def _expected(r: CandidateResult) -> float:
    return r.expected_coverage if r.expected_coverage is not None else r.coverage


def marginal_table(results: list[CandidateResult]) -> list[dict]:
    """边际收益递减：**内存—覆盖率帕累托前沿**上每多花 1 GB 买回多少覆盖率。

    为什么按内存而不是按参数量：本机真正的约束是 2.6 GB 可用内存，用户要做的是
    "多花 0.1 GB 值不值"。曲线用 ``expected_coverage``（建模期望）而不是 80 条样本
    的实现值——实现值有 ±5.6pp 的抽样台阶，会把单调的边际曲线画成锯齿。
    同内存档下覆盖率更低的候选属于「被支配」，不进曲线（见 report 的说明）。
    """
    ordered = sorted(results, key=lambda r: (r.ram["total_gb"], -_expected(r)))
    frontier: list[CandidateResult] = []
    best = -1.0
    for r in ordered:
        e = _expected(r)
        if e > best + 1e-9:
            frontier.append(r)
            best = e
    out = []
    prev = None
    for r in frontier:
        e = _expected(r)
        row = {
            "id": r.id,
            "name": r.candidate.get("name"),
            "quant": r.candidate.get("quant"),
            "params_b": round(float(r.candidate.get("params_b") or 0.0), 2),
            "ram_total_gb": r.ram["total_gb"],
            "coverage": round(r.coverage, 4),
            "expected_coverage": round(e, 4),
            "feasible": r.feasible,
            "delta_coverage_pp": None,
            "delta_ram_gb": None,
            "pp_per_gb": None,
        }
        if prev is not None:
            d_cov = (e - _expected(prev)) * 100
            d_ram = r.ram["total_gb"] - prev.ram["total_gb"]
            row["delta_coverage_pp"] = round(d_cov, 2)
            row["delta_ram_gb"] = round(d_ram, 2)
            row["pp_per_gb"] = round(d_cov / d_ram, 2) if d_ram > 1e-9 else None
        out.append(row)
        prev = r
    return out


def dominated_candidates(results: list[CandidateResult]) -> list[dict]:
    """被支配的候选：内存不更省，覆盖率也不更高。"""
    out = []
    for r in results:
        e = _expected(r)
        for other in results:
            if other.id == r.id:
                continue
            same_or_cheaper = other.ram["total_gb"] <= r.ram["total_gb"] + 1e-9
            better_cov = _expected(other) > e + 1e-9
            if same_or_cheaper and better_cov:
                out.append({"id": r.id, "name": r.candidate.get("name"),
                            "quant": r.candidate.get("quant"),
                            "ram_total_gb": r.ram["total_gb"],
                            "expected_coverage": round(e, 4),
                            "dominated_by": other.id,
                            "dominated_by_ram_gb": other.ram["total_gb"],
                            "dominated_by_coverage": round(_expected(other), 4)})
                break
    return out


def oom_table(results: list[CandidateResult], budget_gb: float) -> list[dict]:
    out = []
    for r in results:
        if r.feasible:
            continue
        out.append({
            "id": r.id,
            "name": r.candidate.get("name"),
            "quant": r.candidate.get("quant"),
            "ram_total_gb": r.ram["total_gb"],
            "over_gb": round(r.ram["total_gb"] - budget_gb, 2),
            "coverage": round(r.coverage, 4),
            "p50_ms": round(r.p50_ms, 1),
            "min_ctx_to_fit": r.min_ctx,
        })
    return out


def sensitivity(results: list[CandidateResult]) -> list[dict]:
    """换几组权重，看综合推荐会不会翻盘（稳健性证据）。"""
    out = []
    feasible = [r for r in results if r.feasible] or list(results)
    for label, w in WEIGHT_VARIANTS:
        cov_n = _minmax([r.coverage for r in feasible])
        cost_n = _minmax([r.value_cost for r in feasible])
        lat_n = _minmax([r.value_latency for r in feasible])
        scored = []
        for i, r in enumerate(feasible):
            s = (w["coverage"] * cov_n[i] + w["cost"] * cost_n[i] + w["latency"] * lat_n[i])
            scored.append((round(100 * s, 2), r.id))
        scored.sort(key=lambda x: -x[0])
        out.append({
            "weights_label": label,
            "weights": w,
            "winner": scored[0][1],
            "winner_score": scored[0][0],
            "runner_up": scored[1][1] if len(scored) > 1 else None,
            "runner_up_score": scored[1][0] if len(scored) > 1 else None,
        })
    return out


def paired_comparison(a: CandidateResult, b: CandidateResult) -> dict:
    """两个候选在**同一批任务**上的配对比较 + McNemar 精确检验。

    因为 mock 用共同随机数耦合（强模型答对的题是弱模型的超集），不一致的任务
    只朝一个方向出现；McNemar 精确检验回答「首推真的比备选强，还是 80 条样本
    抽得巧」。
    """
    bmap = {r.get("id"): bool(r.get("correct")) for r in b.rows}
    only_a = only_b = both = neither = 0
    for r in a.rows:
        ca, cb = bool(r.get("correct")), bmap.get(r.get("id"), False)
        if ca and cb:
            both += 1
        elif ca and not cb:
            only_a += 1
        elif cb and not ca:
            only_b += 1
        else:
            neither += 1
    n = only_a + only_b
    if n == 0:
        p_value = 1.0
    else:
        k = min(only_a, only_b)
        tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2 ** n)
        p_value = min(1.0, 2.0 * tail)
    return {
        "a": a.id,
        "b": b.id,
        "n_tasks": len(a.rows),
        "both_correct": both,
        "only_a_correct": only_a,
        "only_b_correct": only_b,
        "neither_correct": neither,
        "coverage_gap_pp": round((a.coverage - b.coverage) * 100, 2),
        "mcnemar_exact_p": round(p_value, 4),
        "verdict": ("差异显著 (p<0.05)" if p_value < 0.05
                    else "差异接近噪声，建议都保留、用真实流量再定"),
    }


def build_recommendation(results: list[CandidateResult], rankings: dict,
                         feasible: list[CandidateResult]) -> dict:
    """明确说：综合推荐是谁、为什么、第二名差多少、以及「如果只能选一个」。"""
    all_sorted = sorted(results, key=lambda r: -r.coverage)
    cov_leader = all_sorted[0] if all_sorted else None
    lat_leader = min(results, key=lambda r: r.p50_ms) if results else None
    cost_leader = max(results, key=lambda r: r.value_cost) if results else None
    if not feasible:
        return {"winner": None, "reason": ["本机内存下没有任何候选装得下，无法推荐"]}
    winner = feasible[0]
    runner = feasible[1] if len(feasible) > 1 else None
    why = [
        f"综合分 {winner.composite}（权重 coverage/cost/latency = "
        f"{rankings['weights']['coverage']}/{rankings['weights']['cost']}/{rankings['weights']['latency']}），"
        f"在装得下的 {len(feasible)} 个候选里排第 1。",
        f"覆盖率 {winner.coverage * 100:.1f}%（全候选第 {winner.ranks['coverage']} 名），"
        f"p50 {winner.p50_ms / 1000:.2f}s，每任务等效电费 {winner.cost_usd * 1e6:.2f} µ$。",
        f"内存占用 {winner.ram['total_gb']:.2f} GB / 预算 {rankings['budget_gb']:.2f} GB，"
        f"{winner.fit['label']}（{winner.fit['detail']}）。",
    ]
    if runner:
        why.append(
            f"第二名 {runner.candidate.get('name')} {runner.candidate.get('quant')}："
            f"综合分 {runner.composite}（差 {winner.composite - runner.composite:+.2f}），"
            f"覆盖率 {(runner.coverage - winner.coverage) * 100:+.1f}pp，"
            f"p50 {(runner.p50_ms - winner.p50_ms) / 1000:+.2f}s。"
        )
    if cov_leader is not None and cov_leader.id != winner.id:
        why.append(
            f"纯覆盖率第一是 {cov_leader.candidate.get('name')} {cov_leader.candidate.get('quant')}"
            f"（{cov_leader.coverage * 100:.1f}%），但它{('装不下：' + cov_leader.fit['detail']) if not cov_leader.feasible else '成本/延迟更高'}，"
            f"所以不进推荐。"
        )
    paired = paired_comparison(winner, runner) if runner else None
    confidence = None
    if paired:
        confidence = {
            "paired": paired,
            "note": (f"同一批 {paired['n_tasks']} 条任务上，首推独赢 "
                     f"{paired['only_a_correct']} 条、备选独赢 {paired['only_b_correct']} 条，"
                     f"McNemar 精确检验 p={paired['mcnemar_exact_p']}"),
        }
    return {
        "paired_test": paired,
        "decision_confidence": confidence,
        "winner": winner.id,
        "winner_name": winner.candidate.get("name"),
        "winner_quant": winner.candidate.get("quant"),
        "winner_score": winner.composite,
        "runner_up": runner.id if runner else None,
        "runner_up_name": runner.candidate.get("name") if runner else None,
        "runner_up_quant": runner.candidate.get("quant") if runner else None,
        "runner_up_score": runner.composite if runner else None,
        "score_gap": (round(winner.composite - runner.composite, 2) if runner else None),
        "coverage_gap_pp": (round((winner.coverage - runner.coverage) * 100, 2) if runner else None),
        "coverage_leader": ({"id": cov_leader.id, "feasible": cov_leader.feasible,
                             "coverage": round(cov_leader.coverage, 4)} if cov_leader else None),
        "latency_leader": ({"id": lat_leader.id, "p50_ms": round(lat_leader.p50_ms, 1)}
                           if lat_leader else None),
        "cost_leader": ({"id": cost_leader.id,
                         "cost_usd_per_task": cost_leader.cost_usd} if cost_leader else None),
        "why": why,
        "only_choice": winner.id,
    }
