"""`python3 -m helix.demo` 的命令行入口。"""

from __future__ import annotations

import argparse
import json
import sys

from .examples import BUILTIN_EXAMPLES
from .pipeline import DemoInputError, run_demo
from .replay import load_replay
from .report import render


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python3 -m helix.demo",
        description="HELIX 三级管线演示：确定性工件 → 云端/本地。"
                    "零网络、零模型依赖，用固化工件与历史轨迹即可跑通。",
        epilog="示例: python3 -m helix.demo\n"
               "      python3 -m helix.demo --json\n"
               "      python3 -m helix.demo --replay helix/data/raw/classify_extra.jsonl",
    )
    p.add_argument("--json", action="store_true",
                   help="只输出机器可读 JSON（结果含逐条记录、汇总、参照系）")
    p.add_argument("--replay", metavar="PATH", default=None,
                   help="重放 JSONL 真实样本（每行需含 text，可选 gold/skill/recorded）")
    p.add_argument("--limit", type=int, default=None,
                   help="只跑前 N 条（默认全部）")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        if args.replay:
            examples, warnings, skipped = load_replay(args.replay)
            mode, input_path = "replay", args.replay
        else:
            examples, warnings, skipped = list(BUILTIN_EXAMPLES), [], 0
            mode, input_path = "builtin", None

        if args.limit is not None:
            if args.limit <= 0:
                raise DemoInputError(f"--limit 必须是正整数，收到 {args.limit}")
            examples = examples[:args.limit]

        if not examples:
            raise DemoInputError("没有可运行的样本")

        doc = run_demo(
            examples,
            mode=mode,
            input_path=input_path,
            warnings=warnings,
            skipped=skipped,
        )
    except DemoInputError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"[error] 工件缺失：{exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    else:
        print(render(doc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
