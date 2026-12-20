"""共享计划：跨请求的小型"当前在做什么"清单（按新鲜度排序、自动去重）。

对应 dsh-ago 的问题：计划只活在单次请求的 prompt 里，换一个会话/一次重启就丢；
而 dsh-ago 里根本没有共享计划层，`injectPlan()` 只能注入固定的文本片段。

设计约束：
    * **容量 32**：计划是短时工作记忆，不是日志。
    * **去重**：字符集重叠 > 0.82 视为同一条（改写同一句话不该堆成 10 条）。
    * **遗忘**：`score *= exp(-dt / TAU)`，TAU = 6 小时；读取时惰性应用，
      所以不需要后台线程，也不会因为长时间不读而"攒"出过期高分行。
    * **持久化**：单 JSON 文件，原子替换，可 diff / 可回滚。
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

#: 新鲜度衰减时间常数（秒）：6 小时后分数乘 1/e。
DECAY_TAU_S = 6.0 * 3600.0

#: 计划容量。
CAPACITY = 32

#: 字符集 Jaccard 重叠超过此值视为重复。
DUPLICATE_OVERLAP = 0.82

#: `text()` / `list()` 默认取前几条。
TOP_K = 8

#: 每次重复命中的加分。
DUP_BONUS = 1.0


@dataclass
class Item:
    """计划中的一条。`score` 是**写入时**的分数，读取时按 ts 惰性衰减。"""

    kind: str
    text: str
    score: float = 1.0
    ts: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "text": self.text,
                "score": self.score, "ts": self.ts}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Item":
        return cls(
            kind=str(d.get("kind") or "note"),
            text=str(d.get("text") or ""),
            score=float(d.get("score") or 0.0),
            ts=float(d.get("ts") or 0.0),
        )


def _charset(text: str) -> set[str]:
    return {c for c in (text or "").strip().lower() if not c.isspace()}


def overlap(a: str, b: str) -> float:
    """字符集 Jaccard 重叠。空白不计，大小写不敏感。"""
    sa, sb = _charset(a), _charset(b)
    if not sa or not sb:
        return 0.0
    inter = len(sa & sb)
    union = len(sa | sb)
    return inter / union if union else 0.0


class SharedPlan:
    """共享计划（进程内 + 可选落盘）。时钟可注入，便于确定性测试。"""

    DECAY_TAU_S = DECAY_TAU_S
    CAPACITY = CAPACITY

    def __init__(self, *, clock: Callable[[], float] | None = None,
                 capacity: int = CAPACITY, tau_s: float | None = None) -> None:
        self._clock = clock or time.time
        self.capacity = max(1, int(capacity))
        self.tau_s = float(tau_s if tau_s is not None else self.DECAY_TAU_S)
        self._items: list[Item] = []

    # -- 时间与分数 ----------------------------------------------------
    def _now(self) -> float:
        return float(self._clock())

    def _eff(self, item: Item) -> float:
        """惰性衰减：读取时按 ts 到现在的时长折算。"""
        dt = max(0.0, self._now() - item.ts)
        return float(item.score) * math.exp(-dt / self.tau_s)

    # -- 写入 ----------------------------------------------------------
    def add(self, kind: str, text: str) -> None:
        """加一条计划。与已有条目字符集重叠 > 0.82 时只更新分数与时间。"""
        text = str(text or "").strip()
        if not text:
            return
        kind = str(kind or "").strip() or "note"

        for item in self._items:
            if overlap(item.text, text) > DUPLICATE_OVERLAP:
                item.score = self._eff(item) + DUP_BONUS
                item.ts = self._now()
                return

        self._items.append(Item(kind=kind, text=text, score=1.0, ts=self._now()))
        self._trim()

    def _trim(self) -> None:
        if len(self._items) <= self.capacity:
            return
        ranked = sorted(self._items, key=lambda it: (self._eff(it), it.ts), reverse=True)
        self._items = ranked[:self.capacity]

    # -- 读取 ----------------------------------------------------------
    def top(self, k: int = TOP_K) -> list[Item]:
        """按新鲜度取前 k 条，返回**生效分数**（已衰减）的副本。"""
        k = max(0, int(k))
        if k == 0:
            return []
        ranked = sorted(self._items, key=lambda it: (self._eff(it), it.ts), reverse=True)[:k]
        return [Item(kind=it.kind, text=it.text, score=self._eff(it), ts=it.ts)
                for it in ranked]

    def list(self) -> list[str]:
        """前 8 条，每条格式化成 ``[kind] text``（与 `text()` 一致）。"""
        return [f"[{it.kind}] {it.text}" for it in self.top(TOP_K)]

    def text(self) -> str:
        return "\n".join(self.list())

    def clear(self) -> None:
        self._items.clear()

    # -- 持久化 --------------------------------------------------------
    def save(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "tau_s": self.tau_s,
            "capacity": self.capacity,
            "items": [it.to_dict() for it in self._items],
        }
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)   # 原子替换：避免半写坏文件
        return p

    def load(self, path: str | Path) -> int:
        """从文件恢复（替换当前内容）。文件不存在或损坏时清空并返回 0。"""
        p = Path(path)
        self.clear()
        if not p.exists():
            return 0
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return 0
        if not isinstance(raw, dict):
            return 0
        tau = raw.get("tau_s")
        if isinstance(tau, (int, float)) and tau > 0:
            self.tau_s = float(tau)
        cap = raw.get("capacity")
        if isinstance(cap, int) and cap > 0:
            self.capacity = cap
        items = raw.get("items")
        if not isinstance(items, list):
            return 0
        for d in items:
            if not isinstance(d, dict):
                continue
            item = Item.from_dict(d)
            if item.text.strip():
                self._items.append(item)
        self._trim()
        return len(self._items)

    # -- 观测辅助 ------------------------------------------------------
    def __len__(self) -> int:
        return len(self._items)

    def to_dict(self) -> dict[str, Any]:
        return {"tau_s": self.tau_s, "capacity": self.capacity,
                "items": [it.to_dict() for it in self._items]}
