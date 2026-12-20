#!/usr/bin/env python3
"""用真实会话载荷构造标定语料。

为什么要这一步：`calibrate_tiles.py` 原来用的语料是 `[debug] step=... ` 重复 300 行——
**过度可压缩**，测出的 `middle`/`scp` 收益必然虚高。真实工具输出（文件内容、bash 输出、
代码片段、报错栈）的可压缩性差得多，收益会明显下降。

## 数据来源

`~/.dsh/sessions/**/session.v4.jsonl.zstd` —— 真实 agent 会话。事件流的真实结构（实测）：

* `user/message`：`data.content[]` 是部件数组（`{type:"text", text:...}`），
  `data.source.kind` 区分人类输入（`user`）与 harness 注入
  （`time-context` / `runtime-context` / `skill-catalog` / `agent-message` …）。
* `assistant/message`：`data.message.content[]` 里有 `reasoning` / `text` / `tool-call`
  （`{type:"tool-call", id, name, arguments}`）。
* `tool/result`：**内容不在 `data.content` / `data.result` / `data.output`，而在
  `data.message.content[]`**，并且 `data.message.toolCallId` 指回 `tool-call.id`
  ——早期版本按前三种字段取，所以只抽到 assistant、工具段数为 0。

实测分布（55 条会话）：工具输出 3162 段 / 总计 7.1MB / 中位 330 字符 /
p90 4754 / max 49932；`user/message` 863 条中只有 236 条是真人类输入。

## 组装方式（比"拼装"更忠实：重放真实窗口）

日志里没有直接存"每次请求的完整 messages 数组"，但事件流按 seq 是有序的：
把 `user/message`→role=user、`assistant/message`→role=assistant(+tool_calls)、
`tool/result`→role=tool 重建成序列后，**任意一条 assistant/message 之前的消息前缀，
就等价于产生它的那次请求的输入**。因此这里直接从那批前缀里切窗口：

* 窗口必须从一条 `user` 消息开始（切在自然轮次边界上）；
* 窗口里每条 `tool` 消息都必须能在前面找到 id 匹配的 `tool_calls`
  （否则真实请求本身就不合法，丢弃）;
* 每个规模档（3/12/30/50 条）取**字符数居中**的那个窗口，并限制最低工具段数，
  避免"中位窗口恰好没有工具输出"这种不代表该规模的样本。

每行都带 `source: real_session_window` 与来源会话文件名，宁可不写也不编造假载荷。

用法：
  python3 -m helix.tools.build_calib_corpus
  python3 -m helix.tools.build_calib_corpus --max-sessions 55 --out helix/data/raw/calib_real.jsonl
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.core import DATA_DIR, ensure_dirs  # noqa: E402

SESSIONS_ROOT = Path.home() / ".dsh" / "sessions"
OUT = DATA_DIR / "raw" / "calib_real.jsonl"

#: 规模分档（按字符数上界）——只用于报告分组，不影响抽样：抽样是**均匀**的，
#: 因此各样本权重相等，加权均值就是真实请求分布下的期望收益。
BUCKETS: list[tuple[int, str]] = [(8_000, "短"), (32_000, "中"), (128_000, "长")]
BUCKET_BIG = "超大"

#: 单段工具结果上限（实测 max 49932；超过 40K 的样本会把窗口字符数拉成离群值）
MAX_TOOL_CHARS = 40_000


def _iter_events(zst: Path):
    try:
        out = subprocess.run(["zstd", "-dc", str(zst)], capture_output=True,
                             timeout=120, check=False)
    except Exception:  # noqa: BLE001
        return
    if out.returncode != 0:
        return
    for raw in out.stdout.decode("utf-8", "replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            ev = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(ev, dict):
            yield ev


def _text_of(content) -> str:
    """部件数组 → 纯文本（只取 type=text 的部分）。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for p in content:
        if isinstance(p, dict) and p.get("type") == "text":
            parts.append(str(p.get("text") or ""))
        elif isinstance(p, str):
            parts.append(p)
    return "\n".join(x for x in parts if x)


