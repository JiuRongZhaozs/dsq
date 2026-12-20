#!/usr/bin/env python3
"""离线仿真：在已记录的双跑轨迹上比较多种路由策略。

为什么必须仿真而不是直接上线：双跑轨迹里**每条任务都有本地和云端两份结果**，
所以任何策略的"如果当时走 X"都能精确重放，零风险、零额外成本。
这是 P0 建立影子模式的全部意义。

指标口径（与 metrics 模块一致，不另立一套）：
  * 有效自主率 = 本地作答 且 端到端 ≤ 该技能预算 / 全部任务
  * 错误率     = 进了"提交"动作但答错 / 已提交
  * 成本       = 只有走云端的任务花钱

用法:
  python3 -m helix.tools.simulate_router --traces helix/data/logs/traces_bench.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.core import (  # noqa: E402
    T_LOCAL_MS,
    Trace,
    budget_for,
    load_traces,
    route,
)
from helix.metrics.indicators import e2e_ms_of  # noqa: E402


def _acc(traces, side: str) -> float | None:
    vals = [t.outcome.get(f"{side}_correct") for t in traces
            if t.outcome.get(f"{side}_correct") is not None]
    return sum(vals) / len(vals) if vals else None


def _lat(traces, side: str) -> float | None:
    vals = sorted(getattr(t, side).latency_ms for t in traces if getattr(t, side).latency_ms > 0)
    return vals[len(vals) // 2] if vals else None


def load_judge(path: str = "helix/data/judge/freeform.jsonl") -> dict[tuple[str, str], bool]:
    """读取自由文本语义判分，返回 {(task_id, side): 是否正确}。"""
    out: dict[tuple[str, str], bool] = {}
    fp = Path(path)
    if not fp.exists():
        return out
    for line in fp.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        v = d.get("verdict")
        if v in ("PASS", "FAIL"):
            out[(d["task_id"], d["side"])] = (v == "PASS")
    return out


def patch_outcomes(traces: list[Trace], judge: dict[tuple[str, str], bool]) -> int:
    """用语义判分覆盖精确匹配得到的正确性标签。返回覆盖条数。"""
    n = 0
    for t in traces:
        for side in ("local", "cloud"):
            k = (t.task.task_id, side)
            if k in judge:
                t.outcome[f"{side}_correct"] = judge[k]
                n += 1
    return n


def calibrate(traces: list[Trace]) -> dict[str, dict]:
    """从轨迹里标定每个技能的 本地/云端 准确率与延迟。"""
    by: dict[str, list[Trace]] = defaultdict(list)
    for t in traces:
        by[(t.task.skill or "unknown").lower()].append(t)
    out = {}
    for sk, ts in by.items():
        out[sk] = {
            "n": len(ts),
            "local_acc": _acc(ts, "local"),
            "cloud_acc": _acc(ts, "cloud"),
            "local_p50": _lat(ts, "local"),
            "cloud_p50": _lat(ts, "cloud"),
            "budget_ms": budget_for(sk),
        }
    return out


def evaluate(traces: list[Trace], decider) -> dict:
    n = len(traces)
    effective = 0
    local_runs = 0
    committed = 0
    wrong = 0
    cost = 0.0
    per_skill: dict[str, dict] = defaultdict(lambda: {"n": 0, "local": 0, "effective": 0})

    for t in traces:
        target = decider(t)
        sk = (t.task.skill or "unknown").lower()
        per_skill[sk]["n"] += 1
        if target == "local":
            local_runs += 1
            per_skill[sk]["local"] += 1
            e = e2e_ms_of(t)
            # 本地作答：只要在预算内就算"有效自主"（证书未接入时的上界）
            if e is not None and e <= budget_for(sk):
                effective += 1
                per_skill[sk]["effective"] += 1
            correct = t.outcome.get("local_correct")
            # 仿真里把"本地作答"当作"提交"（路由层，不叠证书层）
            if correct is not None:
                committed += 1
                if not correct:
                    wrong += 1
        else:
            cost += float(t.cloud.cost_usd or 0.0)

    return {
        "n": n,
        "effective_autonomy": effective / n if n else None,
        "local_share": local_runs / n if n else None,
        "error_rate": (wrong / committed) if committed else None,
        "committed": committed,
        "cost_total": cost,
        "cost_per_task": cost / n if n else None,
        "by_skill": {k: dict(v) for k, v in per_skill.items()},
    }


POLICIES = {
    "全云端": lambda t: "cloud",
    "全本地": lambda t: "local",
    "仅在预算内": lambda t: "local" if (e := e2e_ms_of(t)) is not None and e <= budget_for(
        (t.task.skill or "").lower()) else "cloud",
    "本地准确率不低于云端": None,   # 下面用标定表构造
    "路由器(查表)": lambda t: route(t.task).target,
    # 上界对照：假设证书完美（只提交本地确实答对且在预算内的），
    # 给出"路由+证书"组合能达到的自主率天花板与零错误。
    "路由器+完美证书": lambda t: (
        "local" if (route(t.task).target == "local"
                    and t.outcome.get("local_correct") is True
                    and (e := e2e_ms_of(t)) is not None
                    and e <= budget_for((t.task.skill or "").lower()))
        else "cloud"),
}


def main() -> int:
    ap = argparse.ArgumentParser(description="路由策略离线仿真")
    ap.add_argument("--traces", default="helix/data/logs/traces_bench.jsonl")
    ap.add_argument("--margin", type=float, default=0.05,
                    help="允许本地比云端准确率低多少（默认 5pp）")
    args = ap.parse_args()

    traces = load_traces(args.traces)
    if not traces:
        raise SystemExit(f"无轨迹: {args.traces}")
    print(f"轨迹 {len(traces)} 条\n")

    judged = load_judge()
    n_patched = patch_outcomes(traces, judged)
    if n_patched:
        print(f"已用语义判分覆盖 {n_patched} 个正确性标签（自由文本）\n")
    cal = calibrate(traces)
    print("=== 标定（每技能的本地/云端实测）===")
    print(f"{'技能':10s} {'n':>4} {'本地acc':>8} {'云端acc':>8} {'本地p50':>9} {'云端p50':>9} {'预算':>7}")
    for sk, c in sorted(cal.items()):
        la = f"{c['local_acc']:.0%}" if c["local_acc"] is not None else "n/a"
        ca = f"{c['cloud_acc']:.0%}" if c["cloud_acc"] is not None else "n/a"
        lp = f"{c['local_p50']:.0f}ms" if c["local_p50"] else "n/a"
        cp = f"{c['cloud_p50']:.0f}ms" if c["cloud_p50"] else "n/a"
        print(f"{sk:10s} {c['n']:>4} {la:>8} {ca:>8} {lp:>9} {cp:>9} {c['budget_ms']:>6.0f}ms")

    def better_enough(t: Trace) -> str:
        sk = (t.task.skill or "unknown").lower()
        c = cal.get(sk, {})
        la, ca = c.get("local_acc"), c.get("cloud_acc")
        e = e2e_ms_of(t)
        in_budget = e is not None and e <= budget_for(sk)
        if la is None or ca is None:
            return "local" if in_budget else "cloud"
        return "local" if (in_budget and la >= ca - args.margin) else "cloud"

    policies = dict(POLICIES)
    policies["本地准确率不低于云端"] = better_enough

    print(f"\n=== 策略仿真（margin={args.margin:.0%}）===")
    print(f"{'策略':22s} {'有效自主率':>10} {'本地占比':>9} {'错误率':>7} {'成本/任务':>10}")
    rows = []
    for name, fn in policies.items():
        r = evaluate(traces, fn)
        ea = f"{r['effective_autonomy']:.1%}" if r["effective_autonomy"] is not None else "n/a"
        ls = f"{r['local_share']:.1%}" if r["local_share"] is not None else "n/a"
        er = f"{r['error_rate']:.1%}" if r["error_rate"] is not None else "n/a"
        cp = f"${r['cost_per_task']:.6f}" if r["cost_per_task"] is not None else "n/a"
        print(f"{name:22s} {ea:>10} {ls:>9} {er:>7} {cp:>10}")
        rows.append((name, r))

    print("\n=== 推荐策略的分技能明细 ===")
    best_name, best = max(rows, key=lambda x: (x[1]["effective_autonomy"] or 0))
    print(f"最优有效自主率：{best_name}")
    print(f"{'技能':10s} {'n':>4} {'走本地':>6} {'有效自主':>8}")
    for sk, v in sorted(best["by_skill"].items()):
        print(f"{sk:10s} {v['n']:>4} {v['local']:>6} {v['effective']:>8}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
