"""HELIX-SCA：组合的保形风险控制（conformal / conformal risk control / ACI）。

这个模块只回答一个问题：**一组瓦片**组合起来，风险到底有多高？

结论先摆出来，和 `kinds.Cost` 的可加记账是对立的：

    Σ per-tile risk   ≠   组合的风险

## 支柱 1：组合的风险不能相加

`kinds.Cost` 里 risk 是逐项相加的（`Cost.__add__` 就是 `self.risk + o.risk`），
这在**记账**上是对的，在**保证**上是错的：

    k = 12 个瓦片，每个 risk = 0.09   ⇒   Σ = 1.08 > 1

风险 > 1 的概率保证是真空话（"错误率 ≤ 108%"），它什么也没有说，
但它**长得像**一个保证 —— 这是最危险的地方。原因三条：

  1. 各瓦片的失败**不独立**。同一段上下文被 `middle`/`facts`/`plan` 依次改写，
     一处畸形会同时坑掉多个瓦片，"和"重复计算了同一份失败。
  2. 风险不是线性的。尾事件（上下文被压坏 → 模型答错）被均值稀释，
     逐项平均再加总，系统性地低估组合的尾部风险。
  3. 即便各项独立，"和 ≤ 1" 也只是 union bound，只在事件**互斥**时紧；
     互斥不成立时它永远高估，于是你以为自己安全，其实只是界松。

正确做法（本模块）：**先给整条组合打一个分，再做一次 set-level 校准**：

    s(x)   = portfolio 的不符合性分数（nonconformity score，越小越可信）
    λ      = 校准集上 s 的第 ⌈(n+1)(1-α)⌉ 个分位数（split conformal）
    保证   ：P( s(X_new) ≤ λ ) ≥ 1 − α          （分布无关，只要可交换）

## 支柱 1 的精确含义：这是**边际覆盖**（marginal），不是条件覆盖

上面的保证逐字是

    P_{X_new ~ P} ( s(X_new) ≤ λ ) ≥ 1 − α

它只对**边缘分布**成立：在测试集上**平均**有 ≥ 1−α 的样本被 λ 接住。
它**不**保证对每个子群 / 每种输入 / 每个瓦片组合都 ≥ 1−α。

要小心这一条，因为误读的代价是真实的：拿它去说"对长尾请求也安全"是错的；
能说的是"在可交换的同类请求里，平均至少 95% 落在阈值内"。
（理论上也不是我们懒：分布无关 + 条件覆盖 + 有限样本，三者不可兼得。）

**前提是样本可交换（exchangeability）**：校准集与线上同分布、且与顺序无关。
一旦分布漂移，split conformal 的 1−α 立刻失效 —— 这时换 `ACI`。

## 支柱 2：ACI 只保证**长期均值**，不保证每次都对

Adaptive Conformal Inference 用固定步长的随机逼近跟随漂移：

    α_{t+1} = α_t + γ (α − err_t),        err_t ∈ {0, 1}

它给出的是**长期平均**意义下的控制（把递推从 t=1 累加到 T 就得到）：

    (1/T) Σ_{t=1..T} err_t = α − (α_{T+1} − α_1) / (γ T) ≤ α + 1/(γ T)

（用到裁剪 α_t ∈ [0,1]，所以 |α_{T+1} − α_1| ≤ 1。）

两条必须说清，否则就是在吹：

  * 这是 **(1/T)Σerr ≤ α + O(1/(γT))**，不是"每一步 err ≤ α"。
    单步错误率可以**长时间**高于 α：漂移刚发生时 α_t 需要好几步才追上，
    这段时间里它就是在违约。只有长期均值受控。
  * 保证依赖 `err_t` 是**被披露的**（线上真的观测到了对错），
    以及 γ 固定（不递减）。γ 大则振荡、γ 小则追不上漂移 ——
    这是步长-跟踪权衡，没有免费的午餐，别把 O(1/(γT)) 读成"任意精度"。

## 复杂度

    calibrate        O(n log n)（一次排序）
    calibrate_risk   O(n log n)（一次排序 + 一次线性扫描）
    ACI.update       O(1) 时间 / O(1) 内存（只存计数，不存历史）

只用标准库。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Iterable, Sequence

__all__ = [
    "Calibration",
    "calibrate",
    "calibrate_risk",
    "empirical_risk",
    "risk_curve",
    "verify_monotone",
    "largest_feasible_lambda",
    "naive_sum_risk",
    "ACI",
    "INF",
    "NEG_INF",
]

INF = float("inf")
NEG_INF = float("-inf")

#: alpha 缺失/无意义时的退化默认值（不是"推荐值"，只是"不崩"）
_ALPHA_DEFAULT = 0.5

#: 把 float alpha 还原成十进制有理数时的最大分母（见 `_quantile_index`）
_ALPHA_MAX_DENOM = 10 ** 9


# ---------------------------------------------------------------- 内部工具


def _clamp_alpha(alpha: Any) -> float:
    """把任意输入夹到 [0, 1]；NaN / 非数值退化为 0.5（不抛异常）。

    为什么必须夹：alpha ≤ 0 表示"要求 100% 覆盖"，alpha ≥ 1 表示
    "不需要覆盖"，两者都有明确定义（λ = +inf / −inf），
    而 NaN 会让后面所有比较静默变成 False —— 那才是最坏的失败方式。
    """
    try:
        a = float(alpha)
    except (TypeError, ValueError):
        return _ALPHA_DEFAULT
    if math.isnan(a):
        return _ALPHA_DEFAULT
    if a < 0.0:
        return 0.0
    if a > 1.0:
        return 1.0
    return a


def _clean(seq: Iterable[Any] | None) -> list[float]:
    """转成 float 列表，丢掉 NaN / 转不动的项。

    ±inf **保留**：inf 是一个合法的（最保守的）分数，丢掉它会改变分位数。
    NaN 必须丢：它参与排序后位置不确定，会让"第 k 个分位数"失去意义。
    """
    out: list[float] = []
    for v in (seq or ()):
        try:
            x = float(v)
        except (TypeError, ValueError):
            continue
        if x != x:  # NaN
            continue
        out.append(x)
    return out


def _quantile_index(n: int, alpha: float) -> int:
    """split conformal 的序位：k = ⌈(n+1)(1−α)⌉（1-based）。

    为什么用 `Fraction(alpha).limit_denominator(...)` 而不是浮点乘法：
    `(n+1)*(1-alpha)` 在二进制浮点下会在整数边界上错一位，而这一位
    直接决定"第 k 个分位数"取谁。例：α=0.3、n=9 时真值是 10*0.7=7（整数），
    二进制浮点算出 7.000000000000001，`ceil` 就变成 8 —— 覆盖保证少一档。
    先还原成十进制有理数再做整数运算，结果与"人手算"一致。
    """
    if n <= 0:
        return 0
    frac = Fraction(alpha).limit_denominator(_ALPHA_MAX_DENOM)
    return int(math.ceil(Fraction(n + 1) * (1 - frac)))


def _empirical_coverage(sorted_scores: Sequence[float], lam: float) -> float:
    """经验覆盖率 = #{s ≤ λ} / n。λ=+inf 时是 1.0，λ=−inf 时是 0.0。"""
    n = len(sorted_scores)
    if n == 0:
        return 0.0
    hit = 0
    for s in sorted_scores:
        if s <= lam:
            hit += 1
        else:
            break  # 已排序，后面只会更大
    return hit / n


