"""上下文中间表示（ContextIR）：瓦片管线唯一的数据结构。

设计要点（与 dsh-ago 的 `JSONObject body` 的关键差别）：

1. **不可变 + 结构共享**：每个瓦片返回**新版本**，旧版本仍可用。
   这样"同一请求跑两套瓦片做消融"是零拷贝的——只需要两个 IR 引用。
2. **单元有身份**：`Unit.id` 稳定，`links` 用邻接表记录 tool_call ↔ tool_result，
   裁剪后能**图遍历**检查悬空引用（字符串列表做不到这件事）。
3. **pin 是结构保证**：`pinned` 单元的相对顺序任何瓦片都不得改变 ——
   这是云端前缀缓存能命中的**充要条件**，不是约定。
4. **provenance 留出处**：摘要/事实/记忆单元记录它覆盖了哪些源单元，
   否则"哪条事实被压缩丢了"无法回答。

设计取舍：不做真正的 HAMT（Python 里纯 HAMT 未必比 tuple 快），
用 `tuple[Unit, ...]` + 冻结 dataclass。`with_units()` 只复制元组头，
单元对象本身共享 —— 这就是结构共享，实测足够。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Sequence

#: 单元种类
UNIT_KINDS = ("system", "user", "assistant", "tool_call", "tool_result",
              "fact", "plan", "memory", "summary")


def estimate_tokens(text: str) -> int:
    """粗估 token：中文约 1 字 1 token，英文约 4 字符 1 token。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return cjk + (other + 3) // 4


