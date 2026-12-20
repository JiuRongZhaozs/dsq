"""双跑管线：同一任务同时送本地模型与云端模型，落成一条 Trace。

设计要点（对应 ``docs/CONTRACT.md``）：
  * 两侧并发执行（线程），单侧失败/超时/重试只影响自己的 ``Side``；
  * 所有写入都走 ``helix.core.append_trace``（traces.jsonl 是唯一真源）；
  * 成本一律按 ``helix.core.COST_TABLE`` 计算，这里不硬编码价格；
  * 批次处理必须容错：一行坏数据 / 一次崩溃不允许炸掉整批。
"""

from __future__ import annotations

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from helix.core import answers_equal as core_answers_equal
from helix.core import apply_policy
from helix.core import (
    COST_TABLE,
    RUNS_DIR,
    TRACE_FILE,
    Side,
    Task,
    Trace,
    append_trace,
    iter_traces,
    normalize_text,
    save_json,
)

from ._version import __version__ as RUNNER_VERSION
from .adapters.base import estimate_tokens
from .oracle import grade_answer

DECISIONS: tuple[str, ...] = (
    "local_commit",
    "local_commit_after_retry",
    "escalate",
    "skipped",
)

LOCAL_COMMIT = ("local_commit", "local_commit_after_retry")

#: 单条失败时的错误串最大长度（避免把整段 HTML 错误页写进日志）
MAX_ERROR_CHARS = 400


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def new_run_id() -> str:
    return f"run-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"


def answers_agree(a: str, b: str) -> bool:
    """两侧答案语义是否一致（结构感知；空答案算不一致）。"""
    return core_answers_equal(a, b)


def cost_for(side_name: str, model: str, tokens_in: int, tokens_out: int) -> tuple[float, str]:
    """按 COST_TABLE 计价，返回 (USD, 计价依据)。

    local 侧电费忽略不计（表里就是 0）；云端未知模型回落到 deepseek-chat，
    并在 meta.cost_basis 里标注 fallback，保证账目可审计。
    """
    if side_name == "local":
        return 0.0, "local(free)"
    row = COST_TABLE.get(model)
    basis = model
    if row is None:
        row = COST_TABLE.get("deepseek-chat", {"in": 0.0, "out": 0.0})
        basis = "deepseek-chat(fallback)"
    cost = (max(0, int(tokens_in)) * float(row["in"]) + max(0, int(tokens_out)) * float(row["out"])) / 1_000_000.0
    return round(cost, 10), basis


def _clip_error(exc: BaseException, limit: int = MAX_ERROR_CHARS) -> str:
    msg = f"{type(exc).__name__}: {exc}".strip()
    return msg[:limit]


# ---------------------------------------------------------------------------
# 单侧调用（含重试 / 超时 / 异常兜底）
# ---------------------------------------------------------------------------


def call_side(side_name: str, adapter: Any, prompt: str, retries: int = 1) -> Side:
    """调用单个适配器，**永不抛异常**：任何失败都变成 ok=False 的 Side。"""
    errors: list[str] = []
    attempts = 0
    started = time.perf_counter()
    model_hint = getattr(adapter, "model", "") or ""
    name_hint = getattr(adapter, "name", "") or ""

    while attempts <= max(0, int(retries)):
        attempts += 1
        try:
            out = adapter.generate(prompt)
            if not isinstance(out, dict):
                raise TypeError(f"适配器返回了 {type(out).__name__}，期望 dict")
            answer = str(out.get("answer") or "")
            model = str(out.get("model") or model_hint or name_hint)
            tokens_in = int(out.get("tokens_in") or estimate_tokens(prompt))
            tokens_out = int(out.get("tokens_out") or estimate_tokens(answer))
            latency_ms = float(out.get("latency_ms") or (time.perf_counter() - started) * 1000.0)
            cost, basis = cost_for(side_name, model, tokens_in, tokens_out)

            side = Side(
                model=model,
                answer=answer,
                latency_ms=round(latency_ms, 1),
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cost_usd=cost,
                ok=True,
                error="",
                meta={},
            )
            extra_meta = out.get("meta") or {}
            if isinstance(extra_meta, dict):
                side.meta.update(extra_meta)
            side.meta["adapter"] = name_hint
            side.meta["side"] = side_name
            side.meta["attempts"] = attempts
            side.meta["retries"] = max(0, int(retries))
            side.meta["cost_basis"] = basis
            if errors:
                side.meta["retry_errors"] = list(errors)
            return side
        except Exception as exc:  # noqa: BLE001 - 观测层必须吞掉一切
            errors.append(_clip_error(exc))

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return Side(
        model=model_hint,
        answer="",
        latency_ms=round(elapsed_ms, 1),
        tokens_in=0,
        tokens_out=0,
        cost_usd=0.0,
        ok=False,
        error=errors[-1] if errors else "unknown adapter failure",
        meta={
            "attempts": attempts,
            "errors": errors,
            "adapter": name_hint,
            "side": side_name,
            "retries": max(0, int(retries)),
        },
    )


