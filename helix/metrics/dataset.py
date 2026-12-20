"""demo 数据合成 + 真实 trace 读取.

--demo 存在的理由（CONTRACT §2）: 手机上装不上模型、也没有真实双跑日志时，
看板管线本身必须能被验证。合成轨迹只用于验证"数字怎么算、表怎么出"，
输出里会显式标注 synthetic，绝不允许被当成上线依据。
"""

from __future__ import annotations

import random
import time
from collections import Counter
from pathlib import Path
from typing import Any

from helix.core import COST_TABLE, Side, Task, Trace, iter_traces

DEMO_SEED_DEFAULT = 20260701
DEMO_N_TRACES = 150


def load_traces_file(path: str | Path) -> tuple[list[Trace], str]:
    """读 traces.jsonl。返回 (traces, 人话说明)。

    文件不存在不抛异常：看板要能"什么都没有也出表"，把原因写进 N/A。
    """
    p = Path(path)
    if not p.exists():
        return [], f"trace 文件不存在：{p}（没有任何观测数据）"
    raw_lines = 0
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.strip():
                    raw_lines += 1
    except OSError as exc:
        return [], f"trace 文件无法读取：{p}（{exc}）"
    traces = list(iter_traces(p))
    bad = max(0, raw_lines - len(traces))
    note = f"读取 {len(traces)} 条 trace"
    if bad:
        note += f"（跳过 {bad} 行无解析行，core 容错读已生效）"
    return traces, note


# ---------------------------------------------------------------------------
# 合成数据
# ---------------------------------------------------------------------------

# 7 个"技能"模板 + 一批一次性任务：用于验证 MinHash 聚类确实能把重复任务并簇。
_DEMO_TEMPLATES: tuple[tuple[str, int], ...] = (
    ("把发票金额汇总成一个表格", 36),
    ("排查日志里的 500 错误并给出修复建议", 30),
    ("把这段 JSON 转成 CSV", 24),
    ("给这份日报写三条结论", 19),
    ("把会议纪要压缩成待办清单", 15),
    ("检查这段 SQL 有没有注入风险", 8),
    ("把周报翻译成英文", 4),
)

_DEMO_ONE_OFF = (
    "整理这周的离线评测结果",
    "对比两个量化版本的显存占用",
    "把证书目录打包发给我",
    "解释一下 ACI 的 gamma 怎么选",
    "列出所有失败样例的共同特征",
    "把看板输出粘到周报里",
    "估算下个月的成本上限",
    "检查 proot 里的时区设置",
    "把历史快照转成折线图数据",
    "找出延迟最高的 10 条轨迹",
    "给 runner 加一个 dry-run 开关",
    "核对八指标的样本量口径",
    "整理 gate 阈值变更记录",
    "写一段失败复盘",
)

_DEMO_MODELS_LOCAL = ("qwen2.5-1.5b-instruct-Q4_K_M", "llama-3.2-1b-instruct-Q4_K_M")
_DEMO_MODEL_CLOUD = "deepseek-chat"


def _mk_side(
    *,
    model: str,
    latency: float,
    tin: int,
    tout: int,
    cost: float,
    answer: str,
    ok: bool = True,
    error: str = "",
) -> Side:
    return Side(
        model=model,
        answer=answer,
        latency_ms=round(latency, 1),
        tokens_in=tin,
        tokens_out=tout,
        cost_usd=round(cost, 8),
        ok=ok,
        error=error,
    )


def _cloud_cost(tin: int, tout: int) -> float:
    """按 helix.core.COST_TABLE 计价（不在这里硬编码价格）。"""
    rates = COST_TABLE["deepseek-chat"]
    return tin / 1e6 * float(rates["in"]) + tout / 1e6 * float(rates["out"])


