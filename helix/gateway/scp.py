"""DSH-SCP v0.1 —— 本地⇄云端共享上下文协议（Python 实现）。

规范来源：dsh-ago `docs/PROTOCOL-SCP.md`（200 行），插件 `plugin/dshago-context-curator/index.js`。
本文件按原规范逐条实现，并保留原文档的实测结论作为注释，便于对照。

## 协议帧

一次云端调用**只发两条消息**：

    {"scp": 1,
     "messages": [{"role":"system","content":"<稳定前缀>"},
                  {"role":"user",  "content":"<增量包>"}],
     "tools": [...原样透传...]}

### 稳定前缀（跨轮不变 → 命中云端 context cache）

    ## 系统
    <system prompt（可多条合并）>
    ## 可用工具
    bash,read,write,...          # 只放名字与顺序，跨轮稳定
    ## 事实表
    - /data/local/tmp = 路径
    - X9-ALPHA = 标识
    - 预算每月不超过5美元 = 约束
    （**按 key 排序，最多 40 条** —— 字节级稳定是缓存命中的前提）

### 增量包（只发变化）

    ## 历史要点
    <本地模型压缩的 ≤200 字要点>
    ## 当前任务
    <本轮用户消息原文>

## 两种模式（原文档的实测数据）

| 模式 | prompt_tokens（基线 763） | 耗时 | 早期事实 |
|---|---|---|---|
| facts-only（不跑本地摘要） | **95（8.0×）** | 0.3 s | ✓ |
| summary（本地 7B 摘要） | 267（2.9×） | 41.3 s | ✓ |
| 规则摘要（对照，已弃用） | 199（3.8×） | 1.1 s | **✗ 丢失** |

> **结构性结论**：SCP 之所以能到 8×，不是因为"压得更狠"，而是因为
> **不压缩叙述，直接丢掉历史、只留结构化事实 + 当前任务**。
> 而且事实表按 key 排序 → 稳定前缀字节不变 → 云端 prefix cache 持续命中。
> 这与"在历史里做摘要"是两条根本不同的路线：摘要每轮都变（缓存失效），
> 事实表只在出现新事实时才变。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

#: 协议版本。缺省时调用方应退回普通 messages（向后兼容）。
SCP_VERSION = 1

#: 稳定前缀里事实表的上限（原规范：最多 40 条）
MAX_FACTS = 40

#: 事实表在稳定前缀中的分隔格式
_FACT_LINE = "- {key} = {kind}"


# ---------------------------------------------------------------- 事实抽取

_PATH_RE = re.compile(r"(/[A-Za-z0-9_./-]{2,})")
#: 标识：支持数字前缀（原文档提到"标识已支持数字前缀（X9-ALPHA）"）
_ID_RE = re.compile(r"\b([A-Z0-9]{1,8}-[A-Z0-9]{2,})\b")
_VALUE_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(GB|MB|美元|USD|秒|ms|分钟|小时|核|层|次|条)")
_CONSTRAINT_RE = re.compile(r"(预算|上限|延迟|内存|超时|阈值|必须|不能|禁止|不超过|最多)[^，。；\n]{0,20}")
_DECISION_RE = re.compile(r"(决定|结论|采用|选择|方案)[^，。；\n]{0,24}")

FACT_KINDS = ("路径", "标识", "数值", "约束", "决策")


def extract_facts(text: str) -> dict[str, str]:
    """从文本里抽五类事实，返回 {key: kind}。与 dsh-ago `factsOf()` 同口径。"""
    facts: dict[str, str] = {}
    for m in _PATH_RE.findall(text or ""):
        facts[m] = "路径"
    for m in _ID_RE.findall(text or ""):
        facts[m] = "标识"
    for m in _VALUE_RE.finditer(text or ""):
        s = m.group(0).strip()
        if len(s) <= 24:
            facts[s] = "数值"
    for m in _CONSTRAINT_RE.finditer(text or ""):
        s = m.group(0).strip()
        if 4 <= len(s) <= 40:
            facts[s] = "约束"
    for m in _DECISION_RE.finditer(text or ""):
        s = m.group(0).strip()
        if 4 <= len(s) <= 44:
            facts[s] = "决策"
    return facts


def merge_facts(base: dict[str, str], incoming: dict[str, str],
                *, max_facts: int = MAX_FACTS) -> dict[str, str]:
    """合并事实表；**按 key 排序**并截断。

    排序是协议硬要求：稳定前缀必须字节级稳定，否则云端 prefix cache 失效。
    """
    merged = dict(base or {})
    for k, v in (incoming or {}).items():
        if k not in merged:
            merged[k] = v
    items = sorted(merged.items(), key=lambda kv: kv[0])[:max_facts]
    return dict(items)


def render_facts(facts: dict[str, str]) -> str:
    if not facts:
        return ""
    items = sorted((facts or {}).items(), key=lambda kv: kv[0])
    return "\n".join(_FACT_LINE.format(key=k, kind=v) for k, v in items)


# ---------------------------------------------------------------- 帧

@dataclass
class ScpFrame:
    """协议帧。`messages` 严格两条，`tools` 原样透传。"""

    messages: list[dict[str, str]]
    tools: list[dict[str, Any]] = field(default_factory=list)
    version: int = SCP_VERSION
    facts_only: bool = False
    stable_chars: int = 0
    delta_chars: int = 0
    prefix_hash: str = ""

    def to_payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {"scp": self.version, "messages": self.messages}
        if self.tools:
            out["tools"] = self.tools
        return out

    def meta(self) -> dict[str, Any]:
        return {"scp": self.version, "facts_only": self.facts_only,
                "stable_chars": self.stable_chars, "delta_chars": self.delta_chars,
                "prefix_hash": self.prefix_hash}


# ---------------------------------------------------------------- 哈希与稳定性

def _role(m: Any) -> str:
    """同时支持 dataclass 对象与 dict（协议层会被两种调用方式喂数据）。"""
    if isinstance(m, dict):
        return str(m.get("role") or "")
    return str(getattr(m, "role", "") or "")


def _content(m: Any) -> str:
    if isinstance(m, dict):
        return str(m.get("content") or "")
    return str(getattr(m, "content", "") or "")


def _fnv1a32(s: str) -> str:
    """FNV-1a 32 位（与原插件 `_hash` 同算法，跨进程确定）。"""
    h = 0x811C9DC5
    for ch in s:
        h ^= ord(ch)
        h = (h * 0x01000193) & 0xFFFFFFFF
    return f"{h:08x}"


def stable_key(messages: Sequence[Any], head_chars: int = 128) -> str:
    """稳定前缀的判别键：所有 system + 第一条 user 的头部 N 字符。

    与插件 `_stableKey` 同口径——不把整段历史算进来，否则任何历史变动都会
    被判成"前缀变了"，而实际上云端缓存的只是 system + 开头那一段。
    """
    system = "\n".join(_content(m) for m in (messages or []) if _role(m) == "system")
    first_user = next((m for m in (messages or []) if _role(m) == "user"), None)
    head = _content(first_user)[:head_chars] if first_user is not None else ""
    return system + "\n\x00" + head


@dataclass
class PrefixCheck:
    stable: bool
    prefix_chars: int          # 稳定部分的字符数（稳定时=当前前缀长度；不稳定时=分歧点下标）
    changed_at: int            # 首个不同字符下标；-1 表示未变
    prev_hash: str
    cur_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {"stable": self.stable, "prefix_chars": self.prefix_chars,
                "changedAt": self.changed_at, "prev_hash": self.prev_hash,
                "cur_hash": self.cur_hash}


def stable_prefix_check(prev_messages: Sequence[Any], cur_messages: Sequence[Any],
                        *, head_chars: int = 128) -> PrefixCheck:
    """比较两次快照的稳定前缀；变了就给出**首个分歧字符位置**（便于定位是哪条改动）。"""
    prev = stable_key(prev_messages, head_chars)
    cur = stable_key(cur_messages, head_chars)
    hp, hc = _fnv1a32(prev), _fnv1a32(cur)
    if hp == hc:
        return PrefixCheck(True, len(cur), -1, hp, hc)
    i, m = 0, min(len(prev), len(cur))
    while i < m and prev[i] == cur[i]:
        i += 1
    return PrefixCheck(False, i, i, hp, hc)


# ---------------------------------------------------------------- 序列化顺序

def cache_aware_order(messages: Sequence[Any]) -> list[Any]:
    """把 system 放最前、user 任务沉到末尾（Lost in the Middle：头尾注意力最强）。

    非破坏性且幂等。注意它**改变语义顺序**，只应在"给云端的组装层"用，
    不能拿去当对话历史。
    """
    msgs = list(messages or [])
    system = [m for m in msgs if _role(m) == "system"]
    rest = [m for m in msgs if _role(m) != "system"]
    others = [m for m in rest if _role(m) != "user"]
    users = [m for m in rest if _role(m) == "user"]
    return system + others + users


# ---------------------------------------------------------------- 组装

class ScpBuilder:
    """按协议把多轮对话组装成 SCP 帧。"""

    def __init__(self, *, max_facts: int = MAX_FACTS) -> None:
        self.max_facts = max_facts
        self._facts: dict[str, str] = {}
        self._prev_key = ""
        self.last_check: PrefixCheck | None = None

    # -- 事实表（幂等合并，跨轮累积）---------------------------------
    @property
    def facts(self) -> dict[str, str]:
        return dict(self._facts)

    def observe(self, text: str) -> dict[str, str]:
        """从一段文本里抽事实并入表（按 key 排序，跨轮累积）。"""
        self._facts = merge_facts(self._facts, extract_facts(text), max_facts=self.max_facts)
        return self.facts

    def observe_messages(self, messages: Sequence[Any]) -> dict[str, str]:
        for m in messages or []:
            if _role(m) != "system":
                self.observe(_content(m))
        return self.facts

    # -- 组装 ---------------------------------------------------------
    def build(self, messages: Sequence[Any], *, task: str = "",
              summary: str = "", tool_names: Iterable[str] = (),
              local_state: dict[str, Any] | None = None,
              facts_only: bool = False,
              memory_text: str = "",
              tools: Sequence[dict[str, Any]] = (),
              system_hint: str = "你是助手。") -> ScpFrame:
        """组装帧。

        facts_only=True 时**不带历史要点**（原文档实测：95 token / 8.0× / 0.3s）。
        facts_only=False 时带 ≤200 字的本地摘要（267 token / 2.9× / 41.3s）。
        """
        sys_parts = [_content(m).strip() for m in (messages or []) if _role(m) == "system"]
        sys_text = "\n".join(p for p in sys_parts if p) or system_hint

        lines: list[str] = ["## 系统", sys_text]
        names = [n for n in tool_names if n]
        if names:
            lines += ["## 可用工具", ",".join(names)]
        if local_state:
            lines += ["## 本地模型状态",
                      " ".join(f"{k}={v}" for k, v in sorted(local_state.items()))]
        fact_text = render_facts(self._facts)
        if fact_text:
            lines += ["## 事实表", fact_text]
        stable = "\n".join(lines)

        delta_lines: list[str] = []
        if not facts_only and summary.strip():
            delta_lines += ["## 历史要点", summary.strip()[:200]]
        if memory_text.strip():
            # 检索来的记忆只进增量包：它是易变内容，进稳定前缀会让缓存失效
            delta_lines += ["## 相关记忆", memory_text.strip()[:1200]]
        if not task:
            task = next((_content(m) for m in reversed(list(messages or []))
                         if _role(m) == "user"), "")
        if task.strip():
            delta_lines += ["## 当前任务", task.strip()]
        delta = "\n".join(delta_lines)

        # 稳定性自检：与上一轮比
        cur_key = stable_key(messages)
        prev_marker = self._prev_key
        if prev_marker:
            self.last_check = PrefixCheck(
                stable=(prev_marker == cur_key), prefix_chars=len(cur_key),
                changed_at=-1 if prev_marker == cur_key else _first_diff(prev_marker, cur_key),
                prev_hash=_fnv1a32(prev_marker), cur_hash=_fnv1a32(cur_key))
        self._prev_key = cur_key

        return ScpFrame(
            messages=[{"role": "system", "content": stable},
                      {"role": "user", "content": delta}],
            tools=list(tools or []),
            version=SCP_VERSION, facts_only=facts_only,
            stable_chars=len(stable), delta_chars=len(delta),
            prefix_hash=_fnv1a32(stable))


def _first_diff(a: str, b: str) -> int:
    i, m = 0, min(len(a), len(b))
    while i < m and a[i] == b[i]:
        i += 1
    return i


# ---------------------------------------------------------------- 省多少

def estimate_savings(texts: Sequence[str]) -> dict[str, Any]:
    """用前缀树估算"按序过前缀缓存"能省多少字符（token ≈ chars/4）。

    原插件用 RadixTree；这里用"与前面所有文本的最长公共前缀"的近似实现，
    对"稳定前缀 + 增量"这种形态足够准。
    """
    total = saved = 0
    seen: list[str] = []
    for t in texts or []:
        s = "" if t is None else str(t)
        best = 0
        for prev in seen:
            m = min(len(prev), len(s))
            i = 0
            while i < m and prev[i] == s[i]:
                i += 1
            best = max(best, i)
        saved += best
        total += len(s)
        seen.append(s)
    return {"saved_chars": saved, "total_chars": total,
            "estimated_tokens": round(saved / 4),
            "ratio": (saved / total) if total else 0.0}
