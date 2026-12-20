"""工具结果缓存：同一 (tool, args) 的输出只回传一次。

来源：dsh-ago `docs/PROTOCOL-SCP.md` §5「工具结果按 (tool, args-hash) 缓存，
重复调用不再回传云端」。这是 agent 会话里最大的浪费点——一个循环里
`read_log`/`dump_config` 被调十次，十份同样的 1.5KB 输出会把上下文撑爆。

## 做两件事

1. **请求内去重**（默认开，最安全）：同一请求里第 2 次出现的相同工具输出，
   替换成 `[…与上文第 N 条工具输出相同，已省略 X 字]`。云端仍然看得到第一次的完整内容，
   所以**语义无损**——它要的信息还在上下文里。
2. **跨请求缓存**（进程级 LRU+TTL）：供 `lookup()` 用。**不自动替换**，
   因为跨请求时云端可能已经看不到那份输出了（换会话/被裁掉），静默替换会丢信息。
   要用必须显式调用。

## 为什么默认只做请求内去重

跨请求替换看着更省，但它有个隐蔽风险：**你不知道云端当前的上下文里还有没有那份输出**。
剪枝（`tools` 瓦片）和中间压缩都可能已经把第一次的输出删掉了。此时"省略重复"就变成了
"彻底丢失"。所以跨请求那层只提供查询，不自动改写。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

#: 省略标记（可被测试与下游识别）
OMIT_MARKER = "[…与上文第 {ref} 条工具输出相同，已省略 {saved} 字]"

#: 短输出不去重（几十字的重复不占地方，改了反而增加噪声）
MIN_DEDUPE_CHARS = 240


@dataclass
class DedupeStats:
    total_tool_msgs: int = 0
    deduped: int = 0
    chars_before: int = 0
    chars_after: int = 0

    @property
    def saved_chars(self) -> int:
        return max(0, self.chars_before - self.chars_after)

    @property
    def ratio(self) -> float:
        return (self.saved_chars / self.chars_before) if self.chars_before else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"total_tool_msgs": self.total_tool_msgs, "deduped": self.deduped,
                "chars_before": self.chars_before, "chars_after": self.chars_after,
                "saved_chars": self.saved_chars, "ratio": round(self.ratio, 4)}


def _canon(obj: Any) -> str:
    """参数规范化：键排序 + 紧分隔，保证同样的参数得到同样的哈希。

    字符串会先尝试按 JSON 解析——因为工具参数在协议里可能是
    `'{"a":1}'`（字符串）或 `{"a":1}`（对象），两者必须视为同一个键。
    """
    if isinstance(obj, str):
        t = obj.strip()
        if t[:1] in ("{", "["):
            try:
                obj = json.loads(t)
            except (json.JSONDecodeError, ValueError):
                pass
    try:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(obj)


def fingerprint(name: str, args: Any) -> str:
    raw = f"{name}\x00{_canon(args)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _tool_name_from_call(tc: dict[str, Any]) -> tuple[str, Any]:
    fn = (tc or {}).get("function") or {}
    name = str(fn.get("name") or "")
    raw_args = fn.get("arguments")
    args: Any = raw_args
    if isinstance(raw_args, str):
        try:
            args = json.loads(raw_args)
        except (json.JSONDecodeError, ValueError):
            args = raw_args
    return name, args


class ToolResultCache:
    """进程级 LRU + TTL；请求内去重由 `dedupe()` 完成。"""

    def __init__(self, *, max_entries: int = 256, ttl_s: float = 1800.0) -> None:
        self.max_entries = max_entries
        self.ttl_s = ttl_s
        self._data: dict[str, tuple[str, float]] = {}
        self.hits = 0
        self.misses = 0

    # -- 缓存层 --------------------------------------------------------
    def _evict(self) -> None:
        now = time.time()
        stale = [k for k, (_, ts) in self._data.items() if now - ts > self.ttl_s]
        for k in stale:
            self._data.pop(k, None)
        while len(self._data) > self.max_entries:
            oldest = min(self._data.items(), key=lambda kv: kv[1][1])[0]
            self._data.pop(oldest, None)

    def remember(self, name: str, args: Any, content: str) -> str:
        key = fingerprint(name, args)
        self._data[key] = (content, time.time())
        self._evict()
        return key

    def lookup(self, name: str, args: Any) -> str | None:
        key = fingerprint(name, args)
        item = self._data.get(key)
        if item is None:
            self.misses += 1
            return None
        content, ts = item
        if time.time() - ts > self.ttl_s:
            self._data.pop(key, None)
            self.misses += 1
            return None
        self.hits += 1
        return content

    def stats(self) -> dict[str, Any]:
        return {"entries": len(self._data), "hits": self.hits, "misses": self.misses,
                "max_entries": self.max_entries, "ttl_s": self.ttl_s}

    def clear(self) -> None:
        self._data.clear()
        self.hits = self.misses = 0


# ---------------------------------------------------------------- 请求内去重

def dedupe(messages: Sequence[dict[str, Any]], *,
           min_chars: int = MIN_DEDUPE_CHARS,
           cache: ToolResultCache | None = None) -> tuple[list[dict[str, Any]], DedupeStats]:
    """同一请求里第二次出现的相同工具输出 → 替换成省略标记。

    返回 (新 messages, 统计)。**不改动入参**。
    """
    stats = DedupeStats()
    out: list[dict[str, Any]] = []
    #: call_id -> (name, args)
    call_meta: dict[str, tuple[str, Any]] = {}
    #: fingerprint -> (第一次出现的消息序号, 那次的原文)
    #:
    #: **必须记原文**：旧实现只按 `(name, args)` 判重，等于假设"同名同参 = 同结果"。
    #: 这个假设是错的：`read_log` 读不同时间段、`bash ls` 在文件变化后重跑，
    #: 参数一样而内容完全不同。按 (name,args) 判重会**把不同的输出当成重复删掉**，
    #: 静默丢掉上下文里的事实（实测：6 段不同日志被压成 1 段，needle 正好在其中）。
    seen: dict[str, tuple[int, str]] = {}

    for msg in messages or []:
        m = dict(msg or {})
        role = str(m.get("role") or "")

        if role == "assistant":
            for tc in (m.get("tool_calls") or []):
                cid = str((tc or {}).get("id") or "")
                if cid:
                    call_meta[cid] = _tool_name_from_call(tc)
            out.append(m)
            continue

        if role != "tool":
            out.append(m)
            continue

        stats.total_tool_msgs += 1
        content = str(m.get("content") or "")
        stats.chars_before += len(content)

        cid = str(m.get("tool_call_id") or "")
        meta = call_meta.get(cid)
        if meta is None:
            out.append(m)
            stats.chars_after += len(content)
            continue

        name, args = meta
        if cache is not None:
            cache.remember(name, args, content)

        fp = fingerprint(name, args)
        hit = seen.get(fp)
        if len(content) >= min_chars and hit is not None and hit[1] == content:
            # 只有**内容完全相同**才算重复
            ref = hit[0]
            marker = OMIT_MARKER.format(ref=ref, saved=len(content))
            m = dict(m)
            m["content"] = marker
            out.append(m)
            stats.deduped += 1
            stats.chars_after += len(marker)
            continue

        if hit is None:
            seen[fp] = (len(out) + 1, content)   # 1-based 序号，方便人读
        out.append(m)
        stats.chars_after += len(content)

    return out, stats


# ---------------------------------------------------------------- 便捷

def dedupe_request(messages: Sequence[dict[str, Any]], *,
                   cache: ToolResultCache | None = None,
                   min_chars: int = MIN_DEDUPE_CHARS
                   ) -> tuple[list[dict[str, Any]], DedupeStats]:
    return dedupe(messages, min_chars=min_chars, cache=cache)
