"""三级管线执行：确定性工件 → route() 决策 → 冻结答案重放。

时间口径（重要，避免把 demo 里的微秒当成模型延迟）：
  * `decision_ms`  —— 本次进程里用 `time.perf_counter()` 实测的**决策耗时**
                     （归一化 + 两个工件求值 + 路由查表）。
  * `served_ms`    —— 真正产生答案那一层的耗时：
                     确定性层 = 上面实测的决策耗时（没有模型调用）；
                     云端/本地 = 历史轨迹里记录的模型延迟（离线重放）。
  * 没有记录答案的行，`served_ms` / `correct` 一律 None（N/A），不估算。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from helix.artifacts import DeterministicLayer
from helix.artifacts.ensemble import DEFAULT_PATHS
from helix.core import DATA_DIR, LOCAL_TOK_PER_SEC, N_LOCAL_MAX_TOKENS, Task, grade, route
from helix.core.config import T_LOCAL_MS_BY_SKILL
from helix.core.router import SKILL_STRATEGY, TIER_ORDER
from helix.core.store import iter_jsonl

from .examples import BUILTIN_EXAMPLES, PROVENANCE, Example

LAYER_ORDER: tuple[str, ...] = ("deterministic", "cloud", "local")
LAYER_LABEL: dict[str, str] = {
    "deterministic": "确定性工件",
    "cloud": "云端",
    "local": "本地 1.5B",
}

#: 内置样本里明确标注为"已知错误"的条数（用于终端提示，不参与计算）。
DEMO_NOTE = (
    "内置样本 n=20 只用于展示分工与失败形态，精确率不是统计估计；"
    "统计估计见 262 条未见样本的参照行。"
)


class DemoInputError(Exception):
    """输入不可用（文件不存在、没有合法行等）。CLI 转成 exit 2。"""


@dataclass
class RowResult:
    """一条输入跑完三级管线后的完整记录。"""

    eid: str
    skill: str
    text: str
    layer: str
    label: str | None
    gold: str | None
    correct: bool | None
    committed: bool
    consistent: bool | None
    decision_ms: float
    served_ms: float | None
    cost_usd: float | None
    tokens_in: int
    tokens_out: int
    sources: list[str] = field(default_factory=list)
    reason: str = ""
    model: str = ""
    source: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.eid,
            "skill": self.skill,
            "text": self.text,
            "layer": self.layer,
            "label": self.label,
            "gold": self.gold,
            "correct": self.correct,
            "committed": self.committed,
            "consistent": self.consistent,
            "decision_ms": round(self.decision_ms, 4),
            "served_ms": None if self.served_ms is None else round(self.served_ms, 4),
            "cost_usd": None if self.cost_usd is None else round(self.cost_usd, 9),
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "sources": list(self.sources),
            "reason": self.reason,
            "model": self.model,
            "source": self.source,
            "note": self.note,
        }


def _rel(path: Path) -> str:
    from helix.core import WORKSPACE

    try:
        return str(path.resolve().relative_to(WORKSPACE))
    except (ValueError, OSError):
        return str(path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def run_examples(
    examples: Sequence[Example],
    *,
    layer: DeterministicLayer | None = None,
) -> list[RowResult]:
    """逐条跑：工件先判，未命中再交给 route()；下游只读冻结记录。"""
    layer = layer or DeterministicLayer.from_paths()
    # 预热：首次正则编译/惰性导入/CPU 升频的开销不能算到某一条输入头上。
    for _ in range(3):
        layer.resolve("预热")
        route(Task(text="预热", skill="classify"), deterministic_layer=layer)
        route(Task(text="预热", skill="extract"))
    rows: list[RowResult] = []

    for ex in examples:
        task = Task(text=ex.text, skill=ex.skill)
        # 工件是 classify 专用：extract 的文本喂给 classify 规则会造成跨技能误判。
        det = layer if ex.skill == "classify" else None

        t0 = time.perf_counter()
        resolution = det.resolve(ex.text) if det is not None else None
        decision = route(task, deterministic_layer=det)
        decision_ms = (time.perf_counter() - t0) * 1000.0

        label: str | None = None
        served_ms: float | None = None
        cost: float | None = None
        tokens_in = tokens_out = 0
        model = ""
        source = ""
        note = ex.note
        committed = False
        consistent: bool | None = None

        if decision.target == "deterministic":
            label = resolution.label if resolution is not None else decision.meta.get("label")
            committed = label is not None
            consistent = bool(resolution.hit) if resolution is not None else True
            served_ms = decision_ms              # 没有模型调用：服务时间就是决策时间
            cost = 0.0
            source = "工件一致"
            if ex.frozen is not None:
                note = (note + "；" if note else "") + "该行虽带历史缓存，但工件已命中，缓存未使用"
        else:
            frozen = ex.frozen
            if frozen is None:
                note = (note + "；" if note else "") + "未接通：无该层离线缓存答案，记 N/A"
            elif frozen.side != decision.target:
                note = ((note + "；" if note else "")
                        + f"缓存侧={frozen.side} 与路由={decision.target} 不一致，按未接通处理")
            else:
                label = frozen.answer
                committed = True
                served_ms = frozen.latency_ms
                cost = frozen.cost_usd
                tokens_in, tokens_out = frozen.tokens_in, frozen.tokens_out
                model = frozen.model
                source = f"记录答案（{frozen.source}）"
                if frozen.note:
                    note = (note + "；" if note else "") + frozen.note

        correct = grade(label, ex.gold) if (committed and ex.gold) else None
        rows.append(RowResult(
            eid=ex.eid,
            skill=ex.skill,
            text=ex.text,
            layer=decision.target,
            label=label,
            gold=ex.gold,
            correct=correct,
            committed=committed,
            consistent=consistent,
            decision_ms=decision_ms,
            served_ms=served_ms,
            cost_usd=cost,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            sources=list(resolution.sources) if resolution is not None else [],
            reason=decision.reason,
            model=model,
            source=source,
            note=note,
        ))
    return rows


def _avg(values: Iterable[float]) -> float | None:
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def _layer_stats(sub: list[RowResult], total: int) -> dict[str, Any]:
    answered = [r for r in sub if r.committed]
    graded = [r for r in answered if r.correct is not None]
    correct = sum(1 for r in graded if r.correct)
    costs = [r.cost_usd for r in answered if r.cost_usd is not None]
    return {
        "n": len(sub),
        "share": (len(sub) / total) if total else None,
        "answered": len(answered),
        "graded": len(graded),
        "correct": correct,
        "precision": (correct / len(graded)) if graded else None,
        "avg_served_ms": _avg(r.served_ms for r in answered),
        "avg_decision_ms": _avg(r.decision_ms for r in sub),
        "cost_usd": sum(costs) if costs else 0.0,
    }


def build_summary(rows: Sequence[RowResult]) -> dict[str, Any]:
    total = len(rows)
    layers = {name: _layer_stats([r for r in rows if r.layer == name], total)
              for name in LAYER_ORDER}
    answered = [r for r in rows if r.committed]
    graded = [r for r in answered if r.correct is not None]
    correct = sum(1 for r in graded if r.correct)
    return {
        "n": total,
        "layers": layers,
        "totals": {
            "answered": len(answered),
            "graded": len(graded),
            "correct": correct,
            "precision": (correct / len(graded)) if graded else None,
            "avg_served_ms": _avg(r.served_ms for r in answered),
            "avg_decision_ms": _avg(r.decision_ms for r in rows),
            "cost_usd": sum(r.cost_usd or 0.0 for r in answered),
            "deterministic_commits": sum(1 for r in rows if r.layer == "deterministic"),
        },
    }


def corpus_reference(layer: DeterministicLayer | None = None) -> dict[str, Any] | None:
    """在 262 条未见样本上现算工件的覆盖率/精确率（本机、无网络、毫秒级）。

    这是 demo 的"参照系"：内置 20 条只演示机制，真正的统计口径在这里。
    """
    layer = layer or DeterministicLayer.from_paths()
    paths = sorted((DATA_DIR / "raw").glob("classify_extra*.jsonl"))
    rows: list[tuple[str, str]] = []
    used: list[str] = []
    for p in paths:
        n0 = len(rows)
        for d in iter_jsonl(p):
            text, gold = d.get("text"), d.get("gold")
            if isinstance(text, str) and text.strip() and isinstance(gold, str) and gold:
                rows.append((text, gold))
        if len(rows) > n0:
            used.append(_rel(p))
    if not rows:
        return None
    commit = wrong = 0
    for text, gold in rows:
        res = layer.resolve(text)
        if res.hit:
            commit += 1
            wrong += res.label != gold
    return {
        "paths": used,
        "n": len(rows),
        "commit": commit,
        "wrong": wrong,
        "coverage": commit / len(rows),
        "precision": (commit - wrong) / commit if commit else None,
    }


def build_document(
    rows: Sequence[RowResult],
    *,
    mode: str,
    input_path: str | None,
    layer: DeterministicLayer,
    reference: dict[str, Any] | None,
    warnings: Sequence[str] = (),
    skipped: int = 0,
) -> dict[str, Any]:
    summary = build_summary(rows)
    return {
        "schema": "helix.demo/v1",
        "mode": mode,
        "generated_at": _now(),
        "input": {"path": input_path, "n": len(rows), "skipped": skipped},
        "config": {
            "artifacts": [_rel(Path(p)) for p in DEFAULT_PATHS],
            "artifact_names": list(layer.names),
            "artifact_mode": layer.mode,
            "skill_strategy": dict(SKILL_STRATEGY),
            "tier_order": {k: list(v) for k, v in TIER_ORDER.items()},
            "n_local_max_tokens": N_LOCAL_MAX_TOKENS,
            "local_tok_per_sec": LOCAL_TOK_PER_SEC,
            "budget_ms_by_skill": dict(T_LOCAL_MS_BY_SKILL),
        },
        "provenance": dict(PROVENANCE),
        "rows": [r.to_dict() for r in rows],
        "summary": summary,
        "reference": reference,
        "warnings": list(warnings),
        "notes": [
            DEMO_NOTE,
            "下游答案离线重放自已记录的真实双跑轨迹；没有记录的层一律 N/A，不编造。",
            "「其他」类工件 0 覆盖：两个工件从不一致地判「其他」，这是弃权而非失败。",
            "工件是 classify 专用；extract 样本不会被喂进 classify 工件。",
        ],
    }


def run_demo(
    examples: Sequence[Example] | None = None,
    *,
    mode: str = "builtin",
    input_path: str | None = None,
    warnings: Sequence[str] = (),
    skipped: int = 0,
) -> dict[str, Any]:
    """加载工件 → 跑样本 → 算汇总与参照系 → 返回可 JSON 序列化的文档。"""
    layer = DeterministicLayer.from_paths()
    rows = run_examples(examples or BUILTIN_EXAMPLES, layer=layer)
    reference = corpus_reference(layer)
    return build_document(
        rows,
        mode=mode,
        input_path=input_path,
        layer=layer,
        reference=reference,
        warnings=warnings,
        skipped=skipped,
    )
