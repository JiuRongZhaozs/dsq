"""helix.analyze CLI.

    python3 -m helix.analyze report [--traces PATH] [--out DIR] [--tau X]
                                    [--topk K] [--verifier-cost-frac F] [--no-mirror]
    python3 -m helix.analyze demo   [--n 200] [--seed N]

只写 data/reports/（p0.md + p0.json），不改任何共享内核。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from helix.core import REPORTS_DIR, TRACE_FILE, ensure_dirs

from .demo import DEMO_N, DEMO_PATH, generate_demo_traces, write_traces
from .inputs import load_input
from .numbers import TAU_GRID, analyze_traces
from .report import TIER_LABEL, write_reports


def _ratio(cost: dict) -> str:
    r = cost.get("ratio") or {}
    if not r:
        return "不可判定"
    return f"{r['c_L']:.4f}:1:{r['c_v']:.4f}"


def _summary(res: dict, written: list[Path]) -> str:
    five = res["five_numbers"]
    rho = res["rho_rep"]
    src = res["source"]
    kind_txt = ("双跑日志（有 model 输出）" if src.get("has_model_output")
                else "任务清单（无 model 输出：p_L/κ/H_s/成本比 N/A）")
    lines = [
        f"输入: n={src['n_traces']} 条，mode={src['mode']}，类型={src.get('input_kind')} "
        f"→ {kind_txt}",
        f"1) rho_rep = {five['rho_rep']:.4f}  (tau={res['config']['tau']}, "
        f"top{rho['top_k']} 簇, 共 {rho['n_clusters']} 簇)",
        "   tau 敏感性: " + "  ".join(
            f"{s['tau']:.1f}->{s['rho']:.3f}" for s in rho["sensitivity"]),
        ("2) H_s: N/A（无 model 输出）；任务侧 H_s_task 最低 "
         + (f"{five['h_s_task_min']:.3f}" if five.get("h_s_task_min") is not None
            else "N/A（无重复簇）") if five.get("h_s_min") is None else
         f"2) H_s: 最低 {five['h_s_min']:.3f} (H0={res['config']['H0']}), "
         f"可训簇 {five['h_s_trainable']} 个 (N_MIN={res['config']['N_MIN']})"),
        ("3) kappa = N/A（无本地/云端答案对，无法算符号压缩保真）"
         if five['kappa'] is None else
         f"3) kappa = {five['kappa']}  (门禁 {res['config']['KAPPA_MIN']}, "
         f"{'通过' if res['kappa']['gate_pass'] else '不通过'})"),
        ("4) p_L = N/A（无 model 输出与标注）" if five['p_L'] is None else
         f"4) p_L = {five['p_L']}  (弱标注 {res['p_L'].get('weak_share')}, "
         f"有标注 {res['p_L'].get('n_labeled')}/{res['source']['n_traces']})"),
        ("5) 成本比 = N/A（无 token/cost 数据）" if not res['cost'].get('c_A') else
         f"5) 成本比 c_L:c_A:c_v = {_ratio(res['cost'])}  "
         f"a={res['cost'].get('a')} vs a*={res['cost'].get('threshold_a')} "
         f"-> {'划算' if res['cost'].get('worthwhile') else '不划算/不可判定'}"),
        f"分档: {TIER_LABEL.get(res['tier']['code'], res['tier']['code'])}",
        f"  {res['tier']['headline']}",
    ]
    for w in res["warnings"]:
        lines.append(f"  ! {w}")
    lines.append("产物:")
    for p in written:
        lines.append(f"  - {p}")
    return "\n".join(lines)


def _run_report(args: argparse.Namespace) -> int:
    ensure_dirs()
    # --tasks 是 --traces 的语义别名：两者都接受"双跑日志"或"纯任务清单"，
    # 逐行自动识别（见 helix.analyze.inputs）。
    path = Path(args.tasks if getattr(args, "tasks", None) else args.traces)
    if not path.exists():
        print(f"[warn] 输入文件不存在: {path}", file=sys.stderr)
        print("[warn] 先跑 helix.runner 采集，或用 `python3 -m helix.analyze demo` 验证管线。",
              file=sys.stderr)
    loaded = load_input(path, args.input_format) if path.exists() else None
    traces = loaded.traces if loaded else []
    res = analyze_traces(
        traces,
        source_path=str(path),
        tau=args.tau,
        top_k=args.topk,
        tau_grid=TAU_GRID,
        verifier_cost_frac=args.verifier_cost_frac,
        mode="real",
        input_kind=(loaded.analysis_kind if loaded else "empty"),
    )
    if loaded and loaded.n_skipped:
        print(f"[warn] 跳过 {loaded.n_skipped}/{loaded.n_lines} 行坏数据", file=sys.stderr)
    written = write_reports(res, args.out, mirror=not args.no_mirror)
    print(_summary(res, written))
    if not traces:
        print("[warn] 没有可用任务：报告已生成但所有数字为空。", file=sys.stderr)
        return 2
    return 0


def _run_demo(args: argparse.Namespace) -> int:
    ensure_dirs()
    traces = generate_demo_traces(n=args.n, seed=args.seed)
    p = write_traces(traces, DEMO_PATH)
    res = analyze_traces(
        traces,
        source_path=str(p),
        tau=args.tau,
        top_k=args.topk,
        tau_grid=TAU_GRID,
        verifier_cost_frac=args.verifier_cost_frac,
        mode="synthetic",
    )
    written = write_reports(res, args.out, mirror=not args.no_mirror)
    print(f"[demo] 生成 {len(traces)} 条合成轨迹 -> {p}")
    print(_summary(res, written))
    print("\n注意: demo 数据是合成的，五个数字只验证管线与口径，不能作为方案决策依据。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python3 -m helix.analyze",
        description="HELIX P0：从 data/logs/traces.jsonl 算五个决定性数字 "
                    "(ρ_rep / H_s / κ / p_L / 成本比)，输出 A/B/C 分档报告。",
        epilog="示例: python3 -m helix.analyze demo   或   "
               "python3 -m helix.analyze report --traces data/logs/traces.jsonl",
    )
    sub = p.add_subparsers(dest="cmd", metavar="{report,demo}")

    r = sub.add_parser("report", help="从 traces.jsonl 出报告（data/reports/p0.md + p0.json）")
    r.add_argument("--traces", default=str(TRACE_FILE),
                   help=f"输入路径（默认双跑日志 {TRACE_FILE}；"
                        "也可传纯任务清单，逐行自动识别）")
    r.add_argument("--tasks", default=None,
                   help="纯任务清单路径（如 helix/data/raw/tasks_real.jsonl）；"
                        "等价于 --traces，只是语义更明确")
    r.add_argument("--input-format", choices=("auto", "trace", "tasks"), default="auto",
                   help="强制输入格式（默认 auto 逐行识别）")
    r.add_argument("--out", default=str(REPORTS_DIR),
                   help=f"报告输出目录（默认 {REPORTS_DIR}）")
    r.add_argument("--tau", type=float, default=0.80,
                   help="聚类阈值 tau（默认 0.80，仍会算 0.6/0.7/0.8/0.9 敏感性）")
    r.add_argument("--topk", type=int, default=5, help="ρ_rep 取前 k 个簇（默认 5）")
    r.add_argument("--verifier-cost-frac", type=float, default=0.0,
                   help="验证器成本按云端单价的百分比折算（默认 0）")
    r.add_argument("--no-mirror", action="store_true",
                   help="不写 workspace/data/reports 镜像副本")
    r.set_defaults(func=_run_report)

    d = sub.add_parser("demo", help="自造 200 条合成轨迹跑完整流程（无日志时验证管线）")
    d.add_argument("--n", type=int, default=DEMO_N, help=f"合成轨迹条数（默认 {DEMO_N}）")
    d.add_argument("--seed", type=int, default=20241219, help="随机种子（默认 20241219）")
    d.add_argument("--out", default=str(REPORTS_DIR), help=f"报告输出目录（默认 {REPORTS_DIR}）")
    d.add_argument("--tau", type=float, default=0.80, help="聚类阈值 tau（默认 0.80）")
    d.add_argument("--topk", type=int, default=5, help="ρ_rep 取前 k 个簇（默认 5）")
    d.add_argument("--verifier-cost-frac", type=float, default=0.0,
                   help="验证器成本按云端单价的百分比折算（默认 0）")
    d.add_argument("--no-mirror", action="store_true",
                   help="不写 workspace/data/reports 镜像副本")
    d.set_defaults(func=_run_demo)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "cmd", None):
        parser.print_help()
        return 0
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
