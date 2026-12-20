"""`--replay` 输入：把真实 JSONL 样本行读成 demo 的 Example。

接受的最小格式（每行一个 JSON 对象）：

    {"text": "请问发票抬头填错了，现在还能申请重开吗？", "gold": "咨询"}

可选字段：
    skill      技能名，默认 classify（也支持 extract / rewrite / summarize …）
    note       备注
    recorded   下游真实答案（可选）；没有就记 N/A，不估算：
        {"side": "cloud", "answer": "咨询", "latency_ms": 2042.9,
         "model": "deepseek-v4.1-flash-1017", "cost_usd": 0.000055,
         "tokens_in": 68, "tokens_out": 36, "source": "trace-id"}

`helix/data/raw/classify_extra*.jsonl` 只有 text + gold，所以 `--replay`
能给出真实的确定性层覆盖/精确率与路由分布；云端/本地列显示 N/A，
因为 demo 不联网、也不在离线时伪造模型输出。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from helix.core.store import iter_jsonl

from .examples import Example, Frozen
from .pipeline import DemoInputError


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def load_replay(path: str | Path) -> tuple[list[Example], list[str], int]:
    """返回 (examples, warnings, skipped)。文件级错误抛 DemoInputError。"""
    p = Path(path)
    if not p.exists():
        raise DemoInputError(f"重放文件不存在：{p}")
    if p.is_dir():
        raise DemoInputError(f"重放路径是目录，不是 JSONL 文件：{p}")

    examples: list[Example] = []
    warnings: list[str] = []
    skipped = 0
    for lineno, d in enumerate(iter_jsonl(p), 1):
        if not isinstance(d, dict):
            warnings.append(f"{p.name}:{lineno} 不是 JSON 对象，跳过")
            skipped += 1
            continue
        text = d.get("text") or d.get("input")
        if not isinstance(text, str) or not text.strip():
            warnings.append(f"{p.name}:{lineno} 缺 text，跳过")
            skipped += 1
            continue
        skill = str(d.get("skill") or "classify").strip().lower() or "classify"
        gold = d.get("gold")
        if gold is not None and not isinstance(gold, str):
            gold = str(gold)

        frozen: Frozen | None = None
        recorded = d.get("recorded")
        if isinstance(recorded, dict) and recorded.get("answer") is not None:
            side = str(recorded.get("side") or "").strip().lower()
            if side not in ("cloud", "local"):
                warnings.append(f"{p.name}:{lineno} recorded.side={side!r} 非法，按未接通处理")
                side = ""
            frozen = Frozen(
                side=side,
                answer=str(recorded.get("answer") or ""),
                latency_ms=_as_float(recorded.get("latency_ms")),
                model=str(recorded.get("model") or ""),
                cost_usd=_as_float(recorded.get("cost_usd")),
                tokens_in=_as_int(recorded.get("tokens_in")),
                tokens_out=_as_int(recorded.get("tokens_out")),
                source=str(recorded.get("source") or f"{p.name}:{lineno}"),
            )

        examples.append(Example(
            eid=f"R{len(examples) + 1:03d}",
            skill=skill,
            text=text.strip(),
            gold=gold,
            frozen=frozen,
            note=str(d.get("note") or ""),
        ))

    if not examples:
        raise DemoInputError(f"重放文件没有可用样本（每行需要 JSON 且含非空 text）：{p}")
    return examples, warnings, skipped
