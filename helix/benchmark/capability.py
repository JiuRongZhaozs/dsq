"""选型建模：把 (params_b, quant) 映射成「能力档 / 延迟 / 能耗 / 内存」。

本文件是 mock provider 的物理层，也是本模块所有模拟数字的**唯一**来源。
除显式传入的 ``random.Random`` 外，全部是纯函数：同输入必得同输出。

建模要点（对应真实世界里可观测的三个效应，见报告「方法与局限」）：

1. 能力随参数量**边际递减** —— 用 logistic 饱和曲线（半饱和点在 1.25B 附近），
   而不是线性。1B→1.5B 的收益远大于 1.5B→3B 的同等参数增幅。
2. **量化损失** —— Q4_K_M / Q3_K_M 相对 FP16 有真实折损，且小模型对量化更敏感
   （``size_amp``：同样 Q4，1B 掉得比 3B 多）。
3. **延迟由内存带宽决定** —— 手机 CPU 上 decode 速度 ≈ 权重字节数，故
   ``tok/s ∝ 1/(params × bits)``；prefill 按 decode 的固定倍数估算。

所有常数都是**假设值**，不是实测标定值。装好二进制后用 ``--provider http``
重跑即可用真实数字覆盖它们。
"""

from __future__ import annotations

import math

# ---------------------------------------------------------------- 任务类型

TYPE_EXTRACTION = "extraction"
TYPE_CLASSIFICATION = "classification"
TYPE_REWRITE = "rewrite"
TYPE_REASONING = "reasoning"

TYPE_KEYS = (TYPE_EXTRACTION, TYPE_CLASSIFICATION, TYPE_REWRITE, TYPE_REASONING)
TYPE_LABELS = {
    TYPE_EXTRACTION: "抽取",
    TYPE_CLASSIFICATION: "分类",
    TYPE_REWRITE: "改写",
    TYPE_REASONING: "推理",
}

# ---------------------------------------------------------------- 量化表
# 以 FP16 为无损基准；loss 是「相对 FP16 的能力折损率」中位估计。
QUANT_LOSS = {
    "FP16": 0.000,
    "Q8_0": 0.012,
    "Q5_K_M": 0.030,
    "Q4_K_M": 0.050,
    "Q3_K_M": 0.110,
}
# 每权重平均字节数（含 scale/zero-point 等量化元数据的经验值）。
QUANT_BITS = {
    "FP16": 16.0,
    "Q8_0": 8.5,
    "Q5_K_M": 5.6,
    "Q4_K_M": 4.8,
    "Q3_K_M": 3.4,
}
REF_BITS = QUANT_BITS["Q4_K_M"]          # 延迟基准：Q4_K_M

# ---------------------------------------------------------------- 能力饱和曲线
CAP_L = 0.94        # 饱和上限：留 6% 给「本机任何本地模型都吃不下」的硬任务
CAP_MID = 1.25      # 半饱和参数量（B）
CAP_K = 1.45        # 陡峭度

# 家族 × 任务类型的相对天赋（<1 弱项，>1 强项）。这是「选型」差异的主要来源：
# 同一能力档下，qwen 偏结构化抽取、smollm 偏分类、gemma 偏改写、llama 中庸。
FAMILY_AFFINITY = {
    "qwen": {
        TYPE_EXTRACTION: 1.06,
        TYPE_CLASSIFICATION: 1.02,
        TYPE_REWRITE: 1.00,
        TYPE_REASONING: 0.96,
    },
    "llama": {
        TYPE_EXTRACTION: 0.94,
        TYPE_CLASSIFICATION: 1.00,
        TYPE_REWRITE: 0.98,
        TYPE_REASONING: 0.92,
    },
    "gemma": {
        TYPE_EXTRACTION: 0.98,
        TYPE_CLASSIFICATION: 1.00,
        TYPE_REWRITE: 1.08,
        TYPE_REASONING: 0.90,
    },
    "smollm": {
        TYPE_EXTRACTION: 1.00,
        TYPE_CLASSIFICATION: 1.06,
        TYPE_REWRITE: 0.96,
        TYPE_REASONING: 0.88,
    },
    "generic": {t: 1.0 for t in TYPE_KEYS},
}

