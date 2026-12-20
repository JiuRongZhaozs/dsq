#!/usr/bin/env python3
"""从 DSH 会话日志抽取真实用户任务，产出 P0 分析用的任务集。

会话日志: ~/.dsh/sessions/<workspace>/<session>/session.v4.jsonl.zstd
用户输入出现在两类事件里:
  * type == "user/message"        （新式）
  * type == "agent/inbox/spliced" （data.inserted[].role == "user"）

输出: data/raw/tasks_real.jsonl
  每行 {task_id, ts, session_id, text, source, meta}

用法:
  python3 -m helix.tools.extract_sessions                # 全量
  python3 -m helix.tools.extract_sessions --min-chars 8  # 过滤过短
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.core import DATA_DIR, ensure_dirs  # noqa: E402

SESSIONS_ROOT = Path.home() / ".dsh" / "sessions"
OUT_DIR = DATA_DIR / "raw"
OUT_FILE = OUT_DIR / "tasks_real.jsonl"

# 系统注入的提示词/环境块，不是真实用户任务
_NOISE_PREFIXES = (
    "<system-reminder>",
    "<user_info>",
    "<tool_result>",
    "<skill_content>",
    "You are an AI agent",
    "The following information describes",
    "The user changed the approval policy",
    "The user changed",
    "background job ",
    "Base directory for this skill",
    "## Your task",
    "Tool result",
    "{",
    "[",
)

_AGENT_MSG_RE = re.compile(r"^Agent\s+\S+\s+sent a message", re.I)

# 日志里可能夹带凭据，落盘前一律打码
_SECRET_PATTERNS = [
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "github_pat_<REDACTED>"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "gh*_<REDACTED>"),
    (re.compile(r"sk-[A-Za-z0-9]{20,}"), "sk-<REDACTED>"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AKIA<REDACTED>"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{24,}"), "Bearer <REDACTED>"),
]


def _redact(text: str) -> str:
    for rx, rep in _SECRET_PATTERNS:
        text = rx.sub(rep, text)
    return text


def _iter_lines(zst_path: Path):
    try:
        out = subprocess.run(
            ["zstd", "-dc", str(zst_path)],
            capture_output=True, timeout=60, check=False,
        )
    except Exception:
        return
    if out.returncode != 0:
        return
    for raw in out.stdout.decode("utf-8", "replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            yield json.loads(raw)
        except json.JSONDecodeError:
            continue


def _texts_from_content(content) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for p in content:
        if isinstance(p, str):
            parts.append(p)
        elif isinstance(p, dict) and p.get("type") == "text":
            parts.append(str(p.get("text") or ""))
    return "\n".join(x for x in parts if x)


def _looks_like_user_task(text: str) -> bool:
    t = text.strip()
    if len(t) < 4:
        return False
    if _AGENT_MSG_RE.match(t):
        return False
    return not any(t.startswith(p) for p in _NOISE_PREFIXES)


def _walk_for_user(node, out: list[str]) -> None:
    """递归找出所有 role=user 的文本块（兼容不同事件形态）。

    关键：必须按 source.kind 过滤。agent / subagent / system 发出的消息
    在日志里同样是 role=user，但那是"发给模型的"，不是用户自己说的一句话。
    混进来会让 rho_rep 完全失真（我们踩过）。
    """
    if isinstance(node, dict):
        if node.get("role") == "user" and "content" in node:
            kind = (node.get("source") or {}).get("kind")
            if kind in (None, "user"):
                txt = _texts_from_content(node["content"])
                if txt:
                    out.append(txt)
        for v in node.values():
            _walk_for_user(v, out)
    elif isinstance(node, list):
        for v in node:
            _walk_for_user(v, out)


def extract(min_chars: int = 6) -> list[dict]:
    ensure_dirs()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    seen: set[str] = set()
    files = sorted(SESSIONS_ROOT.rglob("session.v4.jsonl.zstd"))
    for f in files:
        session_id = f.parent.name
        texts: list[str] = []
        for ev in _iter_lines(f):
            etype = ev.get("type")
            ts = (ev.get("time") or ev.get("data", {}).get("time")
                  or ev.get("createdAt") or 0)
            if etype in ("user/message", "agent/inbox/spliced"):
                _walk_for_user(ev, texts)
                ts_marker = ts
            else:
                ts_marker = ts
            if not texts:
                continue
            for txt in texts:
                t = _redact(txt.strip())
                if len(t) < min_chars or not _looks_like_user_task(t):
                    continue
                h = hashlib.blake2b(t.encode("utf-8"), digest_size=10).hexdigest()
                if h in seen:
                    continue
                seen.add(h)
                rows.append({
                    "task_id": h,
                    "ts": float(ts_marker or 0) / 1000.0 if ts_marker and ts_marker > 1e11 else float(ts_marker or 0),
                    "session_id": session_id,
                    "text": t,
                    "source": "dsh_session",
                    "meta": {"file": str(f)},
                })
            texts.clear()
    rows.sort(key=lambda r: r["ts"])
    with open(OUT_FILE, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description="从 DSH 会话日志抽取真实用户任务")
    ap.add_argument("--min-chars", type=int, default=6)
    ap.add_argument("--out", default=str(OUT_FILE))
    args = ap.parse_args()

    rows = extract(min_chars=args.min_chars)
    print(f"会话文件: {len(list(SESSIONS_ROOT.rglob('session.v4.jsonl.zstd')))}")
    print(f"抽出任务: {len(rows)}")
    print(f"写入: {args.out}")
    if rows:
        avg = sum(len(r['text']) for r in rows) / len(rows)
        print(f"平均长度: {avg:.0f} 字")
        print("\n--- 前 5 条样例 ---")
        for r in rows[:5]:
            print(f"  [{r['task_id'][:8]}] {r['text'][:90].replace(chr(10),' ')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