# ---------------------------------------------------------------- 覆盖校准


@dataclass(frozen=True)
class Calibration:
    """一次 split conformal 校准的结果（不可变，可安全共享/缓存）。"""

    #: 目标风险（**已夹到 [0,1]**，即生效值，不一定等于调用方传入的值）
    alpha: float
    #: 阈值 = 校准集分数的第 ⌈(n+1)(1−α)⌉ 个分位数；±inf 表示退化
    lambda_: float
    #: 校准样本数（清洗后）
    n: int
    #: 校准集上的**经验**覆盖率（不是保证值，只是观测值）
    coverage: float

    def accept(self, score: float) -> bool:
        """分数 ≤ λ 则接受。NaN / 不可转换 → False（宁拒不错收）。"""
        try:
            s = float(score)
        except (TypeError, ValueError):
            return False
        if s != s:
            return False
        return s <= self.lambda_

    @property
    def vacuous(self) -> bool:
        """λ=+inf 或 n=0：接受一切 = 什么都没保证（**唯一诚实的说法**）。"""
        return self.n == 0 or self.lambda_ == INF

    @property
    def rejects_all(self) -> bool:
        """λ=−inf：一个都不接受（样本量不足以支撑目标 α 时的正确退化）。"""
        return self.lambda_ == NEG_INF

    def to_dict(self) -> dict[str, Any]:
        def _f(x: float) -> Any:
            return None if math.isinf(x) else x  # JSON 不接受 Infinity

        return {"alpha": self.alpha, "lambda": _f(self.lambda_), "n": self.n,
                "coverage": self.coverage, "vacuous": self.vacuous,
                "rejects_all": self.rejects_all}


