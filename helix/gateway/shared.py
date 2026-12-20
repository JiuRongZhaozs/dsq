"""共享状态层：云端与本地之间的四个同步通道。

参考实现（dsh-ago）只有**两个**通道：
  * `SharedPlan` —— 决策同步（目标/步骤/决策），6h 半衰、0.82 去重、容量 32、top-8 注入；
  * `buildScpPacket` —— 上下文同步（SCP 协议），把多轮 messages 压成
    「稳定前缀 + 增量包」两条。

本模块保留这两个，并补上参考实现没有的两个：

  * **想法同步（IdeaBoard）** —— 假设 / 待解问题 / 死路 / 洞察。
    决策是"已经定了的事"，想法是"还没定的事"。两者混在一个列表里会互相稀释：
    决策需要稳定（不能被衰减掉），想法需要过期（试过的错路不该一直占位）。
  * **记忆同步（FactStore）** —— 带有效期的主谓宾事实。
    参考实现把记忆塞进 `LocalControl.memoryList`（一个字符串数组，无结构、无时效），
    这会导致"三个月前在 A 地"被当成现状。这里给每条事实一个 `expires_at`。

一条共同的不变量（四个通道都遵守）：
    注入给模型的永远只是**紧凑文本**，不注入原始结构；
    每条的出处（kind/时间/置信）都随行保留，否则收不回来时无法判断该信谁。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

# ---------------------------------------------------------------- 通用

#: 字符集重叠阈值：>0.82 视为"同一条"（改写同一句话不该堆成 10 条）。
DUPLICATE_OVERLAP = 0.82
#: 计划/想法的半衰期（秒）。参考实现用 6 小时。
DECAY_TAU_S = 6 * 3600.0
#: 每类通道的容量上限（防止无界增长）。
CAPACITY_PLAN = 32
CAPACITY_IDEA = 16


def now_ts() -> float:
    return time.time()


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def overlap(a: str, b: str) -> float:
    """字符集重叠（与参考实现同口径）：|A∩B| / min(|A|,|B|)。"""
    sa, sb = set(normalize(a)), set(normalize(b))
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / min(len(sa), len(sb))


def short_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


# ---------------------------------------------------------------- ① 决策同步

@dataclass
class PlanItem:
    kind: str
    text: str
    score: float = 1.0
    ts: float = field(default_factory=now_ts)

    def render(self) -> str:
        return f"[{self.kind}] {self.text}"


class SharedPlan:
    """决策同步：目标 / 步骤 / 决策。参考实现 `SharedPlan` 的等价物。

    与参考实现一致的四条：6h 指数衰减、字符集重叠 >0.82 视为重复（只抬分不新增）、
    容量 32（超了删分最低）、注入 top-8。
    """

    DECAY_TAU_S = DECAY_TAU_S
    CAPACITY = CAPACITY_PLAN
    TOP_K = 8

    def __init__(self, *, tau_s: float | None = None, capacity: int | None = None) -> None:
        self.tau_s = float(tau_s if tau_s is not None else self.DECAY_TAU_S)
        self.capacity = int(capacity if capacity is not None else self.CAPACITY)
        self._items: list[PlanItem] = []

    def add(self, kind: str, text: str) -> PlanItem:
        kind = (kind or "note").strip() or "note"
        text = normalize(text)
        if not text:
            raise ValueError("计划文本不能为空")
        for it in self._items:
            if it.kind == kind and overlap(it.text, text) > DUPLICATE_OVERLAP:
                it.ts = now_ts()
                it.score = min(1.0, it.score + 0.1)
                return it
        item = PlanItem(kind=kind, text=text)
        self._items.append(item)
        if len(self._items) > self.capacity:
            victim = min(self._items, key=lambda x: x.score)
            self._items.remove(victim)
        return item

    def _decayed(self) -> list[PlanItem]:
        t = now_ts()
        for it in self._items:
            it.score *= math.exp(-max(0.0, t - it.ts) / self.tau_s)
        return self._items

    def top(self, k: int | None = None) -> list[PlanItem]:
        k = self.TOP_K if k is None else int(k)
        return sorted(self._decayed(), key=lambda x: x.score, reverse=True)[:k]

    def text(self, k: int | None = None) -> str:
        return "\n".join(it.render() for it in self.top(k))

    def list(self) -> list[str]:
        return [it.render() for it in self.top(self.capacity)]

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)

    def to_dict(self) -> dict[str, Any]:
        return {"items": [asdict(it) for it in self._items]}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SharedPlan":
        p = cls()
        for raw in (d or {}).get("items", []):
            try:
                p._items.append(PlanItem(**raw))
            except TypeError:
                continue
        return p


# ---------------------------------------------------------------- ② 想法同步

IDEA_KINDS = ("hypothesis", "question", "deadend", "insight")
IDEA_STATUS = ("open", "confirmed", "rejected", "abandoned")


@dataclass
class Idea:
    id: str
    kind: str            # hypothesis | question | deadend | insight
    text: str
    status: str = "open"  # open | confirmed | rejected | abandoned
    score: float = 1.0
    ts: float = field(default_factory=now_ts)
    hits: int = 0        # 被重新提到几次

    def render(self) -> str:
        mark = {"open": "?", "confirmed": "✓", "rejected": "✗",
                "abandoned": "·"}.get(self.status, "?")
        return f"{mark}[{self.kind}] {self.text}"


class IdeaBoard:
    """想法同步：还没定的事。

    与决策的区别（这是不把两者合并的理由）：
      * 决策要**稳定**——目标变了才是问题，不该因为时间久就被衰减掉；
      * 想法要**过期**——试过的错路（deadend）留着只会干扰，需要更快衰减并按状态过滤。
    所以这里的衰减更快、且 `open_items()` 只返回 open，`deadend` 单独短保留。
    """

    TAU_S = 2 * 3600.0        # 想法衰减比决策（6h）快 3 倍
    CAPACITY = CAPACITY_IDEA
    # 死路的 tau = 基础 tau × 这个系数。用比例而不是绝对值，
    # 否则调用方自定义 tau 时可能比死路还小，导致"死路反而活得更久"。
    DEADEND_TAU_RATIO = 0.25

    def __init__(self, *, tau_s: float | None = None, capacity: int | None = None) -> None:
        self.tau_s = float(tau_s if tau_s is not None else self.TAU_S)
        self.capacity = int(capacity if capacity is not None else self.CAPACITY)
        self._ideas: list[Idea] = []

    def add(self, text: str, kind: str = "hypothesis") -> Idea:
        text = normalize(text)
        if not text:
            raise ValueError("想法文本不能为空")
        kind = kind if kind in IDEA_KINDS else "hypothesis"
        for it in self._ideas:
            if it.kind == kind and overlap(it.text, text) > DUPLICATE_OVERLAP:
                it.ts = now_ts()
                it.hits += 1
                it.score = min(1.0, it.score + 0.15)
                return it
        idea = Idea(id=short_id("idea"), kind=kind, text=text)
        self._ideas.append(idea)
        if len(self._ideas) > self.capacity:
            victim = min(self._ideas, key=lambda x: x.score)
            self._ideas.remove(victim)
        return idea

    def resolve(self, key: str, status: str) -> bool:
        """按 id 或文本把一条想法置为 confirmed/rejected/abandoned。"""
        if status not in IDEA_STATUS:
            raise ValueError(f"status 必须是 {IDEA_STATUS}")
        for it in self._ideas:
            if it.id == key or overlap(it.text, key) > 0.9:
                it.status = status
                it.ts = now_ts()
                return True
        return False

    def _decayed(self) -> list[Idea]:
        t = now_ts()
        for it in self._ideas:
            tau = self.tau_s * self.DEADEND_TAU_RATIO if it.kind == "deadend" else self.tau_s
            it.score *= math.exp(-max(0.0, t - it.ts) / tau)
        return self._ideas

    def open_items(self, k: int = 6) -> list[Idea]:
        items = [it for it in self._decayed() if it.status == "open"]
        return sorted(items, key=lambda x: x.score, reverse=True)[:k]

    def text(self, k: int = 6) -> str:
        items = self.open_items(k)
        if not items:
            return ""
        return "\n".join(it.render() for it in items)

    def all(self) -> list[str]:
        return [it.render() for it in sorted(self._decayed(),
                                             key=lambda x: x.score, reverse=True)]

    def clear(self) -> None:
        self._ideas.clear()

    def __len__(self) -> int:
        return len(self._ideas)

    def to_dict(self) -> dict[str, Any]:
        return {"ideas": [asdict(it) for it in self._ideas]}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "IdeaBoard":
        b = cls()
        for raw in (d or {}).get("ideas", []):
            try:
                b._ideas.append(Idea(**raw))
            except TypeError:
                continue
        return b


# ---------------------------------------------------------------- ③ 上下文同步（SCP）

@dataclass
class Packet:
    """SCP 包：稳定前缀 + 增量包。两条消息。"""

    stable: str
    delta: str
    prefix_hash: str
    stable_chars: int
    delta_chars: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def content_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


class ContextSync:
    """上下文同步：把多轮 messages 折叠成「稳定前缀 + 增量包」。

    稳定前缀 = system + 工具名 + 本地模型状态 + 共享计划 + 事实表。
    **它必须跨轮不变**，否则云端 prefix cache 失效（这是最大的省钱手段）。
    所以这里额外输出 `prefix_hash`：调用方可以对比上一轮，不一致就告警。
    """

    def __init__(self) -> None:
        self._last_prefix_hash = ""
        self._prev_prefix_hash = ""

    def build(self, messages: Sequence[Any], *,
              summary: str = "",
              task: str = "",
              tool_names: Iterable[str] = (),
              plan_text: str = "",
              facts: Sequence[str] = (),
              local_state: dict[str, Any] | None = None,
              system_hint: str = "你是助手。") -> Packet:
        sys_parts: list[str] = []
        for m in messages:
            if getattr(m, "role", "") == "system":
                c = normalize(getattr(m, "content", ""))
                if c:
                    sys_parts.append(c)
        tools = [t for t in tool_names if t]

        stable_lines = ["## 系统", "\n".join(sys_parts) if sys_parts else system_hint]
        if tools:
            stable_lines += ["## 可用工具", ",".join(tools)]
        if local_state:
            kv = " ".join(f"{k}={v}" for k, v in sorted(local_state.items()))
            stable_lines += ["## 本地模型状态", kv]
        if plan_text.strip():
            stable_lines += ["## 共享计划", plan_text.strip()]
        if facts:
            stable_lines += ["## 事实表", "\n".join(f"- {f}" for f in facts[:12])]
        stable = "\n".join(stable_lines)

        delta_lines: list[str] = []
        if summary.strip():
            delta_lines += ["## 历史要点", summary.strip()]
        if task.strip():
            delta_lines += ["## 当前任务", task.strip()]
        delta = "\n".join(delta_lines)

        h = content_hash(stable)
        # 先记住上一轮的哈希，再更新本轮的——否则 stable_changed() 永远比的是自己
        self._prev_prefix_hash = self._last_prefix_hash
        self._last_prefix_hash = h
        return Packet(stable=stable, delta=delta, prefix_hash=h,
                      stable_chars=len(stable), delta_chars=len(delta))

    def stable_changed(self, packet: Packet) -> bool:
        """与**上一轮**相比稳定前缀是否变了（变了 → 云端 prefix cache 失效）。"""
        return bool(self._prev_prefix_hash) and packet.prefix_hash != self._prev_prefix_hash

    def to_messages(self, packet: Packet) -> list[dict[str, str]]:
        return [{"role": "system", "content": packet.stable},
                {"role": "user", "content": packet.delta}]


# ---------------------------------------------------------------- ④ 记忆同步

@dataclass
class Fact:
    subject: str
    predicate: str
    obj: str
    ts: float = field(default_factory=now_ts)
    #: 有效期（秒）。0 表示不过期（只用于"永远为真"的事，如项目代号）。
    ttl_s: float = 0.0
    confidence: float = 1.0

    def expired(self, at: float | None = None) -> bool:
        if self.ttl_s <= 0:
            return False
        return (at if at is not None else now_ts()) > self.ts + self.ttl_s

    def render(self) -> str:
        return f"{self.subject} {self.predicate} {self.obj}"

    def key(self) -> tuple[str, str]:
        return (self.subject, self.predicate)


class FactStore:
    """记忆同步：带有效期的主谓宾事实。

    参考实现把记忆存成字符串数组，**没有时效**——"三个月前在 A 地"会被当成现状。
    这里每条事实带 `ttl_s`，读取时过滤过期项；同一主谓的新值覆盖旧值（双时态：
    旧值不删，标记为 superseded，便于追溯）。
    """

    def __init__(self, *, capacity: int = 128) -> None:
        self.capacity = capacity
        self._facts: list[Fact] = []

    def add(self, subject: str, predicate: str, obj: str, *,
            ttl_s: float = 0.0, confidence: float = 1.0) -> Fact:
        subject, predicate, obj = normalize(subject), normalize(predicate), normalize(obj)
        if not subject or not predicate:
            raise ValueError("subject/predicate 不能为空")
        f = Fact(subject=subject, predicate=predicate, obj=obj,
                 ttl_s=float(ttl_s), confidence=float(confidence))
        # 同主谓 → 旧值降置信（不删，保留可追溯性）
        for old in self._facts:
            if old.key() == f.key() and old is not f:
                old.confidence = 0.3
        self._facts.append(f)
        if len(self._facts) > self.capacity:
            self._facts.sort(key=lambda x: (x.confidence, x.ts))
            self._facts = self._facts[-self.capacity:]
        return f

    def active(self, *, at: float | None = None) -> list[Fact]:
        at = at if at is not None else now_ts()
        return [f for f in self._facts if not f.expired(at)]

    def query(self, text: str, *, k: int = 6) -> list[Fact]:
        """按字符集重叠排序取 top-k（不依赖嵌入，手机上够用）。"""
        q = set(normalize(text))
        scored = []
        for f in self.active():
            s = set(normalize(f.render()))
            if not s or not q:
                continue
            scored.append((len(s & q) / len(s), f))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [f for _, f in scored[:k]]

    def text(self, k: int = 6, *, query_text: str = "") -> str:
        items = self.query(query_text, k=k) if query_text else self.active()[:k]
        return "\n".join(f"{f.subject} {f.predicate} {f.obj}" for f in items)

    def clear(self) -> None:
        self._facts.clear()

    def to_dict(self) -> dict[str, Any]:
        return {"facts": [asdict(f) for f in self._facts]}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "FactStore":
        s = cls()
        for raw in (d or {}).get("facts", []):
            try:
                s._facts.append(Fact(**raw))
            except TypeError:
                continue
        return s


# ---------------------------------------------------------------- 合一

class SharedState:
    """四个通道的持有者 + 持久化。"""

    def __init__(self) -> None:
        self.plan = SharedPlan()
        self.ideas = IdeaBoard()
        self.facts = FactStore()
        self.sync = ContextSync()

    # -- 注入：一次生成给模型的紧凑文本 ---------------------------------
    def inject_text(self, *, task: str = "", k_plan: int = 8, k_idea: int = 6,
                    k_fact: int = 6) -> str:
        blocks: list[str] = []
        p = self.plan.text(k_plan)
        if p:
            blocks.append("## 共享计划\n" + p)
        i = self.ideas.text(k_idea)
        if i:
            blocks.append("## 未定想法\n" + i)
        f = self.facts.text(k_fact, query_text=task)
        if f:
            blocks.append("## 事实\n" + f)
        return "\n\n".join(blocks)

    # -- 持久化 --------------------------------------------------------
    def save(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {"plan": self.plan.to_dict(), "ideas": self.ideas.to_dict(),
                   "facts": self.facts.to_dict(), "saved_at": now_ts()}
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
        return p

    @classmethod
    def load(cls, path: str | Path) -> "SharedState":
        st = cls()
        p = Path(path)
        if not p.exists():
            return st
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return st
        st.plan = SharedPlan.from_dict(d.get("plan", {}))
        st.ideas = IdeaBoard.from_dict(d.get("ideas", {}))
        st.facts = FactStore.from_dict(d.get("facts", {}))
        return st

    def stats(self) -> dict[str, Any]:
        return {"plan": len(self.plan), "ideas": len(self.ideas),
                "facts_active": len(self.facts.active()),
                "facts_total": len(self.facts._facts)}
