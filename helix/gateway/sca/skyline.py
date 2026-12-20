"""四维 Pareto 天际线：tokens / local_ms / cloud_calls / risk + 收益 gain。

为什么需要天际线
----------------
组合器每一步都要回答"在剩余预算下，哪些候选还值得看"。四维代价里**没有全序**：
甲更省 token 但更慢，乙更快但更贵。能做的只有保留**非支配集**（Pareto 前沿）——
被支配的瓦片在任何预算下都不会比支配它的那个更好，可以安全剔除。
剔除后候选集通常从 O(n) 降到个位数，后续的预算判决不必逐个扫全部瓦片。

支配定义
--------
`dominates(a, b)` 为真 ⇒ a 全面不差于 b 且至少一项严格更好：

    a.cost.{tokens, local_ms, cloud_calls, risk} 每项都 ≤ b 的同名项，
    a.gain ≥ b.gain（收益方向相反，越大越好），且
    （某个代价维度严格更小 或 a.gain > b.gain）。

所以"代价相同但收益更高"也是支配；代价与收益**全部相等**的两项互不支配
（名字不同就都留着，交给上层按名字去重）。`Cost` 的 `dominates` 只管四维代价，
这里把它和 gain 合成一个偏序。

复杂度
------
`insert` 单次 O(k)（k = 当前天际线大小），反复插入 n 项最坏 O(n·k) = O(n²)。
d 维天际线规模最坏 O(n^{d-1})，但瓦片集合本身只有十几个、实际 k 往往 < 5，
所以 `prune` 在真实输入上是线性的。`query` / `frontier` 都是 O(k log k)（排序）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence

from .kinds import Cost

#: 有预算比较时容忍的浮点误差
_EPS = 1e-9

#: 可作图 / 可比较的四个代价维度（都越小越好）
DIMENSIONS: tuple[str, ...] = ("tokens", "local_ms", "cloud_calls", "risk")


@dataclass(frozen=True)
class Item:
    """天际线上的一个点：一个瓦片（或方案）的收益 + 四维代价。"""

    name: str
    gain: float
    cost: Cost


# ---------------------------------------------------------------- 偏序


def dominates(a: Item, b: Item) -> bool:
    """a 是否支配 b（代价全面 ≤、收益 ≥，且至少一项严格更好）。"""
    ca, cb = a.cost, b.cost
    no_worse = (ca.tokens <= cb.tokens and ca.local_ms <= cb.local_ms
                and ca.cloud_calls <= cb.cloud_calls and ca.risk <= cb.risk)
    if not no_worse or a.gain < b.gain:
        return False
    # 代价出现严格改进，或收益严格更高 → 支配。两者都相等时互不支配。
    return ca.dominates(cb) or a.gain > b.gain


def _sort_key(item: Item) -> tuple[float, float, float, float, str]:
    c = item.cost
    return (c.tokens, c.local_ms, c.cloud_calls, c.risk, item.name)


def sorted_items(items: Iterable[Item]) -> list[Item]:
    """按 (tokens, local_ms, cloud_calls, risk, name) 排序，保证输出确定性。"""
    return sorted(items, key=_sort_key)


# ---------------------------------------------------------------- 增量插入


def insert(skyline: Sequence[Item], item: Item) -> list[Item]:
    """把 `item` 插入天际线，返回**新的**天际线（不修改入参）。

    行为：
      * 有任何已有点支配它 → 原样返回（本次插入不改变前沿）；
      * 它支配已有点 → 剔除那些被支配者；
      * 同名（同一个瓦片的新测量值）：旧点更好则忽略更新，否则用新点替换；
      * 与新点不可比的旧点保留。
    """
    kept: list[Item] = []
    for cur in skyline:
        if cur.name == item.name:
            if dominates(cur, item):
                # 旧测量仍更好：本次更新是退步，整张表保持不动。
                return sorted_items(skyline)
            continue  # 同名更新：丢弃旧点，稍后放入新点
        if dominates(cur, item):
            return sorted_items(skyline)
        if dominates(item, cur):
            continue
        kept.append(cur)
    kept.append(item)
    return sorted_items(kept)


def prune(items: Iterable[Item]) -> list[Item]:
    """反复 `insert` 求出非支配集（同名只保留更好的那个）。O(n·k)。"""
    out: list[Item] = []
    for item in items or ():
        out = insert(out, item)
    return out


# ---------------------------------------------------------------- 查询


def query(skyline: Sequence[Item], *, max_tokens: float, max_local_ms: float,
          max_risk: float, min_gain: float = 0.0,
          max_cloud_calls: float = math.inf) -> list[Item]:
    """筛出满足预算与收益下限的点（不做组合，只做可行性过滤）。

    `tokens / local_ms / cloud_calls / risk` 都是**上界**（越小越好）；
    `min_gain` 是**下界**。返回按代价字典序排序的新列表。
    """
    out = []
    for it in skyline:
        c = it.cost
        if (c.tokens <= max_tokens + _EPS
                and c.local_ms <= max_local_ms + _EPS
                and c.cloud_calls <= max_cloud_calls + _EPS
                and c.risk <= max_risk + _EPS
                and it.gain >= min_gain - _EPS):
            out.append(it)
    return sorted_items(out)


def frontier(skyline: Sequence[Item], by: str = "tokens") -> list[tuple[float, float]]:
    """把四维前沿投影成 (代价, 收益) 的**阶梯曲线**。

    返回的点按代价升序、收益严格递增 —— 即"花到 x 个 token 时能达到的最好收益"。
    在投影维度上被支配的点（代价更高、收益不更高）会被剔掉，所以曲线单调。
    """
    if by not in DIMENSIONS:
        raise ValueError(f"未知维度 {by!r}；可选：{', '.join(DIMENSIONS)}")
    pts = sorted(((getattr(it.cost, by), it.gain) for it in skyline),
                 key=lambda p: (p[0], -p[1]))
    out: list[tuple[float, float]] = []
    best: float | None = None
    for cost, gain in pts:
        if best is None or gain > best:
            out.append((cost, gain))
            best = gain
    return out


__all__ = ["DIMENSIONS", "Item", "dominates", "frontier", "insert", "prune",
           "query", "sorted_items"]