def calibrate(scores: Sequence[float], alpha: float) -> Calibration:
    """split conformal：给定不符合性分数，求阈值 λ。

    λ = 第 ⌈(n+1)(1−α)⌉ 个分位数（1-based，升序第 k 小）。
        当 k > n 时返回 +inf（样本量不够，给不出 1−α 的有限阈值）。
        当 k ≤ 0（即 α ≥ 1）时返回 −inf（不需要覆盖）。

    保证（边际、分布无关、需可交换）：

        P( s(X_new) ≤ λ ) ≥ 1 − α

    注意这里的 ≥ 是对**新样本的边缘分布**说的（见模块 docstring 支柱 1），
    不是对每个子群/每种请求都成立的条件覆盖。

    边界行为（都不抛异常）：
      * n = 0            → λ=+inf，coverage=0.0，`vacuous=True`
      * 全部同分          → λ=该分数，coverage=1.0
      * α ≤ 0            → λ=+inf（要求 100% 覆盖，只能全收）
      * α ≥ 1            → λ=−inf（不需要覆盖，一个都不收）
      * α = NaN / 非数值  → α 退化为 0.5
      * 分数含 NaN        → 该样本被丢弃；含 ±inf → 保留

    复杂度：O(n log n) 时间（一次排序）+ O(n) 内存（复制后排序）。
    """
    a = _clamp_alpha(alpha)
    xs = _clean(scores)
    n = len(xs)
    if n == 0:
        return Calibration(alpha=a, lambda_=INF, n=0, coverage=0.0)
    xs.sort()
    k = _quantile_index(n, a)
    if k <= 0:
        return Calibration(alpha=a, lambda_=NEG_INF, n=n, coverage=0.0)
    if k > n:
        return Calibration(alpha=a, lambda_=INF, n=n, coverage=1.0)
    lam = xs[k - 1]
    return Calibration(alpha=a, lambda_=lam, n=n,
                       coverage=_empirical_coverage(xs, lam))


# ---------------------------------------------------------------- 风险校准


