"""终端表格：中文字符宽度感知的 padding / truncate / render。

为什么自己写而不用 tabulate:
  * 环境无 pip（CONTRACT §1），标准库 only；
  * 表格里混排中文/英文/数字，中文占 2 个终端列宽，`str.ljust` 按 codepoint
    计数会让每一列歪掉。这里用 unicodedata.east_asian_width 计算真实显示宽度。

约定：
  * W / F 宽度类记 2 列（中文、假名、全角标点等），其余记 1 列；
  * 组合符号（Mn/Me）与零宽字符（Cf）记 0 列；
  * 表格分隔符一律用 ASCII `| - +`：U+2500 系列在 CJK 字体下常被渲染成 2 列，
    用它们反而会歪。
"""

from __future__ import annotations

import unicodedata
from typing import Sequence

_WIDE = frozenset({"W", "F"})
_ZERO = frozenset({"Mn", "Me", "Cf"})


def char_width(ch: str) -> int:
    """单个字符的终端显示列宽。"""
    if not ch:
        return 0
    if unicodedata.combining(ch):
        return 0
    if unicodedata.category(ch) in _ZERO:
        return 0
    return 2 if unicodedata.east_asian_width(ch) in _WIDE else 1


def display_width(text: str) -> int:
    """字符串的终端显示列宽。"""
    return sum(char_width(ch) for ch in text)


def truncate(text: str, width: int, marker: str = "..") -> str:
    """按显示宽度截断，超宽时用 ASCII marker 收尾（不用 `…`：ambiguous 宽度）。"""
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    mw = display_width(marker)
    if mw >= width:
        return marker[:width]
    out: list[str] = []
    acc = 0
    for ch in text:
        w = char_width(ch)
        if acc + w > width - mw:
            break
        out.append(ch)
        acc += w
    return "".join(out) + marker


def pad(text: str, width: int, align: str = "left") -> str:
    """按显示宽度补空格对齐（left / right / center）。"""
    text = "" if text is None else str(text)
    if display_width(text) > width:
        text = truncate(text, width)
    space = width - display_width(text)
    if space <= 0:
        return text
    if align == "right":
        return " " * space + text
    if align == "center":
        left = space // 2
        return " " * left + text + " " * (space - left)
    return text + " " * space


def render_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[object]],
    aligns: Sequence[str] | None = None,
    *,
    max_col_widths: Sequence[int | None] | None = None,
    min_col_widths: Sequence[int | None] | None = None,
    indent: str = "  ",
) -> str:
    """渲染对齐表格；返回多行字符串，**每一行的显示宽度严格相等**。

    参数:
      aligns         每列对齐方式，默认全 left
      max_col_widths 每列最大宽度（超出截断），None 表示不限制
      min_col_widths 每列最小宽度
    """
    ncol = len(headers)
    if ncol == 0:
        return ""
    norm: list[list[str]] = []
    for row in rows:
        cells = ["" if c is None else str(c) for c in list(row)[:ncol]]
        cells += [""] * (ncol - len(cells))
        norm.append(cells)

    aligns = list(aligns or ["left"] * ncol)
    aligns += ["left"] * (ncol - len(aligns))

    widths: list[int] = []
    for i in range(ncol):
        w = display_width(str(headers[i]))
        for cells in norm:
            w = max(w, display_width(cells[i]))
        if min_col_widths and i < len(min_col_widths) and min_col_widths[i]:
            w = max(w, int(min_col_widths[i]))  # type: ignore[arg-type]
        if max_col_widths and i < len(max_col_widths) and max_col_widths[i]:
            w = min(w, int(max_col_widths[i]))  # type: ignore[arg-type]
        widths.append(w)

    def line(cells: Sequence[str]) -> str:
        return indent + "| " + " | ".join(
            pad(cells[i], widths[i], aligns[i]) for i in range(ncol)
        ) + " |"

    sep = indent + "+" + "+".join("-" * (w + 2) for w in widths) + "+"
    out = [sep, line([str(h) for h in headers]), sep]
    out.extend(line(cells) for cells in norm)
    out.append(sep)
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 数值格式化（报告与趋势共用，保证同一数字在两种视图里长得一样）
# ---------------------------------------------------------------------------

def fmt_value(value: float | None, unit: str = "ratio") -> str:
    """把指标值格式化成人类可读字符串；None 一律 N/A。"""
    if value is None:
        return "N/A"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "N/A"
    if unit == "pct":
        return f"{v * 100:.1f}%"
    if unit == "pct2":
        return f"{v * 100:.2f}%"
    if unit == "usd":
        if abs(v) < 0.01:
            return f"${v:.6f}"
        if abs(v) < 1000:
            return f"${v:.4f}"
        return f"${v:,.2f}"
    if unit == "ms":
        return f"{v:,.0f}ms"
    if unit == "count":
        return f"{v:,.0f}"
    if unit == "num":
        return f"{v:.4f}"
    return f"{v:.3f}"


def trend_arrow(current: float | None, previous: float | None, eps: float = 1e-9) -> str:
    """趋势箭头：↑ 上升 / ↓ 下降 / → 持平；任一侧 N/A 时为空。"""
    if current is None or previous is None:
        return ""
    if current > previous + eps:
        return "↑"
    if current < previous - eps:
        return "↓"
    return "→"


# ---------------------------------------------------------------------------
# 说明文字折行（表格绝不用它，表格靠 pad 保证宽度）
# ---------------------------------------------------------------------------

_ATOMIC_ASCII = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-/%+:="
)
_CLOSE_PUNCT = frozenset("。，、；：）】》!?,.;:)]}")


def _wrap_tokens(text: str) -> list[str]:
    """把文本切成可折行的原子：英文/数字串保持完整，CJK 逐字。"""
    tokens: list[str] = []
    buf: list[str] = []
    for ch in text:
        if ch in _ATOMIC_ASCII:
            buf.append(ch)
        else:
            if buf:
                tokens.append("".join(buf))
                buf = []
            tokens.append(ch)
    if buf:
        tokens.append("".join(buf))
    return tokens


def wrap_display(text: str, width: int) -> list[str]:
    """按显示宽度折行：英文单词不劈开、行首不留空格、尽量不把收尾标点甩到行首。"""
    if width <= 0:
        return [text]
    lines: list[str] = []
    cur = ""
    curw = 0
    for tok in _wrap_tokens(text):
        tw = display_width(tok)
        if tok == " " and not cur:
            continue
        if curw + tw > width and cur:
            if tok[0] in _CLOSE_PUNCT and curw + tw <= width + 2:
                cur += tok
                curw += tw
                continue
            lines.append(cur.rstrip())
            cur = tok
            curw = tw
            continue
        if tw > width:  # 超长原子（路径等）硬切
            for ch in tok:
                cw = char_width(ch)
                if curw + cw > width and cur:
                    lines.append(cur.rstrip())
                    cur, curw = ch, cw
                else:
                    cur += ch
                    curw += cw
            continue
        cur += tok
        curw += tw
    if cur:
        lines.append(cur.rstrip())
    return lines or [""]