# ---------------------------------------------------------------------------
# 决策 / 证书 / 结果标注
# ---------------------------------------------------------------------------


def decide(local: Side, cloud: Side, agreement: bool | None) -> str:
    """双跑决策。

    约定 decision ∈ {local_commit, escalate, local_commit_after_retry, skipped}：
      * 两侧都挂            -> skipped（本轮无可用答案）
      * 本地挂、云端在      -> escalate（只能升级）
      * 本地在、云端挂      -> local_commit（云端不可用作降级依据）
      * 都在且一致          -> local_commit（本地重试过则 after_retry）
      * 都在但不一致        -> escalate
    """
    if not local.ok and not cloud.ok:
        return "skipped"
    if not local.ok:
        return "escalate"
    if not cloud.ok:
        return "local_commit"
    if agreement:
        if int(local.meta.get("attempts", 1) or 1) > 1:
            return "local_commit_after_retry"
        return "local_commit"
    return "escalate"


def build_cert(
    local: Side,
    cloud: Side,
    agreement: bool | None,
    decision: str,
    mock: bool,
) -> dict[str, Any]:
    """P0 的 runner 证书：只填它真能判定的一致性，不伪造 schema/assert。"""
    notes: list[str] = []
    if agreement is None:
        notes.append("至少一侧无有效答案，无法做双跑一致性判定")
    elif agreement:
        notes.append("双跑答案一致")
    else:
        notes.append("双跑答案不一致 → 升级")
    attempts = int(local.meta.get("attempts", 1) or 1)
    if local.ok and attempts > 1:
        notes.append(f"本地重试 {attempts - 1} 次后成功")
    if not local.ok:
        notes.append(f"本地失败: {local.error}")
    if not cloud.ok:
        notes.append(f"云端失败: {cloud.error}")
    if mock:
        notes.append("mock 适配器：合成数据")
    notes.append("P0: schema/assert/entropy 由 helix.certs 负责，runner 只填 consistency")
    notes.append("本证书依赖云端（=双跑一致），**不构成自主**：判定本身就要调云端")

    return {
        "schema": None,
        "assert": None,
        "consistency": agreement,
        "entropy": None,
        "passed": decision in LOCAL_COMMIT,
        "notes": notes,
    }


def build_outcome(
    decision: str,
    local_correct: bool | None,
    cloud_correct: bool | None,
) -> dict[str, Any]:
    """结果标注。没有 gold 时正确性字段为 None，不伪造标签。"""
    accepted = decision in LOCAL_COMMIT
    if decision == "skipped":
        accepted = False

    if decision in LOCAL_COMMIT:
        verified = local_correct
    elif decision == "escalate":
        verified = cloud_correct
    else:
        verified = None

    escalation_was_needed: bool | None = None
    if local_correct is not None and cloud_correct is not None:
        escalation_was_needed = not local_correct
    elif local_correct is not None and decision == "escalate":
        escalation_was_needed = not local_correct

    return {
        "accepted": accepted,
        "verified_correct": verified,
        "local_correct": local_correct,
        "cloud_correct": cloud_correct,
        "escalation_was_needed": escalation_was_needed,
        "user_feedback": "",
    }