def empirical_risk(losses: Sequence[float], lambda_: float) -> float:
    """保形风险控制的**经验风险**（这就是要压到 α 以下的东西）：

        R̂(λ) = n/(n+1) · mean_i( loss_i · 1[s_i ≤ λ] ) + 1/(n+1)
             = ( Σ_{i: s_i ≤ λ} loss_i + 1 ) / (n+1)          ← 等价写法

    在这个模块里"分数"就用 loss 本身（`s_i = loss_i`），
    即"接受 = 这个样本的损失被记为 0"，所以阈值 λ 是**损失上限**。

    `+1/(n+1)` 是有限样本修正：它保证即使一个样本也不接受（λ<min loss），
    估计值也不会是 0（否则任何 α>0 都会被平凡解满足）。

    单调性（**方向别搞反**）：λ 增大 → 接受的样本变多 → R̂ **单调不减**。
    任务书里写的"λ 增大时风险不增"是把方向写反了：`1[s_i ≤ λ]` 随 λ 扩张，
    loss 非负时风险只能往上走。风险随 λ 不增的量是"被拒绝集合的损失"
    （`Σ loss_i·1[s_i > λ]`），不是本函数。`verify_monotone` 按**不减**校验。

    复杂度：O(n)。
    """
    xs = _clean(losses)
    n = len(xs)
    if n == 0:
        return 1.0
    try:
        lam = float(lambda_)
    except (TypeError, ValueError):
        return 1.0
    total = 0.0
    for x in xs:
        if x <= lam:
            total += x
    return (total + 1.0) / (n + 1.0)


def risk_curve(losses: Sequence[float]) -> list[tuple[float, float]]:
    """风险曲线：每个观测到的 loss 取值处 (λ, R̂(λ))，λ 升序。

    只在**候选阈值**（= 观测到的 loss 取值）处取值，因为 R̂ 是阶梯函数，
    两档之间没有新信息。O(n log n)（排序）+ O(n)。
    """
    xs = sorted(_clean(losses))
    n = len(xs)
    if n == 0:
        return []
    out: list[tuple[float, float]] = []
    cum = 0.0
    i = 0
    while i < n:
        lam = xs[i]
        while i < n and xs[i] == lam:
            cum += xs[i]
            i += 1
        out.append((lam, (cum + 1.0) / (n + 1.0)))
    return out


def verify_monotone(losses: Sequence[float]) -> bool:
    """检查 R̂(λ) 在候选阈值上**单调不减**（不是"不增"，见 `empirical_risk`）。

    这是 `calibrate_risk` 能"取最小可行 λ"的前提：
    风险单调不减 ⇒ 可行集 {λ : R̂(λ) ≤ α} 是一条**向右闭的射线**，
    于是"最小可行 λ"存在且唯一（阶梯意义上的第一个）。若单调性被破坏，
    "最小可行 λ"就没有意义（后面可能又回到不可行）。

    复杂度：O(n log n)。
    """
    prev = NEG_INF
    for _, r in risk_curve(losses):
        if r < prev - 1e-12:
            return False
        prev = r
    return True


def calibrate_risk(losses: Sequence[float], alpha: float) -> float:
    """conformal risk control：返回**最小的 λ** 使经验风险 ≤ α。

        (n/(n+1)) · mean_i( loss_i · 1[s_i ≤ λ] ) + 1/(n+1) ≤ α

    即 `(Σ_{loss_i ≤ λ} loss_i + 1) / (n+1) ≤ α`，在候选阈值
    （= 观测到的 loss 取值）里取最小的那个。

    **为什么排除 λ < min(losses) 的平凡解**：一个都不接受时风险恒为 0 ≤ α，
    于是在 α ≥ 1/(n+1) 时"最小 λ"会退化成 −∞ —— 一个零风险的废方案。
    本函数只在**真的接受了一些样本**的阈值里取最小可行值；
    一个都不可行时返回 −inf，明确表示"这批样本撑不起这个 α"
    （需要 n > 1/α − 1 才有正解，否则 +1/(n+1) 修正就把预算吃光了）。

    保证（对应的是**期望风险**，不是单点）：
    若校准集与测试样本可交换，则 E[ loss(X_new)·1(s ≤ λ̂) ] ≤ α。
    同样只用 marginal、同样要可交换（见模块 docstring）。

    边界：n=0 → −inf；α ≥ 1 → 最小观测 loss（全部可接受）；
    α ≤ 1/(n+1) 且无可接受档 → −inf；非数值/NaN loss 被丢弃。

    复杂度：O(n log n) 时间（一次排序 + 一次扫描），O(n) 内存。
    """
    a = _clamp_alpha(alpha)
    xs = sorted(_clean(losses))
    n = len(xs)
    if n == 0:
        return NEG_INF
    # 不变式：R̂ 单调不减 ⇒ 扫描到第一个可行档即可停（见 verify_monotone）
    cum = 0.0
    i = 0
    prev_risk = NEG_INF
    while i < n:
        lam = xs[i]
        while i < n and xs[i] == lam:
            cum += xs[i]
            i += 1
        risk = (cum + 1.0) / (n + 1.0)
        if risk < prev_risk - 1e-12:  # 只可能因为有人改了公式；保守拒绝
            return NEG_INF
        prev_risk = risk
        if risk <= a:
            return lam
    return NEG_INF


