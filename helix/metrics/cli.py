"""helix.metrics CLI.

    cd /root/444
    python3 -m helix.metrics --help
    python3 -m helix.metrics dash --gate --demo
    python3 -m helix.metrics dash --traces data/logs/traces.jsonl --gate
    python3 -m helix.metrics dash --trend 5

退出码: 0 = 看板正常产出（**无论门禁 PASS/FAIL**，避免 cron 把"业务没达标"
误当成"工具坏了"）；2 = 参数错误。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Sequence

from helix.core import DATA_DIR, TRACE_FILE, Trace

from . import report
from .aci import load_state, save_state
from .dataset import (
    DEMO_SEED_DEFAULT,
    demo_summary,
    load_traces_file,
    make_demo_traces,
)
from .gates import evaluate_gates
from .history import append_history, build_trend, history_record, load_history
from .indicators import compute_all, collect_warnings

HISTORY_FILENAME = "dashboard_history.jsonl"
ACI_FILENAME = "aci.json"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m helix.metrics",
        description=(
            "HELIX 八指标看板：自主率 / 提交错误率(+ACI) / 无效升级率 / 成本 / "
            "p50-p99 时延 / CRR / 考卷 / 周度 rho_rep"
        ),
        epilog=(
            "示例: python3 -m helix.metrics dash --gate --demo    # 无日志时自造 150 条合成轨迹\n"
            "      python3 -m helix.metrics dash --gate            # 读 data/logs/traces.jsonl\n"
            "      python3 -m helix.metrics dash --trend 5         # 看最近 5 次快照的关键指标变化"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version="helix.metrics 0.1.0")

    sub = parser.add_subparsers(dest="cmd", metavar="<子命令>")
    dash = sub.add_parser(
        "dash",
        help="生成八指标看板",
        description="生成八指标看板（可加 --gate / --json / --trend / --demo）",
    )
    dash.add_argument(
        "--traces",
        metavar="PATH",
        default=None,
        help=f"traces.jsonl 路径（默认 {TRACE_FILE}）",
    )
    dash.add_argument("--demo", action="store_true", help="无真实日志时自造 150 条合成轨迹")
    dash.add_argument(
        "--seed",
        type=int,
        default=DEMO_SEED_DEFAULT,
        help=f"--demo 的随机种子（默认 {DEMO_SEED_DEFAULT}，同种子结果可复现）",
    )
    dash.add_argument("--json", action="store_true", help="输出机器可读 JSON 快照（而非终端表）")
    dash.add_argument("--gate", action="store_true", help="对照 helix.core.GATES 输出 G1 逐条 PASS/FAIL + 总结论")
    dash.add_argument(
        "--trend",
        type=int,
        metavar="N",
        default=None,
        help="显示最近 N 次快照的关键指标变化（读 <state-dir>/dashboard_history.jsonl；N ≤ 6 最宜读）",
    )
    dash.add_argument(
        "--state-dir",
        metavar="PATH",
        default=None,
        help="ACI 状态与历史快照目录（默认 data/state；--demo 默认 data/state/demo 隔离）",
    )
    dash.add_argument("--no-history", action="store_true", help="本次不追加历史快照")
    return parser


def _resolve_state_dir(args: argparse.Namespace) -> Path:
    if args.state_dir:
        return Path(args.state_dir).expanduser()
    base = Path(DATA_DIR) / "state"
    return base / "demo" if args.demo else base


def cmd_dash(args: argparse.Namespace) -> int:
    if args.demo and args.traces:
        print("错误：--demo 与 --traces 互斥（demo 用于无日志自检）", file=sys.stderr)
        return 2
    if args.trend is not None and args.trend < 1:
        print("错误：--trend N 需要 N >= 1", file=sys.stderr)
        return 2

    state_dir = _resolve_state_dir(args)
    state_dir.mkdir(parents=True, exist_ok=True)
    aci_path = state_dir / ACI_FILENAME
    history_path = state_dir / HISTORY_FILENAME

    # ---------------- 取数据 ----------------
    demo_info: dict[str, Any] | None = None
    if args.demo:
        traces: list[Trace] = make_demo_traces(seed=args.seed)
        mode = "demo"
        load_note = f"合成轨迹 seed={args.seed}"
        source = {"mode": "demo", "seed": args.seed, "traces_path": None, "state_dir": str(state_dir)}
        demo_info = demo_summary(traces)
        demo_info["seed"] = args.seed
    else:
        path = Path(args.traces).expanduser() if args.traces else Path(TRACE_FILE)
        traces, load_note = load_traces_file(path)
        mode = "traces"
        source = {"mode": "traces", "traces_path": str(path), "seed": None, "state_dir": str(state_dir)}
        demo_info = None

    # ---------------- 计算 ----------------
    bundle = compute_all(traces)
    previous = load_state(aci_path)
    previous_alpha = previous.get("alpha")
    if not isinstance(previous_alpha, (int, float)):
        previous_alpha = None
    aci_payload = save_state(
        aci_path,
        bundle.aci,
        previous_alpha=previous_alpha,
        extra={
            "n_traces": len(traces),
            "mode": mode,
            "state_path": str(aci_path),
            "trace_source": source.get("traces_path") or "demo",
        },
    )
    aci_payload["state_path"] = str(aci_path)

    gates = evaluate_gates(bundle.metrics, len(traces), traces)
    warnings = collect_warnings(bundle.metrics)
    if mode == "demo":
        warnings.insert(
            0,
            "本快照为 --demo 合成轨迹（seed=%s）：只能验证看板管线与门禁呈现，"
            "不得当作上线依据或写进周报数字" % args.seed,
        )
    if not traces:
        warnings.insert(0, load_note)

    snapshot = report.build_snapshot(
        mode=mode,
        traces=traces,
        bundle=bundle,
        gates=gates,
        source=source,
        load_note=load_note,
        warnings=warnings,
        demo_info=demo_info,
        aci_payload=aci_payload,
        show_gate_details=bool(args.gate),
    )

    # ---------------- 历史 + 趋势 ----------------
    if not args.no_history:
        try:
            append_history(history_path, history_record(snapshot))
        except OSError as exc:  # 观测层不因写盘失败而崩
            snapshot["warnings"].append(f"历史快照写入失败（{history_path}）：{exc}")
    if args.trend is not None:
        records = load_history(history_path)
        snapshot["trend"] = build_trend(records, args.trend, history_path)

    # ---------------- 输出 ----------------
    if args.json:
        print(report.render_json(snapshot))
    else:
        print(report.render_dashboard(snapshot))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd is None:
        parser.print_help()
        return 0
    if args.cmd == "dash":
        return cmd_dash(args)
    parser.error(f"未知子命令: {args.cmd}")
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