# 单任务「技能值 - 难度」→ 正确概率的 sigmoid 温度（越小越陡）。
P_TEMP = 0.17

# ---------------------------------------------------------------- 延迟 / 能耗
BASE_TOK_S = 13.0        # 1.5B @Q4_K_M 在 8 核手机 CPU 上的 decode 估计（tok/s）
FIXED_OVERHEAD_MS = 380.0  # 进程内固定开销：tokenize、graph 准备、采样器
PREFILL_RATIO = 8.0      # prefill 速度 = decode 的倍数
POWER_IDLE_W = 2.2       # 手机 SoC + 内存空闲功耗（W）
POWER_PER_GB_W = 0.7     # 每 GB 权重流式读取带来的增量功耗（W）
KWH_PRICE_USD = 0.16     # 电价假设（USD/kWh）

# ---------------------------------------------------------------- 内存
RUNTIME_OVERHEAD_GB = 0.35  # llama.cpp/MLC 运行时 + tokenizer + 内存碎片
KV_BASE_GB = 0.05           # 2k 上下文下的 KV 基础占用
KV_PER_B_GB = 0.02          # 每 1B 参数在 2k 上下文下的 KV 增量（GQA 估计）
OK_RATIO = 0.90             # 占用 <= 预算的 90% 视为「装得下」，留余量给系统


def _norm_quant(quant: str) -> str:
    """把各种写法（q4_k_m / Q4_K_M / int4 / fp16）归一到表内 key。"""
    q = (quant or "").strip().upper().replace("-", "_").replace(" ", "")
    if q in QUANT_LOSS:
        return q
    if q in {"F16", "FP16", "BF16", "FLOAT16", "NONE"}:
        return "FP16"
    if q.startswith("Q8"):
        return "Q8_0"
    if q.startswith("Q5"):
        return "Q5_K_M"
    if q.startswith("Q4") or q in {"INT4", "4BIT"}:
        return "Q4_K_M"
    if q.startswith("Q3") or q in {"INT3", "3BIT"}:
        return "Q3_K_M"
    if q.startswith("Q2"):
        return "Q3_K_M"
    return "Q4_K_M"     # 未知量化：按最常见的 Q4_K_M 处理，并在报告里注明


def quant_bits(quant: str) -> float:
    return QUANT_BITS[_norm_quant(quant)]


# ---------------------------------------------------------------- 能力档


def capacity(params_b: float) -> float:
    """参数量的原始能力（0~1，log 空间 logistic，单调递增且边际递减）。"""
    p = max(0.05, float(params_b))
    return CAP_L / (1.0 + math.exp(-CAP_K * (p - CAP_MID)))


def quant_loss_rate(params_b: float, quant: str) -> float:
    """量化造成的相对能力折损率；小模型更敏感。"""
    base = QUANT_LOSS[_norm_quant(quant)]
    params_b = max(0.05, float(params_b))
    size_amp = max(0.75, min(1.80, 1.45 / params_b))
    return base * size_amp


def quant_factor(params_b: float, quant: str) -> float:
    return 1.0 - quant_loss_rate(params_b, quant)


def skill(params_b: float, quant: str, family: str, task_type: str) -> float:
    """某候选在某类任务上的「能力值」（0~1，可跨候选比较）。"""
    base = capacity(params_b) * quant_factor(params_b, quant)
    aff = FAMILY_AFFINITY.get(family or "generic", FAMILY_AFFINITY["generic"])
    mult = aff.get(task_type, 1.0)
    return max(0.02, min(0.97, base * mult))


def p_correct(skill_value: float, difficulty: float, temperature: float = P_TEMP) -> float:
    """能力值 vs 任务难度 → 答对概率。"""
    return 1.0 / (1.0 + math.exp(-(skill_value - difficulty) / temperature))


# ---------------------------------------------------------------- 延迟 / 能耗


def decode_tok_s(params_b: float, quant: str) -> float:
    """decode 速度估计（tok/s）：内存带宽瓶颈，≈ 1/(参数量 × 每权重字节数)。"""
    params_b = max(0.05, float(params_b))
    return BASE_TOK_S * (1.5 / params_b) * (REF_BITS / quant_bits(quant))