def largest_feasible_lambda(losses: Sequence[float], alpha: float) -> float:
    """**实用端**：在 R̂(λ) ≤ α 的约束下取**最大**的 λ（= 最大接受量）。

    为什么需要它（这是 `calibrate_risk` 的方向性问题，别跳过）：

    任务书定义的风险 `R̂(λ) = (Σ loss_i·1[s_i ≤ λ] + 1)/(n+1)` 随 λ **递增**，
    所以可行集 {λ : R̂ ≤ α} 是一条**向右闭的射线** [λ_min, ∞)……但"向右"意味着
    接受**更多**样本反而不可行？不对 —— 递增意味着射线是 [−∞, λ_max]：

        λ 小 → 接受得少 → 风险低（**平凡端**：几乎全拒绝，风险≈1/(n+1)）
        λ 大 → 接受得多 → 风险高（**越界端**）

    于是"最小可行 λ"落在**平凡端**：它只接受 loss 最小的那几个样本。
    这在数学上正确（保证成立），在工程上是废方案（99% 请求被拒）。
    真正的采购问题是"最多能接受多少还安全"，那就是本函数：**最大**可行 λ。

    两者都返回时，读者能一眼看出这个 α 下可用的带宽有多宽：
    若 `largest_feasible_lambda` 远大于 `calibrate_risk`，说明阈值选在哪
    对风险的影响很小（浮动区间宽）；若两者几乎相等，说明样本里有一条
    "断崖"，阈值必须精确踩在崖上。

    边界：n=0 或 α ≤ 0（修正项 1/(n+1) 已超预算）→ −inf；
    α ≥ 1 → 最大观测 loss（全部可接受）。复杂度 O(n log n)。
    """
    a = _clamp_alpha(alpha)
    xs = sorted(_clean(losses))
    n = len(xs)
    if n == 0:
        return NEG_INF
    cum = 0.0
    best = NEG_INF
    i = 0
    while i < n:
        lam = xs[i]
        while i < n and xs[i] == lam:
            cum += xs[i]
            i += 1
        if (cum + 1.0) / (n + 1.0) <= a:
            best = lam
    return best


def naive_sum_risk(risks: Iterable[float]) -> float:
    """**反例**：把逐项风险直接相加（`Cost.__add__` 的做法）。

    这个函数存在的唯一目的是被测试和文档引用，说明它为什么错：

        python3 -c "from helix.gateway.sca.conformal import naive_sum_risk; \\
                    print(naive_sum_risk([0.09]*12))"
        >>> 1.08          # 概率 > 1，真空保证

    Σ > 1 时任何"错误率 ≤ Σ"的说法都不提供信息；Σ ≤ 1 时它也只是 union bound
    （各瓦片失败正相关时严重高估安全性）。**组合的风险必须整体校准。**
    """
    return float(sum(float(r) for r in (risks or ())))


# ---------------------------------------------------------------- ACI


