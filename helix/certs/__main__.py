"""CLI：`python3 -m helix.certs <check|selftest|demo> ...`

契约要求入口统一：``cd /root/444 && python3 -m helix.certs --help`` 必须可用。

子命令：
  check     对一条答案发证（可给 schema / assert / samples）
  selftest  跑内置用例（通过/失败/畸形/攻击四类），全绿才算完成
  demo      零依赖演示（不需要模型：用固定答案展示四类结论）

check 的退出码默认 0（便于流水线里"只取证书不中断"）；加 ``--strict-exit``
则 passed=False 时退出 1（门禁语义）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from helix.core import DATA_DIR

from .engine import Engine
from .jsonutil import canonical_json_text
from .risk import ROLE_PRESETS
from .selftest import run as run_selftest

#: 与 CONTRACT.md 的模块输出目录一致（只在用户显式 --save 时写入）。
DEFAULT_SAVE_DIR = DATA_DIR / "certs"


def _read_file(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _load_schema(value: str) -> dict[str, Any]:
    """--schema 支持两种形态：内联 JSON 或文件路径。"""
    if not value:
        raise ValueError("--schema 不能为空")
    candidate = Path(value)
    raw = None
    if "\n" not in value and "{" not in value and len(value) < 4096 and candidate.is_file():
        raw = _read_file(value)
    else:
        raw = value
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"--schema 不是合法 JSON：{exc}") from None
    if not isinstance(parsed, dict):
        raise ValueError("--schema 必须解析成 JSON 对象")
    return parsed


def _parse_weights(spec: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(f"--weights 片段缺少 '='：{part!r}")
        key, value = part.split("=", 1)
        out[key.strip()] = float(value.strip())
    return out


def _parse_samples(args: argparse.Namespace) -> list[str] | None:
    """组装样本：

    * --sample TEXT 可重复，每个是一条样本；
    * --samples 支持 "N"（把 --answer/--sample 池里前 N 条拿来用）或
      "a|||b|||c"（按 ||| / ;;; 分隔的多条样本）。
    """
    pool: list[str] = list(args.sample_list or [])
    spec = args.samples
    if spec is None:
        return pool or None
    if not pool:
        base = args.answer or ""
        for sep in ("|||", ";;;"):
            if sep in base:
                pool = [part.strip() for part in base.split(sep) if part.strip()]
                break
        else:
            pool = [line.strip() for line in base.splitlines() if line.strip()] or (
                [base] if base else [])
    stripped = spec.strip()
    if stripped.isdigit():
        count = int(stripped)
        if count < 2:
            raise ValueError("--samples N 的 N 必须 >= 2")
        if len(pool) < count:
            print(f"提示: --samples {count} 但只提供了 {len(pool)} 条样本，"
                  f"按 {len(pool)} 条处理（用 --sample 或 ||| 分隔补充）", file=sys.stderr)
        return pool[:count]
    for sep in ("|||", ";;;"):
        if sep in spec:
            items = [part.strip() for part in spec.split(sep) if part.strip()]
            if items:
                return items
    return [spec]


def _print_cert(cert: dict[str, Any], *, verbose: bool = False,
                detail: dict[str, Any] | None = None) -> None:
    print("证书（Trace.cert 兼容）:")
    print(f"  passed      : {cert.get('passed')}")
    print(f"  score       : {cert.get('score')}")
    print(f"  schema      : {cert.get('schema')}")
    print(f"  assert      : {cert.get('assert')}")
    print(f"  consistency : {cert.get('consistency')}")
    print(f"  entropy     : {cert.get('entropy')}")
    notes = cert.get("notes") or []
    print(f"  notes ({len(notes)}):")
    for note in notes:
        print(f"    - {note}")
    if verbose and detail:
        print("\n检查器细节:")
        for name, item in (detail.get("checkers") or {}).items():
            print(f"  [{name}] ok={item.get('ok')} score={item.get('score')}")
            for note in item.get("notes") or []:
                print(f"    - {note}")
        agg = detail.get("aggregate") or {}
        print(f"\n聚合: score={agg.get('score')} coverage={agg.get('coverage')} "
              f"threshold={agg.get('threshold')} 适用={agg.get('applicable')}")
        print(f"配置: role={detail.get('role')} weights={(detail.get('config') or {}).get('weights')}")


def _save(cert: dict[str, Any], detail: dict[str, Any], target: str) -> Path:
    path = Path(target) if target else DEFAULT_SAVE_DIR / f"cert-{int(time.time() * 1000)}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"cert": cert, "detail": detail}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)
    return path


def cmd_check(args: argparse.Namespace) -> int:
    try:
        schema = _load_schema(args.schema) if args.schema else None
        weights = _parse_weights(args.weights) if args.weights else None
        samples = _parse_samples(args)
        engine = Engine(role=args.role, weights=weights)
    except ValueError as exc:
        print(f"参数错误: {exc}", file=sys.stderr)
        return 2

    text = args.text or ""
    answer = args.answer or ""
    if args.answer_file:
        try:
            answer = _read_file(args.answer_file)
        except OSError as exc:
            print(f"参数错误: 读取 --answer-file 失败: {exc}", file=sys.stderr)
            return 2

    cert, detail = engine.check_detailed(
        text=text, answer=answer, samples=samples, schema=schema,
        assertions=args.assertions)

    if args.json:
        if args.verbose:
            print(json.dumps({"cert": cert, "detail": detail}, ensure_ascii=False,
                             indent=2, default=str))
        else:
            print(json.dumps(cert, ensure_ascii=False, indent=2))
    else:
        print(f"答案: {canonical_json_text(answer, max_chars=200)}")
        _print_cert(cert, verbose=args.verbose, detail=detail)

    if args.save is not None:
        path = _save(cert, detail, args.save)
        print(f"证书已保存: {path}")

    if args.strict_exit and not cert.get("passed"):
        return 1
    return 0


def cmd_selftest(args: argparse.Namespace) -> int:
    return run_selftest(filt=args.filter, quiet=args.quiet)


DEMO_CASES: list[dict[str, Any]] = [
    {
        "name": "结构契约通过（schema）",
        "text": "取款金额是多少？",
        "answer": '{"amount": 100}',
        "schema": {"type": "object", "required": ["amount"],
                   "properties": {"amount": {"type": "integer", "minimum": 1}}},
        "assertions": ["x.amount > 0"],
        "samples": None,
    },
    {
        "name": "缺少必需字段（schema 不过）",
        "text": "取款金额是多少？",
        "answer": '{"value": 1}',
        "schema": {"type": "object", "required": ["amount"]},
        "assertions": None,
        "samples": None,
    },
    {
        "name": "越权断言被安全拒绝（assert 拒绝）",
        "text": "危险表达式",
        "answer": '{"amount": 100}',
        "schema": None,
        "assertions": ["__import__('os').system('id')"],
        "samples": None,
    },
    {
        "name": "三条样本一致（consistency + entropy）",
        "text": "三次采样是否稳定",
        "answer": '{"amount": 100}',
        "schema": None,
        "assertions": None,
        "samples": ['{"amount": 100}', '{"amount": 100}', '{"amount": 100}'],
    },
]


def cmd_demo(_args: argparse.Namespace) -> int:
    engine = Engine()
    print("helix.certs demo —— 零依赖，不需要模型\n")
    for case in DEMO_CASES:
        cert = engine.check(text=case["text"], answer=case["answer"],
                            schema=case.get("schema"),
                            assertions=case.get("assertions"),
                            samples=case.get("samples"))
        print(f"● {case['name']}")
        print(f"  passed={cert['passed']} score={cert['score']} "
              f"schema={cert['schema']} assert={cert['assert']} "
              f"consistency={cert['consistency']} entropy={cert['entropy']}")
        for note in cert["notes"][:4]:
            print(f"    - {note}")
        print()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m helix.certs",
        description="HELIX 证书引擎：一个原语，六个角色（推理门禁/覆盖定义/工件验收/"
                    "训练门禁/考卷/冲突仲裁）。P0 聚焦推理门禁。",
        epilog="示例:\n"
               "  python3 -m helix.certs check --text '取款金额' "
               "--answer '{\"amount\": 100}' --assert 'x.amount > 0'\n"
               "  python3 -m helix.certs selftest\n"
               "  python3 -m helix.certs demo",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version",
                        version="helix.certs 0.1.0")
    sub = parser.add_subparsers(dest="cmd", metavar="{check,selftest,demo}")

    p_check = sub.add_parser(
        "check", help="对一条答案发证",
        description="对一条答案发证，输出与 Trace.cert 兼容的七个字段。")
    p_check.add_argument("--text", default="", help="任务原文（断言里可用变量 text）")
    p_check.add_argument("--answer", default="", help="模型答案文本（可含 JSON）")
    p_check.add_argument("--answer-file", default=None, help="从文件读取答案")
    p_check.add_argument("--schema", default=None,
                         help="JSON Schema 子集：文件路径或内联 JSON")
    p_check.add_argument("--assert", dest="assertions", action="append", default=None,
                         metavar="EXPR",
                         help="安全断言表达式（AST 白名单），可重复；AND 语义")
    p_check.add_argument("--sample", dest="sample_list", action="append", default=None,
                         metavar="TEXT", help="一条样本答案，可重复")
    p_check.add_argument("--samples", default=None, metavar="N|TEXT",
                         help="N（用 --answer 切分/--sample 池里的前 N 条）或 "
                              "'a|||b|||c'")
    p_check.add_argument("--role", default="gate", choices=sorted(ROLE_PRESETS),
                         help="六个角色之一（默认 gate=推理门禁）")
    p_check.add_argument("--weights", default=None, metavar="K=V,...",
                         help="覆盖权重，如 schema=0.4,assert=0.3,consistency=0.2,entropy=0.1")
    p_check.add_argument("--json", action="store_true", help="只输出 JSON 证书")
    p_check.add_argument("--verbose", action="store_true", help="打印每个检查器的细节")
    p_check.add_argument("--strict-exit", action="store_true",
                         help="passed=False 时退出码为 1（门禁语义）")
    p_check.add_argument("--save", nargs="?", const="", default=None, metavar="PATH",
                         help="把证书+细节保存为 JSON（默认 helix/data/certs/）")
    p_check.set_defaults(func=cmd_check)

    p_self = sub.add_parser(
        "selftest", help="跑内置用例（通过/失败/畸形/攻击）",
        description="跑内置用例；全绿退出码 0，否则 1。")
    p_self.add_argument("--filter", default="", help="只跑名字含该子串的用例")
    p_self.add_argument("--quiet", action="store_true", help="只打印失败用例")
    p_self.set_defaults(func=cmd_selftest)

    p_demo = sub.add_parser("demo", help="零依赖演示（不需要模型）")
    p_demo.set_defaults(func=cmd_demo)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "cmd", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args))
    except BrokenPipeError:  # pragma: no cover
        return 0
    except KeyboardInterrupt:  # pragma: no cover
        print("已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