def session_messages(zst: Path) -> list[dict]:
    """把一条会话的事件流重建成 OpenAI chat messages 序列。

    只保留真正会进请求的部分：assistant 的 `reasoning` 部件不回放，丢弃。
    """
    msgs: list[dict] = []
    for ev in _iter_events(zst):
        t = ev.get("type") or ""
        data = ev.get("data")
        if not isinstance(data, dict):
            continue

        if t == "user/message":
            txt = _text_of(data.get("content"))
            if txt.strip():
                kind = ((data.get("source") or {}).get("kind")) or "user"
                msgs.append({"role": "user", "content": txt, "_kind": kind})

        elif t == "assistant/message":
            m = data.get("message")
            if not isinstance(m, dict):
                continue
            content = m.get("content")
            txt = _text_of(content)
            calls = []
            if isinstance(content, list):
                for p in content:
                    if isinstance(p, dict) and p.get("type") == "tool-call":
                        calls.append({"id": p.get("id") or "",
                                      "type": "function",
                                      "function": {"name": p.get("name") or "tool",
                                                   "arguments": p.get("arguments") or "{}"}})
            if not txt and not calls:
                continue          # 只有 reasoning 的消息不构成请求内容
            msg: dict = {"role": "assistant", "content": txt}
            if calls:
                msg["tool_calls"] = calls
            msgs.append(msg)

        elif t == "tool/result":
            m = data.get("message")
            if not isinstance(m, dict):
                continue
            txt = _text_of(m.get("content"))
            if txt is None:
                continue
            cid = m.get("toolCallId") or ((m.get("source") or {}).get("callId")) or ""
            txt = txt[:MAX_TOOL_CHARS]
            entry: dict = {"role": "tool", "content": txt}
            if cid:
                entry["tool_call_id"] = cid
            msgs.append(entry)

    return msgs


def _strip_meta(msgs: list[dict]) -> list[dict]:
    """去掉内部标记字段，只留 OpenAI 合法字段。"""
    out = []
    for m in msgs:
        out.append({k: v for k, v in m.items() if not k.startswith("_")})
    return out


def _valid_tool_linkage(msgs: list[dict]) -> bool:
    """窗口内每条 tool 消息都必须有前序 assistant.tool_calls 里的 id 对应。"""
    open_ids: set[str] = set()
    for m in msgs:
        if m["role"] == "assistant":
            open_ids = {c.get("id") for c in (m.get("tool_calls") or []) if c.get("id")}
        elif m["role"] == "tool":
            cid = m.get("tool_call_id")
            if not cid or cid not in open_ids:
                return False
    return True


def _chars(msgs: list[dict]) -> int:
    return sum(len(str(m.get("content") or "")) for m in msgs)


def _prefix_index(msgs: list[dict]) -> list[tuple[int, int, int]]:
    """枚举"真实一次请求"的输入：`(start, end, chars)`。

    一次请求的输入就是**该条 assistant 消息之前的完整历史**（agent 会话每轮都重发全史）。
    起点取会话第一条 user 消息（去掉开头的悬挂片段），`chars` 是该前缀的字符数。
    这些前缀构成真实请求长度分布的样本。
    """
    acc = [0]
    for m in msgs:
        acc.append(acc[-1] + len(str(m.get("content") or "")))
    out: list[tuple[int, int, int]] = []
    first_user: int | None = None
    for i, m in enumerate(msgs):
        if m["role"] == "user" and first_user is None:
            first_user = i
        if m["role"] == "assistant" and first_user is not None and i - first_user >= 2:
            out.append((first_user, i, acc[i] - acc[first_user]))
    return out


def _bucket(chars: int) -> str:
    for lim, name in BUCKETS:
        if chars < lim:
            return name
    return BUCKET_BIG


def collect_tools(max_sessions: int) -> list[dict]:
    """从 `request/header` 事件里取真实的工具 schema 列表（取见到的最长一版）。

    **这是之前整轮标定都漏掉的大头**：真实请求每次都带 72 个工具 schema、
    共 53,885 字符（≈28K token）。语料里没有 `tools`，`shrink_tools`/`tools_off`
    就永远测出 0 收益，看上去像"这两个瓦片没用"，实际是语料没有可压的东西。
    """
    best: list[dict] = []
    files = sorted(SESSIONS_ROOT.rglob("session.v4.jsonl.zstd"))[:max_sessions]
    for f in files:
        for ev in _iter_events(f):
            if (ev.get("type") or "") != "request/header":
                continue
            hdr = (ev.get("data") or {}).get("header") or {}
            tools = hdr.get("tools")
            if isinstance(tools, list) and len(tools) > len(best):
                best = tools
        if best:
            break                 # 拿到一版完整的即可，不必扫全部会话
    return best


