"""helix.runner 命令行入口。

子命令：
  ask     单条任务双跑（本地 + 云端），打印两侧结果并落 Trace
  replay  批量回放 tasks.jsonl
  ingest  导入既有 traces.jsonl（按 trace_id 去重）
  demo    零依赖生成 60 条合成轨迹（覆盖多种任务类型）

全局开关 ``--mock`` 可放在子命令前或后，让整套流程零外部依赖跑通。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from helix.core import TRACE_FILE, Task

from ._version import __version__
from .adapters import build_adapters
from .pipeline import (
    emit_trace,
    ingest_file,
    load_tasks_file,
    run_batch,
    run_task,
    write_run_summary,
)
from .synth import DEMO_COUNT, make_demo_tasks

#: demo 用的 mock 配置：本地弱、云端强，且云端有少量合成失败（演示容错）
_DEMO_LOCAL_COMPETENCE = 0.85
_DEMO_CLOUD_COMPETENCE = 0.99
_DEMO_LOCAL_FAIL_RATE = 0.0
_DEMO_CLOUD_FAIL_RATE = 0.03
#: 难度惩罚：本地小模型掉得更快，云端更稳——这样 p_L / 升级率才有梯度
_DEMO_LOCAL_PENALTY = 0.75
_DEMO_CLOUD_PENALTY = 0.38

_EPILOG = """示例:
  python3 -m helix.runner ask --text "把下面这段话总结成一句话：今天下雨了" --mock
  python3 -m helix.runner demo
  python3 -m helix.runner replay --file tasks.jsonl --mock
  python3 -m helix.runner ingest --file traces_import.jsonl