def _resolve_gold(task: Task, gold: str | None) -> str | None:
    if gold is not None:
        value = str(gold).strip()
        return value or None
    meta = task.meta if isinstance(task.meta, dict) else {}
    for key in ("gold", "expected", "reference"):
        value = meta.get(key)
        if value:
            return str(value)
    return None


# ---------------------------------------------------------------------------
# 单条双跑
# ---------------------------------------------------------------------------


def run_task(
    task: Task | str,
    local: Any,
    cloud: Any,
    *,
    retries: int = 1,
    gold: str | None = None,
    run_id: str = "",
) -> Trace:
    """跑一条任务，返回 Trace（纯计算，不落盘）。"""
    if isinstance(task, str):
        task = Task(text=task)
    if not isinstance(task, Task):
        raise TypeError(f"task 必须是 Task 或 str，得到 {type(task).__name__}")

    # P1 提示层：标签顺序偏置校正（离线校准、运行时零成本）。
    # 实测 n=70 上一处顺序改动值 +12.8pp，详见 helix/core/promptkit.py。
    # **只作用于本地侧**：顺序偏置是小模型特性，大模型反而被带累
    # （实测云端 99% → 87%），所以两侧用不同 prompt。
    prompt_local = apply_policy(task.text or "", skill=task.skill or "")
    prompt_cloud = task.text or ""
    gold_value = _resolve_gold(task, gold)

    started = time.perf_counter()
    local_side: Side | None = None
    cloud_side: Side | None = None
    infra_error = ""
    try:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="helix-runner") as pool:
            future_local = pool.submit(call_side, "local", local, prompt_local, retries)
            future_cloud = pool.submit(call_side, "cloud", cloud, prompt_cloud, retries)
            local_side = future_local.result()
            cloud_side = future_cloud.result()
    except Exception as exc:  # noqa: BLE001 - 线程池/系统级故障的最后防线
        infra_error = _clip_error(exc)

    if local_side is None:
        local_side = Side(
            model=getattr(local, "model", "") or "",
            ok=False,
            error=f"runner 线程故障: {infra_error}",
            meta={"attempts": 0, "errors": [infra_error]},
        )
    if cloud_side is None:
        cloud_side = Side(
            model=getattr(cloud, "model", "") or "",
            ok=False,
            error=f"runner 线程故障: {infra_error}",
            meta={"attempts": 0, "errors": [infra_error]},
        )

    wall_ms = (time.perf_counter() - started) * 1000.0

    agreement: bool | None = None
    if local_side.ok and cloud_side.ok:
        agreement = answers_agree(local_side.answer, cloud_side.answer)

    decision = decide(local_side, cloud_side, agreement)
    mock = bool(getattr(local, "is_mock", False) and getattr(cloud, "is_mock", False))

    local_correct = grade_answer(local_side.answer, gold_value) if local_side.ok else None
    cloud_correct = grade_answer(cloud_side.answer, gold_value) if cloud_side.ok else None

    trace = Trace(
        task=task,
        local=local_side,
        cloud=cloud_side,
        decision=decision,
        cert=build_cert(local_side, cloud_side, agreement, decision, mock),
        outcome=build_outcome(decision, local_correct, cloud_correct),
        meta={
            "pipeline": "helix.runner",
            "runner_version": RUNNER_VERSION,
            "run_id": run_id,
            "mock": mock,
            "agreement": agreement,
            "retries": max(0, int(retries)),
            "wall_ms": round(wall_ms, 1),
            "gold": gold_value,
            "kind": (task.meta or {}).get("kind") if isinstance(task.meta, dict) else None,
            "adapters": {
                "local": getattr(local, "name", ""),
                "cloud": getattr(cloud, "name", ""),
            },
        },
    )
    trace.meta["cert_cloud_free"] = False   # 双跑一致性证书依赖云端
    return trace


