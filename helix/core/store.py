"""JSONL 存储：追加写 + 容错读 + 原子 JSON。

设计约束:
  * 只追加，不重写 traces.jsonl（崩溃安全、可 tail）
  * 读的时候跳过坏行，绝不因为一行损坏丢掉整个日志
  * 单设备单写者，所以不需要任何并发同步原语
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterator

from .config import TRACE_FILE, ensure_dirs
from .schema import Trace


def append_jsonl(path: str | Path, obj: dict[str, Any] | str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    with open(p, "a", encoding="utf-8") as f:
        f.write(line.rstrip("\n") + "\n")
        f.flush()
        os.fsync(f.fileno())


def iter_jsonl(path: str | Path) -> Iterator[dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        return
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        for ln, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                # 坏行直接跳过：观测层永远不能崩
                continue


def append_trace(trace: Trace, path: str | Path | None = None) -> None:
    ensure_dirs()
    append_jsonl(path or TRACE_FILE, trace.to_json())


def iter_traces(path: str | Path | None = None) -> Iterator[Trace]:
    for d in iter_jsonl(path or TRACE_FILE):
        try:
            yield Trace.from_dict(d)
        except Exception:
            continue


def load_traces(path: str | Path | None = None) -> list[Trace]:
    return list(iter_traces(path))


def save_json(path: str | Path, obj: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load_json(path: str | Path, default: Any = None) -> Any:
    p = Path(path)
    if not p.exists():
        return default
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default