def build(max_sessions: int, sample: int, seed: int) -> list[dict]:
    files = sorted(SESSIONS_ROOT.rglob("session.v4.jsonl.zstd"))[:max_sessions]
    if not files:
        return []

    all_msgs: list[tuple[Path, list[dict]]] = []
    for f in files:
        ms = session_messages(f)
        if len(ms) >= 4:
            all_msgs.append((f, ms))
    print(f"会话文件 {len(files)} 条，重建出 messages 的 {len(all_msgs)} 条；"
          f"总消息 {sum(len(m) for _, m in all_msgs)} 条")

    roles: dict[str, int] = {}
    for _, ms in all_msgs:
        for m in ms:
            roles[m["role"]] = roles.get(m["role"], 0) + 1
    print(f"角色分布：{roles}")
    tool_chars = sorted(len(m["content"]) for _, ms in all_msgs
                        for m in ms if m["role"] == "tool")
    if tool_chars:
        print(f"原始工具输出：n={len(tool_chars)} 中位={statistics.median(tool_chars):.0f} "
              f"max={tool_chars[-1]}")

    # 全部真实请求前缀
    idx: list[tuple[int, int, int, int]] = []     # (会话下标, start, end, chars)
    for si, (_, ms) in enumerate(all_msgs):
        for start, end, chars in _prefix_index(ms):
            idx.append((si, start, end, chars))
    if not idx:
        return []
    pc = sorted(x[3] for x in idx)
    q = lambda p: pc[min(len(pc) - 1, int(p * (len(pc) - 1)))]  # noqa: E731
    print(f"真实请求（assistant 前的完整历史前缀）n={len(pc)}："
          f"p10={q(.1)} p25={q(.25)} 中位={q(.5)} p75={q(.75)} p90={q(.9)} max={pc[-1]} 字符")

    k = min(sample, len(idx))
    picks = random.Random(seed).sample(idx, k)
    tools = collect_tools(max_sessions)
    tool_chars = len(json.dumps(tools, ensure_ascii=False)) if tools else 0
    if tools:
        print(f"真实工具 schema：{len(tools)} 个 / {tool_chars} 字符（每次请求都带）")
    else:
        print("⚠ 没找到 request/header 里的 tools —— shrink_tools/tools_off 将测不出收益",
              file=sys.stderr)

    rows: list[dict] = []
    for si, start, end, chars in picks:
        f, ms = all_msgs[si]
        win = _strip_meta(ms[start:end])
        if not _valid_tool_linkage(win):
            print(f"  跳过工具链不完整的前缀（{f.parent.name[:12]} #{end}）", file=sys.stderr)
            continue
        rows.append({
            "label": _bucket(chars),
            "source": "real_request_prefix",
            "source_session": f.parent.name[:12],
            "n_messages": len(win),
            "n_tool": sum(1 for m in win if m["role"] == "tool"),
            "chars": chars,
            "tools_chars": tool_chars,
            "weight": round(1.0 / k, 6),
            "messages": win,
            "tools": tools,
        })

    by_bucket: dict[str, int] = {}
    for r in rows:
        by_bucket[r["label"]] = by_bucket.get(r["label"], 0) + 1
    print(f"抽样 {len(rows)}/{k} 条，分档：{by_bucket}（等权，权重 1/{k}）")
    for r in rows:
        print(f"  {r['label']:3s} {r['n_messages']:>4} 条 / {r['chars']:>7} 字符 / "
              f"{r['n_tool']:>3} 工具段 / {r['source_session']}")
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-sessions", type=int, default=60)
    ap.add_argument("--sample", type=int, default=24,
                    help="从真实请求前缀里均匀抽多少条（等权，加权均值=真实期望收益）")
    ap.add_argument("--seed", type=int, default=20260214)
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()
    ensure_dirs()

    rows = build(args.max_sessions, args.sample, args.seed)
    if not rows:
        print("没有构造出任何语料——检查 ~/.dsh/sessions 是否存在", file=sys.stderr)
        return 2

    p = Path(args.out)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"\n写入 {p}（{len(rows)} 条真实请求）")
    for r in rows:
        print(f"  {r['label']:3s} {len(r['messages']):>4} 条 / {r['chars']:>7} 字符 / "
              f"{r['n_tool']:>3} 工具段")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