class ACI:
    """Adaptive Conformal Inference：抗分布漂移的在线 α 自适应。

    递推：α_{t+1} = clip( α_t + γ (α − err_t), 0, 1 )

        err_t = 0（这一步判对了）→ α_t 上升（收紧，多拒绝一点）
        err_t = 1（判错了）      → α_t 下降（放松，多接受一点）

    保证（**长期均值**，不是逐步）：

        (1/T) Σ err_t = α − (α_{T+1} − α_1) / (γ T) ≤ α + 1/(γ T)

    为什么是 O(1/(γT)) 而不是 0：α_t 不可能瞬间跳到最优值，
    漂移后的前若干步必然违约；那部分违约被 1/(γT) 摊薄。
    T 越大越接近 α，但**任何有限 T 都有正偏差**，且单步可以远超 α。

    为什么要有 clip：α_t 越界（<0 或 >1）后递推会继续放大偏差，
    且上面的界用到 |α_{T+1} − α_1| ≤ 1。裁剪是保证有界性的必要手段，
    代价是**裁剪发生时会破坏上述恒等式**（此时只能保证 α_t ∈ [0,1]）。

    内存 O(1)：只存计数，不存 step 序列（线上要跑几十万步）。
    """

    __slots__ = ("_alpha0", "_gamma", "_alpha_t", "_t", "_errors")

    def __init__(self, alpha: float = 0.05, gamma: float = 0.005) -> None:
        try:
            g = float(gamma)
        except (TypeError, ValueError):
            g = 0.005
        if math.isnan(g) or g <= 0.0 or math.isinf(g):
            # 步长必须正有限，否则递推不动或直接飞掉 —— 这是调用方的编程错误
            raise ValueError(f"gamma 必须是正的有限数，收到 {gamma!r}")
        self._alpha0 = _clamp_alpha(alpha)
        self._gamma = g
        self._alpha_t = self._alpha0
        self._t = 0
        self._errors = 0

    # -- 属性 ----------------------------------------------------------
    @property
    def alpha_t(self) -> float:
        """**下一个**样本要用的目标风险（也就是当前最新的 α_t）。"""
        return self._alpha_t

    @property
    def alpha0(self) -> float:
        return self._alpha0

    @property
    def gamma(self) -> float:
        return self._gamma

    @property
    def t(self) -> int:
        return self._t

    @property
    def errors(self) -> int:
        return self._errors

    @property
    def mean_error(self) -> float:
        """长期平均错误率 (1/T)Σerr_t（T=0 时返回 0.0）。"""
        return (self._errors / self._t) if self._t else 0.0

    # -- 递推 ----------------------------------------------------------
    def update(self, err: bool) -> float:
        """吃一个真实结果，推进递推，返回新的 α_t（= α_{t+1}）。"""
        e = 1.0 if err else 0.0
        nxt = self._alpha_t + self._gamma * (self._alpha0 - e)
        # clip 到 [0,1]：保证有界，代价是裁剪时恒等式不再精确成立
        if nxt < 0.0:
            nxt = 0.0
        elif nxt > 1.0:
            nxt = 1.0
        self._alpha_t = nxt
        self._t += 1
        if e:
            self._errors += 1
        return nxt

    def run(self, errs: Iterable[Any]) -> list[float]:
        """批量喂入，返回逐步的 α_t 轨迹（**只是给测试/日志用的便利**）。"""
        return [self.update(bool(e)) for e in errs]

    def reset(self) -> None:
        self._alpha_t = self._alpha0
        self._t = 0
        self._errors = 0

    # -- 输出 ----------------------------------------------------------
    def long_run_bound(self) -> float:
        """当前步数下长期均值界的右侧：α + 1/(γT)（T=0 → +inf）。"""
        if self._t == 0:
            return INF
        return self._alpha0 + 1.0 / (self._gamma * self._t)

    def to_dict(self) -> dict[str, Any]:
        b = self.long_run_bound()
        return {"alpha": self._alpha0, "gamma": self._gamma, "alpha_t": self._alpha_t,
                "t": self._t, "errors": self._errors, "mean_error": self.mean_error,
                "long_run_bound": None if math.isinf(b) else b}

    def __repr__(self) -> str:  # pragma: no cover - 仅调试
        return (f"ACI(alpha={self._alpha0}, gamma={self._gamma}, "
                f"alpha_t={self._alpha_t:.6f}, t={self._t})")
