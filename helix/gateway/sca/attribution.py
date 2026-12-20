"""HELIX-SCA：瓦片归因（位集覆盖 + 贪心 + 采样 Shapley + ROI）。

回答的问题是：**这块瓦片值不值它的代价？**

`compose.py` 负责"选哪组瓦片"，这个模块负责**事后解释**与**价值分摊**。
两者共用一个表示：**位集**（Python 的 `int` 就是任意长位向量）。

## 为什么用 int 当位向量

一个大整数 `x` 的第 i 位 = 1 表示"第 i 条轨迹被覆盖"。于是：

    并集    a | b              O(K/64) 机器字（K = 轨迹数）
    交集    a & b              O(K/64)
    差      a & ~b             O(K/64)   （~b 是二补数负数，与有限位掩码按位与仍正确）
    基数    x.bit_count()      O(K/64)，CPython 3.10+ 内置

一个 128 维的集合系统放进一个 384-bit 整数，比 `set[int]` 省一个数量级，
而且没有哈希开销 —— 这就是"位集覆盖 vs 集合列表"的工程理由。

## 支柱 3：Shapley 值必须满足**效率性**

    Σ_i φ_i = v(N) − v(∅)

这是 Shapley 与"普通归因/启发式打分"的**分界线**：效率性说
"我把**全部**价值都分完了，既不多也不少"。没有它，一堆归因数字加起来
对不上总收益，你就无法回答"这块瓦片的 0.3 是从谁身上抢来的"。

本模块的实现**按排列（permutation）累计边际贡献**：

    φ_i = E_π [ v(前缀_π ∪ {i}) − v(前缀_π) ]

每个排列上的边际贡献**望远镜求和**恰好等于 v(N) − v(∅)，所以
**任何**采样量下效率性都精确成立（不只是采样充分时）。这是刻意的选择：
如果改成"对子集采样再重要性加权"，效率性就只在期望意义下成立，
测试里那条 `Σφ == v(N) − v(∅)` 断言就会变成浮点噪声检测器。

价值函数取覆盖函数 `v(S) = |∪_{i∈S} mask_i|`（单调、子模）。

## 复杂度（K = 位集宽度/64 个机器字，n = 瓦片数，m = 采样排列数）

    to_bitset / popcount        O(1) / O(K)
    coverage / marginal_gain    O(n·K) / O(n·K)
    greedy_coverage             O(k·n·K)            （k = 预算基数）
    shapley（精确，n ≤ 4）       O(n! · n · K) ≤ O(24·4·K)
    shapley（采样，n > 4）       O(m · n · K)
    roi                         O(n² · K)           （每个瓦片一次留一法）

只用标准库。
"""

from __future__ import annotations

import itertools
import math
import random
from typing import Iterable, Mapping, Sequence

__all__ = [
    "to_bitset",
    "popcount",
    "union",
    "coverage",
    "marginal_gain",
    "jaccard",
    "greedy_coverage",
    "shapley",
    "roi",
    "total_attributed",
    "efficiency_gap",
]


# ---------------------------------------------------------------- 位集工具


def to_bitset(indices: Iterable[int], n: int) -> int:
    """把下标集合压成位集（第 i 位 ← 下标 i）。

    越界下标（<0 或 ≥ n）**静默丢弃**：调用方常常拿"全局轨迹 id"来构造，
    丢一条越界轨迹好过让整个组合器抛异常。n ≤ 0 时恒为 0。
    重复下标天然幂等（按位或）。

    复杂度：O(len(indices))。
    """
    try:
        width = int(n)
    except (TypeError, ValueError):
        return 0
    x = 0
    for i in (indices or ()):
        try:
            j = int(i)
        except (TypeError, ValueError):
            continue
        if 0 <= j < width:
            x |= 1 << j
    return x


def popcount(x: int) -> int:
    """基数 |x|。负数取二补数绝对值（不报错，但语义上不该出现）。"""
    try:
        return int(x).bit_count()
    except (TypeError, ValueError):
        return 0