"""


# ---------------------------------------------------------------------------
# 参数解析
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--mock",
        action="store_true",
        default=argparse.SUPPRESS,
        help="使用确定性 mock 适配器（零外部依赖）",
    )
    common.add_argument(
        "--log",
        default=argparse.SUPPRESS,
        help=f"Trace 写入路径（默认 {TRACE_FILE}）",
    )
    common.add_argument(
        "--retries",
        type=int,
        default=argparse.SUPPRESS,
        help="每侧失败后的额外重试次数（默认 1）",
    )
    common.add_argument(
        "--run-dir",
        default=argparse.SUPPRESS,
        help="批量运行摘要目录（默认 helix/data/runs）",
    )
    common.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        default=argparse.SUPPRESS,
        help="只打印汇总，不逐条打印",
    )

    parser = argparse.ArgumentParser(
        prog="helix.runner",
        description=(
            "HELIX P0 双跑管线：同一任务同时送给本地模型与云端模型，"
            "两侧结果落成一条 Trace 到 traces.jsonl。"
        ),
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"HELIX runner {__version__}")
    parser.add_argument(
        "--demo",
        action="store_true",
        help=f"零依赖生成 {DEMO_COUNT} 条合成轨迹（等价于 demo 子命令）",
    )
    parser.add_argument(
        "--demo-count",
        type=int,
        default=DEMO_COUNT,
        help=f"配合 --demo 使用：轨迹条数（默认 {DEMO_COUNT}）",
    )
    parser.add_argument("--mock", action="store_true", help="全局 mock 开关（所有子命令生效）")
    parser.add_argument("--log", default=str(TRACE_FILE), help="Trace 写入路径（所有子命令生效）")

    subparsers = parser.add_subparsers(dest="cmd", metavar="{ask,replay,ingest,demo}")

    ask = subparsers.add_parser("ask", parents=[common], help="单条任务双跑")
    ask.add_argument("--text", "-t", required=True, help="任务文本")
    ask.add_argument("--gold", default=None, help="可选标准答案（用于正确性标注）")
    ask.add_argument("--session", default="cli", help="会话 id")
    ask.add_argument("--skill", default="", help="技能标签")
    ask.add_argument("--no-write", action="store_true", help="不写入 traces.jsonl")
    ask.add_argument("--json", action="store_true", dest="as_json", help="输出完整 Trace JSON")

    replay = subparsers.add_parser("replay", parents=[common], help="批量回放 tasks.jsonl")
    replay.add_argument("--file", "-f", required=True, help="任务文件（JSONL 或 JSON 数组）")
    replay.add_argument("--no-write", action="store_true", help="不写入 traces.jsonl")

    ingest = subparsers.add_parser("ingest", parents=[common], help="导入既有 traces.jsonl")
    ingest.add_argument("--file", "-f", required=True, help="待导入的 traces 文件")
    ingest.add_argument("--dry-run", action="store_true", help="只统计不写入")

    demo = subparsers.add_parser("demo", parents=[common], help=f"生成 {DEMO_COUNT} 条合成轨迹")
    demo.add_argument("--count", type=int, default=DEMO_COUNT, help=f"轨迹条数（默认 {DEMO_COUNT}）")

    return parser


def _log_path(args: argparse.Namespace) -> str:
    return str(getattr(args, "log", None) or TRACE_FILE)


def _use_mock(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "mock", False))


def _retries(args: argparse.Namespace) -> int:
    try:
        return max(0, int(getattr(args, "retries", 1)))
    except (TypeError, ValueError):
        return 1


def _quiet(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "quiet", False))


def _run_dir(args: argparse.Namespace) -> str | None:
    value = getattr(args, "run_dir", None)
    return str(value) if value else None


# ---------------------------------------------------------------------------
# 打印
# ---------------------------------------------------------------------------


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _clip(text: str, limit: int = 200) -> str:
    text = (text or "").replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "…"


def print_summary(summary: dict[str, Any], title: str = "summary") -> None:
    decisions = summary.get("decisions") or {}
    decision_line = " ".join(f"{key}={decisions.get(key, 0)}" for key in (
        "local_commit",
        "local_commit_after_retry",
        "escalate",
        "skipped",
    ))
    latency = summary.get("avg_latency_ms") or {}
    kinds = summary.get("kinds") or {}
    print(f"--- {title} ---")
    print(
        f"traces={summary.get('traces_n', 0)} "
        f"local_ok={summary.get('local_ok', 0)} "
        f"cloud_ok={summary.get('cloud_ok', 0)} "
        f"agreement={_pct(summary.get('agreement_rate'))}"
    )
    print(f"decisions: {decision_line}")
    print(
        f"accuracy: local={_pct(summary.get('local_accuracy'))} "
        f"cloud={_pct(summary.get('cloud_accuracy'))} "
        f"(graded local={summary.get('local_graded_n', 0)} "
        f"cloud={summary.get('cloud_graded_n', 0)})"
    )
    print(
        f"cost: total=${summary.get('cost_total_usd', 0.0):.6f} "
        f"local=${summary.get('cost_local_usd', 0.0):.6f} "
        f"cloud=${summary.get('cost_cloud_usd', 0.0):.6f}"
    )
    print(
        f"latency(avg): local={latency.get('local', 0.0):.0f}ms "
        f"cloud={latency.get('cloud', 0.0):.0f}ms"
    )
    if kinds:
        print("kinds: " + " ".join(f"{k}={v}" for k, v in sorted(kinds.items())))


def _print_side(label: str, side: Any) -> None:
    status = "ok" if side.ok else f"FAIL({_clip(side.error, 120)})"
    print(
        f"[{label:<5s}] model={side.model or '-'} latency={side.latency_ms:.0f}ms "
        f"tokens={side.tokens_in}/{side.tokens_out} cost=${side.cost_usd:.6f} {status}"
    )
    if side.answer:
        print(f"        answer: {_clip(side.answer, 200)}")


# ---------------------------------------------------------------------------
# 子命令实现
# ---------------------------------------------------------------------------


def cmd_ask(args: argparse.Namespace) -> int:
    local, cloud = build_adapters(mock=_use_mock(args))
    task = Task(
        text=args.text,
        session_id=args.session,
        source="cli",
        skill=args.skill,
    )
    trace = run_task(task, local, cloud, retries=_retries(args), gold=args.gold, run_id="ask")
    log_path = None if args.no_write else _log_path(args)
    if log_path:
        emit_trace(trace, log_path)

    if args.as_json:
        print(json.dumps(trace.to_dict(), ensure_ascii=False, indent=2))
        return 0

    print(f"[decision] {trace.decision}")
    _print_side("local", trace.local)
    _print_side("cloud", trace.cloud)
    cert = trace.cert or {}
    print(f"[cert] consistency={cert.get('consistency')} passed={cert.get('passed')}")
    outcome = trace.outcome or {}
    print(
        f"[outcome] local_correct={outcome.get('local_correct')} "
        f"cloud_correct={outcome.get('cloud_correct')} "
        f"accepted={outcome.get('accepted')}"
    )
    if log_path:
        print(f"[trace] {trace.trace_id} -> {log_path}")
    else:
        print(f"[trace] {trace.trace_id}（未写入）")

    if not trace.local.ok and not trace.cloud.ok:
        print("[error] 两侧均失败：请检查本地服务 / HELIX_CLOUD_KEY，或用 --mock 跑通流程", file=sys.stderr)
        return 1
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    try:
        tasks, input_errors = load_tasks_file(args.file)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[replay] {exc}", file=sys.stderr)
        return 2

    if input_errors:
        print(f"[replay] 跳过 {len(input_errors)} 条坏输入（前 5 条）:", file=sys.stderr)
        for err in input_errors[:5]:
            print(f"  line {err.get('line')}: {err.get('error')}", file=sys.stderr)
    if not tasks:
        print("[replay] 没有可执行任务", file=sys.stderr)
        return 1

    local, cloud = build_adapters(mock=_use_mock(args))
    write = not args.no_write

    def progress(index: int, total: int, trace: Any) -> None:
        if _quiet(args):
            return
        local_flag = "ok" if trace.local.ok else "FAIL"
        cloud_flag = "ok" if trace.cloud.ok else "FAIL"
        print(
            f"[{index:>3}/{total}] {trace.decision:<24s} "
            f"local={local_flag:<4s} cloud={cloud_flag:<4s} {trace.trace_id}"
        )

    result = run_batch(
        tasks,
        local,
        cloud,
        retries=_retries(args),
        log_path=None if not write else _log_path(args),
        write=write,
        progress=progress,
    )
    run_summary_path = write_run_summary(result, run_dir=_run_dir(args))
    print_summary(result.summary, title="replay")
    if input_errors:
        print(f"input_errors={len(input_errors)}")
    if write:
        print(f"traces -> {_log_path(args)}")
    print(f"run summary -> {run_summary_path}")

    if result.summary.get("local_ok", 0) == 0 and result.summary.get("cloud_ok", 0) == 0:
        print("[error] 整批两侧全部失败：请检查服务配置，或用 --mock", file=sys.stderr)
        return 1
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    try:
        counts = ingest_file(
            args.file,
            log_path=_log_path(args),
            dry_run=bool(args.dry_run),
        )
    except FileNotFoundError as exc:
        print(f"[ingest] {exc}", file=sys.stderr)
        return 2

    print(f"file={counts['file']}")
    print(f"target={counts['target']}")
    print(
        f"lines={counts['lines']} imported={counts['imported']} "
        f"duplicates={counts['duplicates']} invalid={counts['invalid']}"
        + (" (dry-run)" if counts["dry_run"] else "")
    )
    for err in counts["errors"]:
        print(f"  line {err.get('line')}: {err.get('error')}", file=sys.stderr)
    return 0


def cmd_demo(args: argparse.Namespace, count: int | None = None) -> int:
    total = int(count if count is not None else getattr(args, "count", DEMO_COUNT))
    if total <= 0:
        print("[demo] --count 必须为正整数", file=sys.stderr)
        return 2

    tasks = make_demo_tasks(total)
    local, cloud = build_adapters(
        mock=True,
        local_competence=_DEMO_LOCAL_COMPETENCE,
        cloud_competence=_DEMO_CLOUD_COMPETENCE,
        local_fail_rate=_DEMO_LOCAL_FAIL_RATE,
        cloud_fail_rate=_DEMO_CLOUD_FAIL_RATE,
        local_difficulty_penalty=_DEMO_LOCAL_PENALTY,
        cloud_difficulty_penalty=_DEMO_CLOUD_PENALTY,
    )
    log_path = _log_path(args)

    def progress(index: int, total_n: int, trace: Any) -> None:
        if _quiet(args):
            return
        local_flag = "ok" if trace.local.ok else "FAIL"
        cloud_flag = "ok" if trace.cloud.ok else "FAIL"
        kind = (trace.task.meta or {}).get("kind", "-")
        print(
            f"[demo {index:>3}/{total_n}] {trace.decision:<24s} kind={kind:<9s} "
            f"local={local_flag:<4s} cloud={cloud_flag:<4s}"
        )

    result = run_batch(
        tasks,
        local,
        cloud,
        retries=0,
        log_path=log_path,
        write=True,
        progress=progress,
    )
    run_summary_path = write_run_summary(result, run_dir=_run_dir(args))
    print_summary(result.summary, title="demo")
    print(f"[demo] 合成轨迹 {len(result.traces)} 条 -> {log_path}")
    print(f"[demo] run summary -> {run_summary_path}")
    return 0


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd is None:
        if args.demo:
            return cmd_demo(args, count=args.demo_count)
        parser.print_help()
        return 0

    if args.cmd == "ask":
        return cmd_ask(args)
    if args.cmd == "replay":
        return cmd_replay(args)
    if args.cmd == "ingest":
        return cmd_ingest(args)
    if args.cmd == "demo":
        return cmd_demo(args)
    parser.print_help()
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