def make_demo_traces(seed: int = DEMO_SEED_DEFAULT, n: int = DEMO_N_TRACES) -> list[Trace]:
    """生成 n 条合成轨迹（确定性：同 seed 同输出）。

    刻意让各种"难看"的情况都出现，用来验证看板的诚实性:
      * 有 skipped（不参与自主率分母）
      * 有 local_correct 未知的提交与升级（应被排除，而不是当 0）
      * 无效升级率高于 G1 阈值（演示 FAIL 的呈现）
      * CRR / 考卷刻意没有数据（演示 N/A 的呈现）
    """
    rng = random.Random(seed)

    # 1) 任务文本: 7 个重复模板 + 14 个一次性任务 = 150
    texts: list[str] = []
    for text, count in _DEMO_TEMPLATES:
        texts.extend([text] * count)
    texts.extend(_DEMO_ONE_OFF)
    # 少量近重复变体（验证 tau 附近的聚类行为，而不是只有精确重复）
    for i in range(0, len(texts), 11):
        if rng.random() < 0.35:
            texts[i] = texts[i] + " 谢谢"
    rng.shuffle(texts)
    texts = (texts * ((n // len(texts)) + 1))[:n]

    # 2) 决策配额（固定条数，保证演示可复现且 G1 结论稳定）
    decisions: list[str] = (
        ["local_commit"] * 78
        + ["local_commit_after_retry"] * 12
        + ["escalate"] * 48
        + ["skipped"] * 12
    )
    decisions = (decisions * 2)[:n]
    rng.shuffle(decisions)

    # 3) 时间：跨 21 天，乱序写入（验证 ACI 真的按 ts 排序递推）
    #    锚到当天 UTC 零点，保证"同 seed 同一天"完全可复现（跨天只整体平移）
    now = time.time()
    now = now - (now % 86400.0)
    span = 21 * 86400.0
    stamps = [now - span + span * (i / max(1, n - 1)) for i in range(n)]
    stamps = [s + rng.uniform(-1800, 1800) for s in stamps]
    rng.shuffle(stamps)

    # 4) 标签配额
    commit_idx = [i for i, d in enumerate(decisions) if d in ("local_commit", "local_commit_after_retry")]
    esc_idx = [i for i, d in enumerate(decisions) if d == "escalate"]
    commit_unknown = set(rng.sample(commit_idx, k=min(6, len(commit_idx))))
    esc_unknown = set(rng.sample(esc_idx, k=min(2, len(esc_idx))))
    commit_pool = [i for i in commit_idx if i not in commit_unknown]
    err_idx = set(rng.sample(commit_pool, k=min(5, len(commit_pool))))
    esc_known = [i for i in esc_idx if i not in esc_unknown]
    invalid_esc = set(rng.sample(esc_known, k=int(round(len(esc_known) * 0.27)))) if esc_known else set()

    traces: list[Trace] = []
    for i in range(n):
        decision = decisions[i]
        text = texts[i]
        ts = stamps[i]

        local_latency = rng.lognormvariate(6.75, 0.35)   # ~850ms
        cloud_latency = rng.lognormvariate(7.55, 0.42)   # ~1900ms
        cloud_tin = rng.randint(800, 2600)
        cloud_tout = rng.randint(150, 900)
        local_tin = rng.randint(120, 420)
        local_tout = rng.randint(60, 380)

        local_model = rng.choice(_DEMO_MODELS_LOCAL)
        answer = f"[{decision}] {text} -> synthetic answer #{i:03d}"
        local_ok = rng.random() > 0.015
        local = _mk_side(
            model=local_model,
            latency=local_latency,
            tin=local_tin,
            tout=local_tout,
            cost=0.0,
            answer=answer if local_ok else "",
            ok=local_ok,
            error="" if local_ok else "local_timeout",
        )
        cloud = _mk_side(
            model=_DEMO_MODEL_CLOUD,
            latency=cloud_latency,
            tin=cloud_tin,
            tout=cloud_tout,
            cost=_cloud_cost(cloud_tin, cloud_tout),
            answer=answer,
        )

        if i in commit_unknown:
            local_correct: bool | None = None
            verified: bool | None = None
        elif i in err_idx:
            local_correct = False
            verified = False
        else:
            local_correct = True
            verified = True

        if decision == "escalate":
            if i in esc_unknown:
                local_correct = None
            else:
                local_correct = i in invalid_esc
                verified = not local_correct  # 云端答案是对的
            outcome = {
                "accepted": True,
                "verified_correct": verified,
                "local_correct": local_correct,
                "cloud_correct": True,
                "escalation_was_needed": (None if local_correct is None else not local_correct),
                "user_feedback": "",
            }
        elif decision == "skipped":
            outcome = {}
        else:
            outcome = {
                "accepted": bool(local_correct),
                "verified_correct": verified,
                "local_correct": local_correct,
                "cloud_correct": None,
                "escalation_was_needed": None,
                "user_feedback": "",
            }

        cert = {
            "schema": rng.random() > 0.04,
            "assert": rng.random() > 0.06,
            "consistency": rng.random() > 0.05,
            "entropy": round(rng.uniform(0.05, 0.45), 3),
            "passed": rng.random() > 0.08,
            # 刻意不写 artifact coverage：P2 前 CRR 必须显示 N/A
            "notes": ["synthetic demo trace: no artifact coverage data"],
        }

        if decision == "escalate":
            e2e = local_latency + cloud_latency
        else:
            e2e = max(local_latency, cloud_latency)
        meta: dict[str, Any] = {
            "demo": True,
            "seed": seed,
            "e2e_ms": round(e2e + rng.uniform(0, 40), 1),
            "task_index": i,
        }

        traces.append(
            Trace(
                trace_id=f"demo-{seed}-{i:04d}",
                ts=float(ts),
                task=Task(
                    text=text,
                    task_id=f"demo-task-{seed}-{i:04d}",
                    source="synthetic",
                    ts=float(ts),
                ),
                local=local,
                cloud=cloud,
                decision=decision,
                cert=cert,
                outcome=outcome,
                meta=meta,
            )
        )
    return traces


def demo_summary(traces: list[Trace]) -> dict[str, Any]:
    """合成数据自检摘要（打印在 demo 头部，避免被误读为真实数据）。"""
    return {
        "n": len(traces),
        "decisions": dict(Counter(t.decision for t in traces)),
        "labeled_commits": sum(
            1
            for t in traces
            if t.decision in ("local_commit", "local_commit_after_retry")
            and (t.outcome or {}).get("local_correct") is not None
        ),
        "escalate_with_label": sum(
            1
            for t in traces
            if t.decision == "escalate" and (t.outcome or {}).get("local_correct") is not None
        ),
    }
