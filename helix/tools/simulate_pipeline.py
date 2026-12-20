#!/usr/bin/env python3
"""三级管线仿真：确定性前置层 → 本地模型 → 云端。

这是把 20 余轮成果拼起来看整体的一步。三级的分工是：

  ① 确定性工件（µs，$0，精确 95%，覆盖 38%）
  ② 本地 1.5B 模型（1.1s，$0，准确 57–71%）
  ③ 云端（2.5s，$0.0002，准确 99%）

关键问题不是"哪一级最好"，而是**每一级该吃掉哪一段流量**。

用法:
  python3 -m helix.tools.simulate_pipeline
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.artifacts import DeterministicLayer  # noqa: E402
from helix.core import budget_for, load_traces, route  # noqa: E402
from helix.metrics.indicators import e2e_ms_of  # noqa: E402

TRACES = "helix/data/logs/traces_bench.jsonl"

TIER_LATENCY_MS = {"deterministic": 0.05, "local": None, "cloud": None}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--traces", default=TRACES)
    ap.add_argument("--mode", default="strict")
    args = ap.parse_args()

    layer = DeterministicLayer.from_paths(mode=args.mode)
    traces = [t for t in load_traces(args.traces)
              if (t.task.skill or "") == "classify" and t.task.meta.get("gold")]
    if not traces:
        raise SystemExit("没有 classify 轨迹")

    tier = Counter()
    correct = Counter()
    cloud_calls = 0
    cost = 0.0
    lat_sum = 0.0
    detailed = []

    for t in traces:
        body = t.task.meta.get("body") or t.task.text
        gold = t.task.meta.get("gold", "")
        res = layer.resolve(body)

        if res.hit:
            tier["deterministic"] += 1
            if res.label == gold:
                correct["deterministic"] += 1
            lat_sum += TIER_LATENCY_MS["deterministic"]
            detailed.append(("deterministic", res.label == gold, res.label))
            continue

        # 落回现有路由器
        dec = route(t.task)
        if dec.target == "local" and t.local.ok:
            tier["local"] += 1
            ok = t.outcome.get("local_correct")
            if ok:
                correct["local"] += 1
            lat_sum += t.local.latency_ms
            detailed.append(("local", bool(ok), t.local.answer))
        else:
            tier["cloud"] += 1
            cloud_calls += 1
            cost += float(t.cloud.cost_usd or 0.0)
            ok = t.outcome.get("cloud_correct")
            if ok:
                correct["cloud"] += 1
            lat_sum += t.cloud.latency_ms
            detailed.append(("cloud", bool(ok), t.cloud.answer))

    n = len(traces)
    print(f"classify 轨迹 {n} 条，集成模式 = {args.mode}\n")
    print(f"{'层':16s} {'流量':>5} {'占比':>6} {'正确':>5} {'该层精确率':>10}")
    for name in ("deterministic", "local", "cloud"):
        c = tier[name]
        if not c:
            continue
        print(f"{name:16s} {c:>5} {c/n:>5.0%} {correct[name]:>5} "
              f"{correct[name]/c:>9.1%}")

    total_ok = sum(correct.values())
    print(f"\n端到端：{total_ok}/{n} 正确 = {total_ok/n:.1%}")
    print(f"云端调用：{cloud_calls}/{n} = {cloud_calls/n:.0%}（省下 {1-cloud_calls/n:.0%}）")
    print(f"云端成本：${cost:.6f}（均摊 ${cost/n:.8f}/条）")
    print(f"平均延迟：{lat_sum/n:.0f} ms")

    # 对照：全走云端
    all_cloud_ok = sum(1 for t in traces if t.outcome.get("cloud_correct"))
    all_cloud_cost = sum(float(t.cloud.cost_usd or 0.0) for t in traces)
    all_cloud_lat = sum(t.cloud.latency_ms for t in traces)
    print(f"\n对照·全走云端：{all_cloud_ok}/{n} 正确 = {all_cloud_ok/n:.1%}，"
          f"成本 ${all_cloud_cost:.6f}，平均延迟 {all_cloud_lat/n:.0f} ms")

    print("\n=== 结论 ===")
    print(f"  确定性层吃下 {tier['deterministic']/n:.0%} 的流量，精确率 "
          f"{(correct['deterministic']/tier['deterministic'] if tier['deterministic'] else 0):.1%}")
    print(f"  云端调用减少 {1-cloud_calls/n:.0%}，延迟降低 "
          f"{(all_cloud_lat/n - lat_sum/n):.0f} ms/条，正确率变化 "
          f"{total_ok/n - all_cloud_ok/n:+.1%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