def latency_ms(
    params_b: float,
    quant: str,
    tokens_in: int,
    tokens_out: int,
    rng=None,
    tail_prob: float = 0.04,
    tail_mult: float = 1.9,
) -> float:
    """单次调用延迟（ms）。rng 非空时叠加 ±15% 抖动与 4% 的长尾（冷启动/降频）。

    p99 就是靠这个长尾才有意义——纯模型延迟的 p99 会等于 p50。
    """
    tps = decode_tok_s(params_b, quant)
    tps = max(0.2, tps)
    ms = (
        FIXED_OVERHEAD_MS
        + (max(1, tokens_in) / (tps * PREFILL_RATIO)) * 1000.0
        + (max(1, tokens_out) / tps) * 1000.0
    )
    if rng is not None:
        ms *= rng.uniform(0.88, 1.15)
        if rng.random() < tail_prob:
            ms *= tail_mult
    return max(1.0, ms)


def power_w(est_ram_gb: float) -> float:
    """运行功耗估计（W）：空闲 + 每 GB 权重流式读取的增量。"""
    return POWER_IDLE_W + POWER_PER_GB_W * max(0.0, float(est_ram_gb))


def energy_j(latency_ms_value: float, est_ram_gb: float) -> float:
    return power_w(est_ram_gb) * (latency_ms_value / 1000.0)


def energy_cost_usd(energy_joules: float) -> float:
    """等效电费（USD）。COST_TABLE 把本地成本记 0，这只是电量代理成本。"""
    return energy_joules / 3.6e6 * KWH_PRICE_USD


# ---------------------------------------------------------------- 内存 / 设备现实


def ram_estimate(est_ram_gb: float, params_b: float, ctx: int = 2048) -> dict:
    """权重 + 运行时开销 + KV cache 的合计占用估计（GB）。"""
    kv = (KV_BASE_GB + KV_PER_B_GB * float(params_b)) * (ctx / 2048.0)
    weights = max(0.0, float(est_ram_gb))
    total = weights + RUNTIME_OVERHEAD_GB + kv
    return {
        "weights_gb": round(weights, 2),
        "runtime_gb": round(RUNTIME_OVERHEAD_GB, 2),
        "kv_gb": round(kv, 3),
        "total_gb": round(total, 2),
        "ctx": int(ctx),
    }


def fit_verdict(total_gb: float, budget_gb: float, ok_ratio: float = OK_RATIO) -> dict:
    """对照本机可用内存给出判定：ok / tight(临界) / oom(装不下)。"""
    budget_gb = max(0.05, float(budget_gb))
    ratio = total_gb / budget_gb
    if ratio <= ok_ratio:
        return {
            "status": "ok",
            "ratio": round(ratio, 3),
            "label": "✅ 装得下",
            "detail": f"占预算 {ratio * 100:.0f}%，余量 {budget_gb - total_gb:.2f} GB",
        }
    if ratio <= 1.0:
        return {
            "status": "tight",
            "ratio": round(ratio, 3),
            "label": "⚠️ 临界",
            "detail": f"占预算 {ratio * 100:.0f}%，余量仅 {budget_gb - total_gb:.2f} GB，需限上下文",
        }
    return {
        "status": "oom",
        "ratio": round(ratio, 3),
        "label": "⛔ 装不下",
        "detail": f"超预算 {total_gb - budget_gb:.2f} GB",
    }


def min_ctx_to_fit(est_ram_gb: float, params_b: float, budget_gb: float) -> int | None:
    """若降低上下文能装下，返回刚好能装下的最大 ctx（2 的幂，512 起）；否则 None。

    用于回答「3B 到底有没有活路」这类问题，而不是简单一句「装不下」。
    """
    weights = max(0.0, float(est_ram_gb)) + RUNTIME_OVERHEAD_GB
    for ctx in (2048, 1024, 512):
        kv = (KV_BASE_GB + KV_PER_B_GB * float(params_b)) * (ctx / 2048.0)
        if weights + kv <= budget_gb * 0.995:
            return ctx
    return None
