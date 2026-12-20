"""终端渲染：每行输入 + 层级汇总表 + 参照系 + 说明。

只用标准库；中文列宽用 East Asian Width 计算，保证对齐（不然 CJK
字符按 1 格算会让整张表歪掉）。
"""

from __future__ import annotations

import json
import unicodedata
from typing import Any

from .pipeline import LAYER_LABEL, LAYER_ORDER


def _dw(text: str) -> int:
    """终端显示宽度：全角/宽字符 = 2 格。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _trunc(text: str, width: int) -> str:
    if _dw(text) <= width:
        return text
    out, used = [], 0
    for ch in text:
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def _pad(text: str, width: int, align: str = "<") -> str:
    text = _trunc(str(text), width)
    gap = width - _dw(text)
    if align == ">":
        return " " * gap + text
    if align == "^":
        left = gap // 2
        return " " * left + text + " " * (gap - left)
    return text + " " * gap


def _fmt_ms(ms: float | None) -> str:
    if ms is None:
        return "N/A"
    if ms < 0.1:
        return f"{ms * 1000:.0f}µs"
    if ms < 1000:
        return f"{ms:.1f}ms"
    return f"{ms / 1000:.2f}s"


def _fmt_pct(x: float | None) -> str:
    return "N/A" if x is None else f"{x * 100:.1f}%"


def _fmt_usd(x: float | None) -> str:
    if x is None:
        return "N/A"
    if x == 0:
        return "$0"
    return f"${x:.6f}"


def _compact(text: str, width: int) -> str:
    """把 JSON/代码块压成一行再截断；普通文本只折叠空白。"""
    t = (text or "").strip()
    if not t:
        return "(空)"
    if t.startswith("```"):
        t = t.strip("`").strip()
        if t.lower().startswith("json"):
            t = t[4:].strip()
    try:
        obj = json.loads(t)
    except (json.JSONDecodeError, ValueError):
        return _trunc(" ".join(t.split()), width)
    return _trunc(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), width)


def _fmt_answer(label: str | None) -> str:
    return "—" if label is None else _compact(label, 76)


def _fmt_gold(gold: str | None) -> str:
    if not gold:
        return "N/A"
    return _compact(gold, 60)


def _row_lines(index: int, row: dict[str, Any]) -> list[str]:
    layer = LAYER_LABEL.get(row["layer"], row["layer"])
    if row["consistent"] is True:
        commit = "一致"
    elif row["committed"]:
        commit = "记录"
    else:
        commit = "未接通"
    verdict = "N/A" if row["correct"] is None else ("✓" if row["correct"] else "✗")

    src = row.get("source") or ""
    if row["layer"] == "deterministic":
        src = "工件一致"
    elif src.startswith("记录答案（"):
        src = src[len("记录答案（"):].rstrip("）")
    elif not row["committed"]:
        src = "未接通"

    lines = [
        f"[{index:02d}] {row['text']}",
        (f"     → {layer} | {_fmt_answer(row['label'])} | gold={_fmt_gold(row['gold'])} {verdict}"
         f" | 提交={commit} | 决策={_fmt_ms(row['decision_ms'])}"
         f" | 服务={_fmt_ms(row['served_ms'])} | {src}"),
    ]
    # 未接通是重放模式的常态（没有记录答案），用页脚统一说明，不逐行刷警告。
    if row["correct"] is False:
        note = row.get("note") or ""
        if note:
            lines.append(f"     ⚠ {note}")
    return lines


def _layer_table(summary: dict[str, Any]) -> list[str]:
    header = ("层级", "条数", "流量占比", "判对/已判", "精确率",
              "平均服务", "平均决策", "成本")
    table_rows: list[tuple[str, ...]] = []
    for name in LAYER_ORDER:
        st = summary["layers"][name]
        table_rows.append((
            LAYER_LABEL.get(name, name),
            str(st["n"]),
            _fmt_pct(st["share"]),
            f"{st['correct']}/{st['graded']}" if st["graded"] else "N/A",
            _fmt_pct(st["precision"]),
            _fmt_ms(st["avg_served_ms"]),
            _fmt_ms(st["avg_decision_ms"]),
            _fmt_usd(st["cost_usd"]),
        ))
    tot = summary["totals"]
    table_rows.append((
        "合计",
        str(summary["n"]),
        _fmt_pct(1.0 if summary["n"] else None),
        f"{tot['correct']}/{tot['graded']}" if tot["graded"] else "N/A",
        _fmt_pct(tot["precision"]),
        _fmt_ms(tot["avg_served_ms"]),
        _fmt_ms(tot["avg_decision_ms"]),
        _fmt_usd(tot["cost_usd"]),
    ))
    widths = [max(_dw(header[i]), *(_dw(r[i]) for r in table_rows)) for i in range(len(header))]
    align = ("<", ">", ">", ">", ">", ">", ">", ">")
    out = ["  ".join(_pad(header[i], widths[i], align[i]) for i in range(len(header)))]
    out.append("  ".join("─" * widths[i] for i in range(len(header))))
    for r in table_rows:
        out.append("  ".join(_pad(r[i], widths[i], align[i]) for i in range(len(header))))
    return out


def render(doc: dict[str, Any]) -> str:
    """把 run_demo() 的文档渲染成终端文本。"""
    rows = doc["rows"]
    summary = doc["summary"]
    cfg = doc["config"]
    mode = doc["mode"]

    if mode == "replay":
        path = doc["input"]["path"]
        skipped = doc["input"].get("skipped") or 0
        skipped_txt = f"，跳过 {skipped} 行" if skipped else ""
        head_input = f"重放：{path}（{doc['input']['n']} 行{skipped_txt}）"
    else:
        head_input = f"输入：内置 {doc['input']['n']} 条真实客服工单（下游答案离线重放历史轨迹）"

    artifact_txt = " + ".join(cfg["artifacts"])
    lines: list[str] = [
        "HELIX 三级管线 demo  ·  离线 / 零模型 / 零网络",
        f"工件：{artifact_txt}（{cfg['artifact_mode']}：两个工件一致才提交）",
        head_input,
        "分工：classify = 工件 → 云端（本地 1.5B 在该技能上是净负贡献，已实测否决）",
        "      extract  = 工件 → 本地（本地 75% > 云端 59%，受 8s 预算约束）",
        "",
    ]
    for i, row in enumerate(rows, 1):
        lines.extend(_row_lines(i, row))

    lines.extend(["", "汇总（按最终执行/提交层统计；精确率只算有 gold 且已提交的行）"])
    lines.extend(_layer_table(summary))

    tot = summary["totals"]
    n = summary["n"] or 1
    lines.append("")
    lines.append(
        f"云端调用：{summary['layers']['cloud']['n']}/{summary['n']} "
        f"({_fmt_pct(summary['layers']['cloud']['n'] / n)})"
        f"；相对「全云端」基准减少 {_fmt_pct(1 - summary['layers']['cloud']['n'] / n)}"
    )
    uncommitted = sum(1 for r in rows if not r["committed"])
    if uncommitted:
        lines.append(
            f"未接通：{uncommitted}/{summary['n']} 条"
            f"（该层没有离线缓存答案，按 N/A 处理；不估算、不伪造）"
        )
    served_total = sum((r["served_ms"] or 0.0) for r in rows if r["committed"])
    lines.append(
        f"记录服务时间合计：{_fmt_ms(served_total)}"
        f"（确定性层=实测决策耗时，下游=历史轨迹里的模型延迟；均非本次墙钟；本次决策总耗时 "
        f"{_fmt_ms(sum(r['decision_ms'] for r in rows))}）"
    )
    lines.append(
        f"确定性命中：{tot['deterministic_commits']}/{summary['n']} 条直接提交，未启动模型、未联网、$0"
    )

    ref = doc.get("reference")
    if ref:
        lines.append(
            f"参照（非本次样本）：{ref['n']} 条未见样本 · 工件覆盖 {_fmt_pct(ref['coverage'])}"
            f" · 精确率 {_fmt_pct(ref['precision'])}（{ref['commit']} 提交 / {ref['wrong']} 错）"
            f" · {' + '.join(ref['paths'])}"
        )
    else:
        lines.append("参照：N/A（未找到 helix/data/raw/classify_extra*.jsonl）")

    if doc.get("warnings"):
        lines.append("")
        lines.append("警告：")
        for w in doc["warnings"]:
            lines.append(f"  ! {w}")

    lines.extend(["", "说明"])
    for note in doc.get("notes", []):
        lines.append(f"  · {note}")
    lines.append("")
    lines.append("提示：`python3 -m helix.demo --json` 输出机器可读结果；"
                 "`--replay helix/data/raw/classify_extra.jsonl` 重放真实样本。")
    return "\n".join(lines)