def union(bitmasks: Mapping[str, int], names: Iterable[str] | None = None) -> int:
    """若干瓦片的覆盖并集。`names=None` 表示全部。未知名字被忽略。

    复杂度：O(n·K)。
    """
    keys = bitmasks.keys() if names is None else names
    x = 0
    for name in keys:
        m = bitmasks.get(name)
        if m is not None:
            x |= m
    return x


def coverage(bitmasks: Mapping[str, int], selected: Sequence[str]) -> int:
    """被 `selected` 联合覆盖的轨迹条数（**并集**，重复覆盖只算 1 次）。

    这就是组合器的目标函数 I(S)。注意它**不可加**：
    coverage([a, b]) ≤ coverage([a]) + coverage([b])，差值就是两块瓦片的重叠。

    复杂度：O(len(selected)·K)。
    """
    return popcount(union(bitmasks, selected))


def marginal_gain(bitmasks: Mapping[str, int], selected: Sequence[str],
                  name: str) -> int:
    """把 `name` 加进 `selected` 之后**新**覆盖的条数（增量，不是总量）。

        Δ = | mask_name \\ ∪_{s∈selected} mask_s |

    `name` 已在 selected 里、或不在 bitmasks 里 → 0。
    子模性就长在这里：Δ 随 selected 变大而**单调不增**（增益递减）。

    复杂度：O(len(selected)·K)。
    """
    m = bitmasks.get(name)
    if m is None:
        return 0
    if name in selected:
        return 0
    return popcount(m & ~union(bitmasks, selected))


def jaccard(a: int, b: int) -> float:
    """两个位集的 Jaccard 相似度 |a∩b| / |a∪b|；两边都空时定义 0.0。"""
    u = popcount(int(a) | int(b))
    if u == 0:
        return 0.0
    return popcount(int(a) & int(b)) / u


# ---------------------------------------------------------------- 贪心覆盖


def greedy_coverage(bitmasks: Mapping[str, int], k: int) -> tuple[list[str], int]:
    """预算基数 k 的**贪心**最大覆盖：每次选边际增益最大的瓦片。

    返回 (选中的瓦片名列表, 覆盖条数)。名字顺序即选择顺序。
    并列时按名字字典序取（**确定性**，否则同样的输入两次跑出不同组合，
    线上就没法复现"上次为什么选了这组"）。

    近似保证（诚实版，见 docs/TILE_ALGEBRA.md 第五节）：
      * 覆盖函数单调子模 ⇒ 仅基数约束时 `≥ (1 − 1/e) ≈ 0.632` OPT；
      * 这里的 k 是**瓦片个数**预算；带上 token/时间预算就是背包，
        保证退化到 `(1 − 1/e)/2` 量级 —— 那是 `compose.py` 的事，不是这里。

    提前停止：若剩下所有瓦片的边际增益都是 0，返回**少于 k** 个（再选无意义）。

    复杂度：O(k·n·K)。
    """
    try:
        budget = int(k)
    except (TypeError, ValueError):
        return [], 0
    if budget <= 0 or not bitmasks:
        return [], 0
    chosen: list[str] = []
    taken: set[str] = set()
    covered = 0
    for _ in range(budget):
        best_name = None
        best_gain = 0
        for name in sorted(bitmasks):
            if name in taken:
                continue
            gain = popcount(bitmasks[name] & ~covered)
            if gain > best_gain:  # 严格大于 ⇒ 并列保留字典序最小的
                best_gain = gain
                best_name = name
        if best_name is None:
            break
        chosen.append(best_name)
        taken.add(best_name)
        covered |= bitmasks[best_name]
    return chosen, popcount(covered)


# ---------------------------------------------------------------- Shapley