def emit_trace(trace: Trace, log_path: str | Path | None = None) -> Path:
    """写入 trace（必须走 helix.core.append_trace）。"""
    path = Path(log_path) if log_path else Path(TRACE_FILE)
    append_trace(trace, path)
    return path


def _crashed_trace(task: Task, local: Any, cloud: Any, exc: BaseException, run_id: str) -> Trace:
    """runner 自身崩溃时也落一条结构完整的 Trace。"""
    err = _clip_error(exc)
    side_local = Side(
        model=getattr(local, "model", "") or "",
        ok=False,
        error=f"runner 崩溃: {err}",
        meta={"attempts": 0, "errors": [err]},
    )
    side_cloud = Side(
        model=getattr(cloud, "model", "") or "",
        ok=False,
        error=f"runner 崩溃: {err}",
        meta={"attempts": 0, "errors": [err]},
    )
    return Trace(
        task=task,
        local=side_local,
        cloud=side_cloud,
        decision="skipped",
        cert={
            "schema": None,
            "assert": None,
            "consistency": None,
            "entropy": None,
            "passed": False,
            "notes": [f"runner 崩溃: {err}"],
        },
        outcome=build_outcome("skipped", None, None),
        meta={
            "pipeline": "helix.runner",
            "runner_version": RUNNER_VERSION,
            "run_id": run_id,
            "mock": False,
            "agreement": None,
            "retries": 0,
            "crash": err,
        },
    )


# ---------------------------------------------------------------------------
# 批量 / 汇总 / 导入
# ---------------------------------------------------------------------------


@dataclass
class BatchResult:
    run_id: str
    traces: list[Trace]
    summary: dict[str, Any]
    started_at: float
    finished_at: float


def run_batch(
    tasks: Iterable[Task | str],
    local: Any,
    cloud: Any,
    *,
    retries: int = 1,
    log_path: str | Path | None = None,
    write: bool = True,
    run_id: str | None = None,
    progress: Callable[[int, int, Trace], None] | None = None,
) -> BatchResult:
    """批量双跑：逐条写入（崩溃安全），单条失败只影响该条。"""
    task_list = [Task(text=t) if isinstance(t, str) else t for t in tasks]
    for t in task_list:
        if not isinstance(t, Task):
            raise TypeError(f"任务列表包含非 Task 元素: {type(t).__name__}")

    run_id = run_id or new_run_id()
    started_at = time.time()
    traces: list[Trace] = []
    total = len(task_list)

    for index, task in enumerate(task_list, 1):
        try:
            trace = run_task(task, local, cloud, retries=retries, run_id=run_id)
        except Exception as exc:  # noqa: BLE001 - 最后一道保险
            trace = _crashed_trace(task, local, cloud, exc, run_id)
        traces.append(trace)
        if write:
            emit_trace(trace, log_path)
        if progress is not None:
            try:
                progress(index, total, trace)
            except Exception:  # pragma: no cover - 打印失败不影响主流程
                pass

    finished_at = time.time()
    summary = summarize(traces)
    summary.update(
        {
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "wall_ms": round((finished_at - started_at) * 1000.0, 1),
            "traces_n": len(traces),
            "log_path": str(Path(log_path) if log_path else Path(TRACE_FILE)),
            "write": bool(write),
        }
    )
    return BatchResult(
        run_id=run_id,
        traces=traces,
        summary=summary,
        started_at=started_at,
        finished_at=finished_at,
    )


