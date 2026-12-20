#!/usr/bin/env python3
"""测量「最强可用的云端无关证书」能买到多少真自主。

背景（P1 更正）：双跑一致性证书 `本地==云端` 本身要调用云端，不构成自主。
要算真自主，只能用**完全本地、确定性**的证书。当前可用的只有一层：

    从任务文本里解析出字段清单 → 生成 JSON Schema → 校验本地答案的结构

这层只保证"字段齐全、类型合法"，不保证取值正确。所以它一定会放过一部分错答案——
本工具的目的就是**把这个放过的比例量出来**，而不是假装它安全。

用法:
  python3 -m helix.tools.measure_cloud_free --traces helix/data/logs/traces_bench.jsonl
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.certs.jsonutil import extract_json  # noqa: E402
from helix.certs.schema_check import validate_schema  # noqa: E402
from helix.core import Trace, budget_for, load_traces  # noqa: E402
from helix.metrics.indicators import e2e_ms_of  # noqa: E402

_FIELDS_RE = re.compile(r"字段[：:]\s*([A-Za-z_][A-Za-z0-9_,，\s]*)")

#: 结构契约（确定性、不依赖模型、不依赖云端）
_SCHEMA_MIN_LEN = 2


def fields_of(text: str) -> list[str] | None:
    """从「字段：name,date,city」里解析字段清单。"""
    m = _FIELDS_RE.search(text or "")
    if not m:
        return None
    raw = m.group(1)
    parts = [p.strip() for p in re.split(r"[,，\s]+", raw) if p.strip()]
    parts = [p for p in parts if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", p)]
    return parts if len(parts) >= _SCHEMA_MIN_LEN else None


def schema_of(text: str) -> dict | None:
    """生成结构契约：字段必须齐全，类型宽松（本地小模型常在 str/num/None 间摆动）。"""
    fields = fields_of(text)
    if not fields:
        return None
    any_type = ["string", "number", "integer", "boolean", "null", "array", "object"]
    return {
        "type": "object",
        "required": fields,
        "properties": {f: {"type": any_type} for f in fields},
        "additionalProperties": True,
    }


def cert_ok(answer: str, text: str) -> tuple[bool, str]:
    """云端无关证书：结构契约是否通过。返回 (通过?, 原因)。"""
    schema = schema_of(text)
    if schema is None:
        return False, "无字段声明，无法建立结构契约"
    obj = extract_json(answer, allow_literal=True)
    if not obj.ok:
        return False, "答案无法解析为 JSON"
    r = validate_schema(obj.obj, schema)
    return bool(r.ok), ("结构契约通过" if r.ok else "; ".join(r.notes[:2]))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--traces", default="helix/data/logs/traces_bench.jsonl")
    args = ap.parse_args()

    traces = load_traces(args.traces)
    if not traces:
        raise SystemExit(f"无轨迹: {args.traces}")

    tot: dict[str, dict] = defaultdict(lambda: {"n": 0, "commit": 0, "effective": 0,
                                                "wrong": 0, "labelled": 0})
    for t in traces:
        sk = (t.task.skill or "unknown").lower()
        d = tot[sk]
        d["n"] += 1
        ok, _ = cert_ok(t.local.answer, t.task.text)
        if not ok:
            continue
        d["commit"] += 1
        e = e2e_ms_of(t)
        if e is not None and e <= budget_for(sk):
            d["effective"] += 1
        truth = t.outcome.get("local_correct")
        if truth is not None:
            d["labelled"] += 1
            if not truth:
                d["wrong"] += 1

    n_all = len(traces)
    print(f"轨迹 {n_all} 条\n")
    print(f"{'技能':10s} {'n':>4} {'证书通过':>8} {'覆盖率':>7} {'有效自主':>8} "
          f"{'通过但错':>8} {'精确率':>7}")
    for sk in sorted(tot):
        d = tot[sk]
        cov = d["commit"] / d["n"] if d["n"] else 0
        eff = d["effective"] / d["n"] if d["n"] else 0
        prec = ((d["labelled"] - d["wrong"]) / d["labelled"]) if d["labelled"] else None
        ps = f"{prec:.0%}" if prec is not None else "n/a"
        print(f"{sk:10s} {d['n']:>4} {d['commit']:>8} {cov:>6.0%} {eff:>7.0%} "
              f"{d['wrong']:>8} {ps:>7}")

    commit = sum(d["commit"] for d in tot.values())
    eff = sum(d["effective"] for d in tot.values())
    wrong = sum(d["wrong"] for d in tot.values())
    lab = sum(d["labelled"] for d in tot.values())
    print(f"\n{'合计':10s} {n_all:>4} {commit:>8} {commit/n_all:>6.0%} {eff/n_all:>7.0%} "
          f"{wrong:>8} {((lab-wrong)/lab if lab else 0):>6.0%}")

    print(f"\n=== 结论 ===")
    print(f"云端无关有效自主率 = {eff/n_all:.1%}（{eff}/{n_all}）")
    if lab:
        print(f"证书精确率 = {(lab-wrong)/lab:.1%}；提交错误率 = {wrong/lab:.1%}")
        print("→ 只有精确率 ≥ 95% 才能满足 α=5%；低于此值的证书不能用于真自主。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