def shapley(bitmasks: Mapping[str, int], *, n_samples: int = 200,
            seed: int = 0) -> dict[str, float]:
    """采样 Shapley：每块瓦片**边际地**贡献了多少覆盖面。

        φ_i = E_π [ v(前缀_π ∪ {i}) − v(前缀_π) ],   v(S) = |∪_{j∈S} mask_j|

    **效率性（本函数的定义性性质）**：

        Σ_i φ_i = v(N) − v(∅) = 覆盖条数总和 − 0

    每个排列上的边际贡献望远镜求和恰好 = v(N) − v(∅)，
    所以对**任意** n_samples（甚至 1）都精确成立；
    采样只影响**分摊比例**（谁拿多少），不影响总和。

    精确 vs 采样：
      * n ≤ 4：枚举全部 n! 个排列（≤ 24），结果是**精确 Shapley 值**；
      * n > 4：随机采样 n_samples 个排列（固定 seed ⇒ 可复现）。

    返回 `{瓦片名: φ}`（按名字排序，便于 diff/日志）。空输入 → `{}`。

    复杂度：精确 O(n!·n·K)，采样 O(m·n·K)。
    """
    names = sorted(bitmasks)
    n = len(names)
    if n == 0:
        return {}
    if n == 1:
        return {names[0]: float(popcount(bitmasks[names[0]]))}

    #: 整数累计（避免浮点误差累积，最后才除）——效率性因此是**精确**的
    acc: dict[str, int] = {name: 0 for name in names}
    if n <= 4:
        perms: Iterable[tuple[str, ...]] = itertools.permutations(names)
        count = math.factorial(n)
    else:
        try:
            m = int(n_samples)
        except (TypeError, ValueError):
            m = 200
        m = max(1, m)
        rng = random.Random(seed)

        def _perms() -> Iterable[tuple[str, ...]]:
            for _ in range(m):
                p = list(names)
                rng.shuffle(p)
                yield tuple(p)

        perms = _perms()
        count = m

    for perm in perms:
        covered = 0
        for name in perm:
            m_i = bitmasks[name]
            gain = (m_i & ~covered).bit_count()
            acc[name] += gain
            covered |= m_i

    return {name: acc[name] / count for name in names}


# ---------------------------------------------------------------- ROI


def roi(bitmasks: Mapping[str, int], costs: Mapping[str, float],
        selected: Sequence[str] | None = None) -> dict[str, float]:
    """每块瓦片的投入产出比，按 ROI **降序**返回。

        ROI_i = 留一法边际贡献 / cost_i
              = | mask_i \\ ∪_{j∈S\\{i}} mask_j | / cost_i      （S = 待评估组合）

    **为什么用留一法而不是"自身覆盖 / 代价"**：自身覆盖会把重叠重复计价，
    三块各覆盖同一批轨迹的瓦片看起来都"很值"，实际加进组合只多覆盖一份。
    留一法回答的正是采购问题："**在已有其余瓦片的条件下**，这块值不值它的钱"。

    所以 ROI **依赖 `selected`**（评估的参照组合）：
      * `selected=None` → 用 `bitmasks` 全集当参照；
      * 传入组合器的结果 → 得到"这个方案里每块瓦片的边际性价比"。

    约定：cost 缺失按 1.0 算（不 KeyError）；cost ≤ 0 时 ROI = +inf（白送且有增益）
    或 0.0（白送但无增益）；不在 `bitmasks` 里的名字忽略；空输入 → `{}`。

    复杂度：O(n²·K)（每个瓦片一次留一法并集）。
    """
    names: list[str] = []
    if selected is None:
        names = sorted(bitmasks)
    else:
        for name in selected or ():
            if name in bitmasks and name not in names:
                names.append(name)  # 去重且保序

    out: dict[str, float] = {}
    for name in names:
        others = [o for o in names if o != name]
        gain = popcount(bitmasks[name] & ~union(bitmasks, others))
        try:
            cost = float(costs.get(name, 1.0))
        except (TypeError, ValueError):
            cost = 1.0
        if math.isnan(cost):
            cost = 1.0
        if cost <= 0.0:
            out[name] = math.inf if gain > 0 else 0.0
        else:
            out[name] = gain / cost
    # 降序；并列按名字升序（确定性）
    return {k: v for k, v in sorted(out.items(), key=lambda kv: (-kv[1], kv[0]))}


def total_attributed(phi: Mapping[str, float]) -> float:
    """Σφ —— 效率性的左手边，测试和报告都直接用它。"""
    return float(sum(phi.values()))


def efficiency_gap(phi: Mapping[str, float], bitmasks: Mapping[str, int]) -> float:
    """效率性残差：Σφ − ( v(N) − v(∅) )。**必须为 0**（浮点内 ≤1e-9）。"""
    universe = popcount(union(bitmasks, None))
    return total_attributed(phi) - (universe - popcount(0))