def summarize(traces: Sequence[Trace]) -> dict[str, Any]:
    """把一批 trace 压成可打印/可落盘的摘要（不替代 traces.jsonl 真源）。"""
    n = len(traces)
    decisions_counts = {d: 0 for d in DECISIONS}
    kinds: dict[str, int] = {}
    local_ok = cloud_ok = both_ok = agreement_n = 0
    local_graded = cloud_graded = 0
    local_hits = cloud_hits = 0
    cost_total = cost_local = cost_cloud = 0.0
    lat_local = lat_cloud = 0.0
    tokens_in = tokens_out = 0
    mock_count = 0

    for trace in traces:
        decisions_counts[trace.decision] = decisions_counts.get(trace.decision, 0) + 1
        if trace.local.ok:
            local_ok += 1
        if trace.cloud.ok:
            cloud_ok += 1
        if trace.local.ok and trace.cloud.ok:
            both_ok += 1
            if trace.meta.get("agreement") is True:
                agreement_n += 1

        local_correct = trace.outcome.get("local_correct")
        cloud_correct = trace.outcome.get("cloud_correct")
        if local_correct is not None:
            local_graded += 1
            local_hits += 1 if local_correct else 0
        if cloud_correct is not None:
            cloud_graded += 1
            cloud_hits += 1 if cloud_correct else 0

        cost_total += trace.local.cost_usd + trace.cloud.cost_usd
        cost_local += trace.local.cost_usd
        cost_cloud += trace.cloud.cost_usd
        lat_local += trace.local.latency_ms
        lat_cloud += trace.cloud.latency_ms
        tokens_in += trace.local.tokens_in + trace.cloud.tokens_in
        tokens_out += trace.local.tokens_out + trace.cloud.tokens_out
        if trace.meta.get("mock"):
            mock_count += 1

        kind = (trace.task.meta or {}).get("kind") if isinstance(trace.task.meta, dict) else None
        if kind:
            kinds[str(kind)] = kinds.get(str(kind), 0) + 1

    return {
        "traces_n": n,
        "decisions": decisions_counts,
        "local_ok": local_ok,
        "cloud_ok": cloud_ok,
        "local_errors": n - local_ok,
        "cloud_errors": n - cloud_ok,
        "both_ok": both_ok,
        "agreement_n": agreement_n,
        "agreement_rate": round(agreement_n / both_ok, 4) if both_ok else None,
        "graded_n": local_graded,
        "local_graded_n": local_graded,
        "cloud_graded_n": cloud_graded,
        "local_accuracy": round(local_hits / local_graded, 4) if local_graded else None,
        "cloud_accuracy": round(cloud_hits / cloud_graded, 4) if cloud_graded else None,
        "cost_total_usd": round(cost_total, 8),
        "cost_local_usd": round(cost_local, 8),
        "cost_cloud_usd": round(cost_cloud, 8),
        "avg_latency_ms": {
            "local": round(lat_local / n, 1) if n else 0.0,
            "cloud": round(lat_cloud / n, 1) if n else 0.0,
        },
        "tokens": {"in": tokens_in, "out": tokens_out},
        "kinds": kinds,
        "mock_traces": mock_count,
    }


def write_run_summary(result: BatchResult, run_dir: str | Path | None = None) -> Path:
    """把一次批量运行的摘要写到 data/runs/<run_id>.json。"""
    directory = Path(run_dir) if run_dir else Path(RUNS_DIR)
    path = directory / f"{result.run_id}.json"
    save_json(
        path,
        {
            "run_id": result.run_id,
            "started_at": result.started_at,
            "finished_at": result.finished_at,
            "summary": result.summary,
            "trace_ids": [t.trace_id for t in result.traces],
        },
    )
    return path


# ---------------------------------------------------------------------------
# 批量任务文件 / 既有日志导入
# ---------------------------------------------------------------------------