def _hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Unit:
    """上下文里的一个原子单元。`id` 必须稳定（跨版本可追踪）。"""

    id: str
    kind: str                     # ∈ UNIT_KINDS
    role: str = ""                # OpenAI role；派生单元可为空
    content: str = ""
    pinned: bool = False
    tokens: int = 0
    #: 派生单元的出处（源 unit id）
    provenance: tuple[str, ...] = ()
    #: 任意附加信息（工具名、参数指纹、重要性等）
    meta: tuple[tuple[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in UNIT_KINDS:
            raise ValueError(f"未知 unit kind: {self.kind!r}")
        if not self.id:
            raise ValueError("Unit.id 不能为空")

    # -- 便利 ----------------------------------------------------------
    @property
    def meta_dict(self) -> dict[str, Any]:
        return dict(self.meta)

    def with_content(self, content: str) -> "Unit":
        return replace(self, content=content,
                       tokens=estimate_tokens(content))

    def to_message(self) -> dict[str, Any]:
        """转成 OpenAI messages 的一项。派生单元（fact/plan/memory/summary）
        统一折叠成 user 消息 —— 它们是"给模型的补充信息"，不是对话历史。"""
        role = self.role or ("user" if self.kind in
                             ("fact", "plan", "memory", "summary") else "user")
        m: dict[str, Any] = {"role": role, "content": self.content}
        md = self.meta_dict
        if self.kind == "tool_call":
            m["tool_calls"] = md.get("tool_calls") or []
        if self.kind == "tool_result":
            cid = md.get("tool_call_id")
            if cid:
                m["tool_call_id"] = cid
            name = md.get("name")
            if name:
                m["name"] = name
        return m

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "role": self.role,
                "content": self.content, "pinned": self.pinned,
                "tokens": self.tokens, "provenance": list(self.provenance),
                "meta": dict(self.meta)}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Unit":
        return cls(id=str(d.get("id") or ""), kind=str(d.get("kind") or "user"),
                   role=str(d.get("role") or ""), content=str(d.get("content") or ""),
                   pinned=bool(d.get("pinned")), tokens=int(d.get("tokens") or 0),
                   provenance=tuple(d.get("provenance") or ()),
                   meta=tuple((str(k), v) for k, v in (d.get("meta") or {}).items()))


@dataclass(frozen=True)
class ContextIR:
    """不可变的上下文。所有瓦片都是 `ContextIR -> ContextIR`。"""

    units: tuple[Unit, ...] = ()
    #: tool_call_id -> tool_result unit.id（邻接表）
    links: tuple[tuple[str, str], ...] = ()
    meta: tuple[tuple[str, Any], ...] = ()
    #: 工具 schema（**请求级**载荷，与 messages 平行，不参与 `to_messages`）。
    #:
    #: 为什么必须是一等字段：真实请求每次都带 72 个工具 schema、共 53,885 字符
    #: （≈28K token），占全部输入的 20% 以上。IR 里没有它的位置时，
    #: `shrink_tools`/`tools_off` 改完 tools 再经 `request_to_ir()` 回转就被丢弃，
    #: 标定永远测出 0 —— 看起来像"这两个瓦片没用"，实际是结构表达力不足。
    #:
    #: 线上的真实顺序是 **tools 在 messages 之前**，所以 tools 一变，
    #: 前缀缓存从头失效（见 `prefix_hash`）。
    tools: tuple[dict[str, Any], ...] = ()

    # ---------------------------------------------------------------- 构造
    @classmethod
    def from_messages(cls, messages: Sequence[Any], *,
                      tools: Sequence[dict[str, Any]] = ()) -> "ContextIR":
        """从 OpenAI messages 构造。自动识别 tool_calls / tool 结果并建边。"""
        units: list[Unit] = []
        links: dict[str, str] = {}
        for i, raw in enumerate(messages or []):
            if isinstance(raw, dict):
                role = str(raw.get("role") or "user")
                content = str(raw.get("content") or "")
                tool_calls = raw.get("tool_calls") or []
                tool_call_id = str(raw.get("tool_call_id") or "")
                name = str(raw.get("name") or "")
            else:
                role = str(getattr(raw, "role", "") or "user")
                content = str(getattr(raw, "content", "") or "")
                tool_calls = list(getattr(raw, "tool_calls", []) or [])
                tool_call_id = str(getattr(raw, "tool_call_id", "") or "")
                name = str(getattr(raw, "name", "") or "")

            uid = f"u{i}"
            if role == "tool":
                u = Unit(id=uid, kind="tool_result", role="tool", content=content,
                         pinned=False, tokens=estimate_tokens(content),
                         meta=(("tool_call_id", tool_call_id), ("name", name)))
                if tool_call_id:
                    links[tool_call_id] = uid
            elif tool_calls:
                u = Unit(id=uid, kind="tool_call", role=role, content=content,
                         pinned=False, tokens=estimate_tokens(content),
                         meta=(("tool_calls", tool_calls),))
            elif role == "system":
                u = Unit(id=uid, kind="system", role="system", content=content,
                         pinned=True, tokens=estimate_tokens(content))
            elif role == "assistant":
                u = Unit(id=uid, kind="assistant", role="assistant", content=content,
                         pinned=False, tokens=estimate_tokens(content))
            else:
                u = Unit(id=uid, kind="user", role="user", content=content,
                         pinned=False, tokens=estimate_tokens(content))
            units.append(u)
        return cls(units=tuple(units),
                   links=tuple(sorted(links.items())), meta=(),
                   tools=tuple(dict(t) for t in (tools or ())))

    # ---------------------------------------------------------------- 派生
    def with_units(self, units: Iterable[Unit], *,
                   links: dict[str, str] | None = None) -> "ContextIR":
        """返回新版本（结构共享：未变的 Unit 对象是同一个）。"""
        new_links = dict(self.links) if links is None else dict(links)
        return ContextIR(units=tuple(units),
                         links=tuple(sorted(new_links.items())),
                         meta=self.meta, tools=self.tools)

    def with_tools(self, tools: Sequence[dict[str, Any]]) -> "ContextIR":
        """替换工具 schema（`tools_off` / `shrink_tools` 的唯一改法）。"""
        return replace(self, tools=tuple(dict(t) for t in (tools or ())))

    def with_meta(self, **kv: Any) -> "ContextIR":
        d = dict(self.meta)
        d.update(kv)
        return ContextIR(units=self.units, links=self.links,
                         meta=tuple(sorted(d.items())), tools=self.tools)

    def append(self, *units: Unit) -> "ContextIR":
        return self.with_units(list(self.units) + list(units))

    def replace_unit(self, uid: str, **changes: Any) -> "ContextIR":
        out = [replace(u, **changes) if u.id == uid else u for u in self.units]
        return self.with_units(out)

    def drop(self, pred) -> "ContextIR":
        return self.with_units([u for u in self.units if not pred(u)])

    # ---------------------------------------------------------------- 查询
    @property
    def meta_dict(self) -> dict[str, Any]:
        return dict(self.meta)

    @property
    def total_tokens(self) -> int:
        return sum(u.tokens for u in self.units)

    @property
    def total_chars(self) -> int:
        return sum(len(u.content) for u in self.units)

    @property
    def tools_tokens(self) -> int:
        """工具 schema 的 token 估算（序列化后按 JSON 计）。"""
        if not self.tools:
            return 0
        return estimate_tokens(json.dumps(list(self.tools), ensure_ascii=False))

    @property
    def context_tokens(self) -> int:
        """**真实输入规模** = 消息 + 工具 schema。预算/节省量都该用这个。"""
        return self.total_tokens + self.tools_tokens

    def by_kind(self, kind: str) -> list[Unit]:
        return [u for u in self.units if u.kind == kind]

    def unit(self, uid: str) -> Unit | None:
        return next((u for u in self.units if u.id == uid), None)

    def pinned_units(self) -> list[Unit]:
        return [u for u in self.units if u.pinned]

    # ---------------------------------------------------------------- 不变量
    def prefix_hash(self) -> str:
        """稳定前缀的哈希：**pinned 单元按原顺序**的内容哈希。

        云端前缀缓存命中的充要条件就是这个哈希跨轮不变。
        **tools 参与且排在最前**——线上请求体里 tools 就在 messages 之前，
        所以工具 schema 一变，缓存从现在起全失效。
        """
        h = hashlib.sha256()
        if self.tools:
            h.update(json.dumps(list(self.tools), ensure_ascii=False,
                                sort_keys=True).encode("utf-8"))
            h.update(b"\x02")
        for u in self.pinned_units():
            h.update(u.kind.encode())
            h.update(b"\x00")
            h.update(u.content.encode("utf-8"))
            h.update(b"\x01")
        return h.hexdigest()[:16]

    def full_hash(self) -> str:
        """**整个请求体**的哈希（tools + 全部单元，按序）。

        与 `prefix_hash` 的分工：
          * `prefix_hash` 只管**头部**（tools + pinned/system）——那是每轮都该复用的部分；
          * `full_hash` 管整段——它一变，云端从**第一个不同的 token** 起就要重算，
            也就是说历史一改写，尾部缓存全废。

        两级都要，因为"破头"和"改中段"的代价量级完全不同：
        改 tools 是从第 0 个 token 起失效，改历史只毁掉历史那段。
        """
        h = hashlib.sha256()
        if self.tools:
            h.update(json.dumps(list(self.tools), ensure_ascii=False,
                                sort_keys=True).encode("utf-8"))
            h.update(b"\x02")
        for u in self.units:
            h.update(u.kind.encode())
            h.update(b"\x00")
            h.update(u.content.encode("utf-8"))
            h.update(b"\x01")
        return h.hexdigest()[:16]

    def body_key(self) -> list[tuple[str, str]]:
        """请求体的可比表示：`[(kind, content)]`，tools 作为第一项。

        用来判断"旧请求体是否仍是新请求体的**前缀**"——那才是缓存能否复用的
        充要条件（追加型改写不动旧前缀，缓存仍然有效；哈希相等只是充分条件）。
        """
        out: list[tuple[str, str]] = []
        if self.tools:
            out.append(("tools", json.dumps(list(self.tools), ensure_ascii=False,
                                            sort_keys=True)))
        out.extend((u.kind, u.content) for u in self.units)
        return out

    def is_prefix_of(self, other: "ContextIR") -> bool:
        """旧请求体是否是新请求体的前缀（=云端缓存能否复用）。"""
        a = self.body_key()
        b = other.body_key()
        return len(a) <= len(b) and b[:len(a)] == a

    def validate(self) -> list[str]:
        """检查结构不变量，返回问题列表（空 = 合法）。"""
        problems: list[str] = []
        ids = [u.id for u in self.units]
        dup = {i for i in ids if ids.count(i) > 1}
        if dup:
            problems.append(f"重复 unit id: {sorted(dup)[:5]}")
        # tool_call ↔ tool_result 配对
        call_ids = set()
        for u in self.units:
            if u.kind == "tool_call":
                for tc in (u.meta_dict.get("tool_calls") or []):
                    cid = str((tc or {}).get("id") or "")
                    if cid:
                        call_ids.add(cid)
        link_calls = {k for k, _ in self.links}
        result_ids = {u.id for u in self.units if u.kind == "tool_result"}
        # 悬空：有 tool_result 但其 call 已不在
        for k, v in self.links:
            if v in result_ids and k not in call_ids:
                problems.append(f"tool_result {v} 的调用 {k} 已不存在（悬空）")
        for u in self.units:
            if u.kind == "tool_result":
                cid = str(u.meta_dict.get("tool_call_id") or "")
                if cid and cid not in call_ids:
                    problems.append(f"tool_result {u.id} 引用了不存在的调用 {cid}")
        # 有 tool_call 但没有对应结果（不算错，但要知道）
        missing = call_ids - link_calls
        if missing:
            problems.append(f"{len(missing)} 个 tool_call 没有对应结果（可接受）")
        return problems

    # ---------------------------------------------------------------- 序列化
    def to_messages(self) -> list[dict[str, Any]]:
        """按单元顺序转成 messages。**顺序即序列化顺序**，瓦片负责排好它。"""
        out: list[dict[str, Any]] = []
        #: 悬空的 tool_result 直接丢弃（否则下游 API 400）
        call_ids = set()
        for u in self.units:
            if u.kind == "tool_call":
                for tc in (u.meta_dict.get("tool_calls") or []):
                    cid = str((tc or {}).get("id") or "")
                    if cid:
                        call_ids.add(cid)
        for u in self.units:
            if u.kind == "tool_result":
                cid = str(u.meta_dict.get("tool_call_id") or "")
                if cid and cid not in call_ids:
                    continue
            out.append(u.to_message())
        return out

    def to_dict(self) -> dict[str, Any]:
        return {"units": [u.to_dict() for u in self.units],
                "links": [[k, v] for k, v in self.links],
                "meta": dict(self.meta),
                "tools": [dict(t) for t in self.tools]}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ContextIR":
        return cls(units=tuple(Unit.from_dict(x) for x in d.get("units") or []),
                   links=tuple((str(k), str(v)) for k, v in (d.get("links") or [])),
                   meta=tuple(sorted((str(k), v) for k, v in (d.get("meta") or {}).items())),
                   tools=tuple(dict(t) for t in (d.get("tools") or [])))

    def diff(self, other: "ContextIR") -> dict[str, Any]:
        """与另一版本的结构差异（用于调试"哪个瓦片改了什么"）。"""
        a = {u.id: u for u in self.units}
        b = {u.id: u for u in other.units}
        added = sorted(set(b) - set(a))
        removed = sorted(set(a) - set(b))
        changed = sorted(i for i in set(a) & set(b) if a[i] != b[i])
        return {"added": added, "removed": removed, "changed": changed,
                "tools_changed": self.tools != other.tools,
                "tokens_delta": other.total_tokens - self.total_tokens}