def load_tasks_file(path: str | Path) -> tuple[list[Task], list[dict[str, Any]]]:
    """读取 tasks 文件，支持 JSONL 或 JSON 数组。

    每行可以是：
      * 纯字符串（任务文本）
      * 对象 {"text"|"prompt": str, "task_id"?, "session_id"?, "skill"?, "gold"?, "meta"?}
    返回 (tasks, errors)；坏行只记录，不打断整个文件。
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"任务文件不存在: {p}")
    text = p.read_text(encoding="utf-8", errors="replace")
    tasks: list[Task] = []
    errors: list[dict[str, Any]] = []
    stripped = text.strip()

    def add_row(row: Any, lineno: int) -> None:
        if isinstance(row, str):
            if row.strip():
                tasks.append(Task(text=row, source="import"))
            else:
                errors.append({"line": lineno, "error": "空任务文本"})
            return
        if not isinstance(row, dict):
            errors.append({"line": lineno, "error": f"不支持的行类型 {type(row).__name__}"})
            return
        raw_text = row.get("text") or row.get("prompt") or row.get("task_text") or ""
        if not isinstance(raw_text, str) or not raw_text.strip():
            errors.append({"line": lineno, "error": "缺少 text/prompt 字段"})
            return
        meta = dict(row.get("meta") or {}) if isinstance(row.get("meta"), dict) else {}
        gold = row.get("gold") or row.get("expected") or row.get("reference")
        if gold and "gold" not in meta:
            meta["gold"] = str(gold)
        kind = row.get("kind") or row.get("task_type")
        if kind and "kind" not in meta:
            meta["kind"] = str(kind)
        kwargs: dict[str, Any] = {
            "text": raw_text,
            "session_id": str(row.get("session_id") or row.get("session") or "replay"),
            "source": str(row.get("source") or "import"),
            "skill": str(row.get("skill") or kind or ""),
            "meta": meta,
        }
        if row.get("task_id"):
            kwargs["task_id"] = str(row["task_id"])
        tasks.append(Task(**kwargs))

    if stripped.startswith("["):
        try:
            rows = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{p}: 非法 JSON 数组: {exc}") from exc
        if not isinstance(rows, list):
            raise ValueError(f"{p}: JSON 顶层必须是数组")
        for lineno, row in enumerate(rows, 1):
            add_row(row, lineno)
        return tasks, errors

    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            errors.append({"line": lineno, "error": "非法 JSON"})
            continue
        add_row(row, lineno)
    return tasks, errors


def ingest_file(
    path: str | Path,
    *,
    log_path: str | Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """把既有 traces 日志导入主日志，按 trace_id 去重。

    容错：坏行/非 trace 记录只计数，绝不中断导入。
    """
    src = Path(path)
    if not src.exists():
        raise FileNotFoundError(f"导入文件不存在: {src}")
    target = Path(log_path) if log_path else Path(TRACE_FILE)

    existing: set[str] = set()
    if target.exists():
        try:
            existing = {t.trace_id for t in iter_traces(target)}
        except Exception:  # pragma: no cover - 目标日志损坏时尽力而为
            existing = set()

    counts: dict[str, Any] = {
        "file": str(src),
        "target": str(target),
        "dry_run": bool(dry_run),
        "lines": 0,
        "imported": 0,
        "duplicates": 0,
        "invalid": 0,
        "errors": [],
    }

    # 先整体读入：即使 src == target 也不会边读边写导致死循环
    text = src.read_text(encoding="utf-8", errors="replace")
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        counts["lines"] += 1
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            counts["invalid"] += 1
            counts["errors"].append({"line": lineno, "error": "非法 JSON"})
            continue
        if isinstance(row, dict) and isinstance(row.get("trace"), dict):
            row = row["trace"]
        if not isinstance(row, dict) or not any(k in row for k in ("task", "local", "cloud")):
            counts["invalid"] += 1
            counts["errors"].append({"line": lineno, "error": "不是 Trace 记录"})
            continue
        try:
            trace = Trace.from_dict(row)
        except Exception as exc:  # noqa: BLE001
            counts["invalid"] += 1
            counts["errors"].append({"line": lineno, "error": _clip_error(exc, 200)})
            continue
        if trace.trace_id in existing:
            counts["duplicates"] += 1
            continue
        if not dry_run:
            append_trace(trace, target)
        existing.add(trace.trace_id)
        counts["imported"] += 1

    counts["errors"] = counts["errors"][:20]
    return counts
