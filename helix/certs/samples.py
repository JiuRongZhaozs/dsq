"""基于样本的检查器：consistency（一致性）与 entropy（模板信息熵）。

这两个检查器回答的是**统计问题**，不是契约问题：
  * consistency：n 个样本两两像不像（模型自己稳不稳定）；
  * entropy    ：n 个样本的"答案模板"归一化信息熵（低熵 = 模型确定）。

复用 helix.core.textfeat 的 shingles / template_of / normalize_text /
normalized_entropy，保证和 analyze / metrics 的统计口径一致（契约第 4 条：
不旁路统计）。这里不做任何模型调用。

相似度定义（默认权重见下）：
    pair = 0.7 * shingle_jaccard + 0.3 * (1 if 模板相同 else 0)
  score = 所有 pair 的平均
  pass  = score >= tau_consistency（默认 0.75）

  为什么 0.7/0.3：Jaccard 是连续证据，模板一致是离散证据（数值不同但结构
  相同也应算"一致"）。纯 Jaccard 会把 '{"amount": 100}' 与 '{"amount": 101}'
  判成近乎相同（本来就该如此），模板项则保证"结构一致"也能加分。

信息熵：
    e = normalized_entropy([template_of(canonical(s)) for s in samples]) ∈ [0,1]
  pass = e <= tau_entropy（默认取 core.config.H0=0.35）
  score = clamp(1 - e/tau_entropy)

  为什么阈值复用 H0：H0 是全局"低熵"阈值，熵判定的语义必须与 analyze 一致，
  不能在这里另立一套。

所有入口对畸形输入（非列表、None、超长、非字符串元素）都降级处理并写 notes，
绝不抛异常。
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable

from helix.core import H0, normalized_entropy, shingles, template_of
from helix.core import structural_similarity as core_structural_similarity

from .common import CheckerResult, clamp01, nota
from .jsonutil import canonical_json_text, extract_json

DEFAULT_CONSISTENCY_TAU = 0.75
DEFAULT_SHINGLE_K = 3
DEFAULT_W_SHINGLE = 0.7
DEFAULT_W_TEMPLATE = 0.3
DEFAULT_MAX_SAMPLES = 32
DEFAULT_MAX_SAMPLE_CHARS = 8000
DEFAULT_MAX_PAIRS = 1024

#: 与全局"低熵"阈值 H0 保持一致（core 只读，单一真源，不另立阈值）。
DEFAULT_ENTROPY_TAU = float(H0)


def _coerce_one(sample: Any, *, max_chars: int) -> tuple[str, str | None]:
    """把单个样本转成文本。返回 (text, note)。"""
    note: str | None = None
    if sample is None:
        return "", "样本元素为 None，按空样本处理"
    if isinstance(sample, str):
        text = sample
    elif isinstance(sample, (bytes, bytearray)):
        text = bytes(sample).decode("utf-8", "replace")
        note = "样本元素是字节串，已按 UTF-8 解码"
    elif isinstance(sample, (dict, list)):
        text = canonical_json_text(sample, max_chars=max_chars)
        note = "样本元素是已解析对象，已转成规范 JSON 文本"
    elif isinstance(sample, (int, float, bool)):
        text = json.dumps(sample, ensure_ascii=False)
    else:
        text = str(sample)
        note = f"样本元素类型 {type(sample).__name__} 已转成字符串"
    if len(text) > max_chars:
        text = text[:max_chars]
        note = f"样本超过 {max_chars} 字符，已截断"
    return text, note


def normalize_samples(samples: Any, *, max_samples: int = DEFAULT_MAX_SAMPLES,
                      max_chars: int = DEFAULT_MAX_SAMPLE_CHARS) -> tuple[list[str], list[str]]:
    """把任意 samples 输入规整成文本列表。永不抛异常。"""
    notes: list[str] = []
    if samples is None:
        return [], ["未提供 samples"]
    if isinstance(samples, str):
        notes.append("samples 传入单个字符串，按 1 条样本处理")
        items: Iterable[Any] = [samples]
    elif isinstance(samples, (bytes, bytearray)):
        notes.append("samples 传入字节串，按 1 条样本处理")
        items = [samples]
    elif isinstance(samples, (dict, int, float, bool)):
        notes.append(f"samples 传入 {type(samples).__name__}，按 1 条样本处理")
        items = [samples]
    else:
        try:
            items = list(samples)
        except TypeError:
            notes.append(f"samples 类型不可迭代（{type(samples).__name__}），按 1 条样本处理")
            items = [samples]

    texts: list[str] = []
    for i, item in enumerate(items):
        if i >= max_samples:
            notes.append(f"样本数超过上限 {max_samples}，已截断")
            break
        text, note = _coerce_one(item, max_chars=max_chars)
        if note:
            notes.append(f"样本[{i}]: {note}")
        texts.append(text)
    return texts, notes


def _canonical_text(sample: str) -> str:
    """把一条样本转成用于比对的规范文本：能解析成 JSON 就用规范 JSON，否则原文。"""
    extracted = extract_json(sample, allow_literal=True)
    if extracted.ok:
        return canonical_json_text(extracted.obj)
    return sample


def _shingle_set(text: str, k: int) -> set[str]:
    try:
        return shingles(text, k=k)
    except Exception:  # pragma: no cover - core 已保证空输入安全
        return set()


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    union = len(a | b)
    return len(a & b) / union if union else 0.0


def _template_key(text: str) -> str:
    template = template_of(text)
    return template if template else text.strip()[:24]


# ---------------------------------------------------------------- 结构感知比较
#
# 动机（实测）: 本地输出 `{"date":"2024年3月5日"}`、云端输出 `{"date":"2024-03-05"}`，
# 语义完全一致，但词级 Jaccard + 模板项把它判成 0.63 < 0.75 → 假阴性 → 无效升级。
# 结构化输出必须按「结构」比，不能按「字符」比。
#
# 结构相似度 = 0.5·键路径 Jaccard + 0.3·共同键上的取值形状一致率 + 0.2·类型一致率
# 「取值形状」= 数字抹成 N、日期抹成 N-N-N / N年N月N日，只保留骨架。

# 结构比较的唯一实现在 helix.core.judge，这里只做转发，避免双份实现漂移。
structural_similarity = core_structural_similarity


def check_consistency(samples: Any, *, tau: float = DEFAULT_CONSISTENCY_TAU,
                      shingle_k: int = DEFAULT_SHINGLE_K,
                      w_shingle: float = DEFAULT_W_SHINGLE,
                      w_template: float = DEFAULT_W_TEMPLATE,
                      max_samples: int = DEFAULT_MAX_SAMPLES,
                      max_sample_chars: int = DEFAULT_MAX_SAMPLE_CHARS) -> CheckerResult:
    """n 个样本两两相似度的一致性检查。永不抛异常。"""
    texts, notes = normalize_samples(samples, max_samples=max_samples,
                                     max_chars=max_sample_chars)
    try:
        tau = float(tau)
    except (TypeError, ValueError):
        tau = DEFAULT_CONSISTENCY_TAU
        notes.append(f"tau 非法，已退回默认 {tau}")
    if tau != tau or not (0.0 <= tau <= 1.0):  # NaN / 越界 → 退回默认
        tau = DEFAULT_CONSISTENCY_TAU
        notes.append(f"tau 非法，已退回默认 {tau}")
    w_shingle = clamp01(w_shingle)
    w_template = clamp01(w_template)
    total_w = w_shingle + w_template
    if total_w <= 0:
        w_shingle, w_template, total_w = DEFAULT_W_SHINGLE, DEFAULT_W_TEMPLATE, 1.0
    w_shingle, w_template = w_shingle / total_w, w_template / total_w

    n = len(texts)
    if n < 2:
        return nota("consistency", f"需要 ≥2 条样本才能比较（当前 {n} 条）", n=n)
    if all(not t.strip() for t in texts):
        res = nota("consistency", f"{n} 条样本全为空，无法比较")
        res.notes.extend(notes)
        return res
    if n * (n - 1) // 2 > DEFAULT_MAX_PAIRS:
        return nota("consistency", f"样本对数超过上限 {DEFAULT_MAX_PAIRS}（n={n}）", n=n)

    canonical = [_canonical_text(t) for t in texts]
    shingle_sets = [_shingle_set(t, int(shingle_k)) for t in canonical]
    templates = [_template_key(t) for t in canonical]

    # 两侧（或全部）都能解析成 JSON 时，叠加结构感知比较并取强者：
    # 语义相同的结构化输出不应因为格式差异被判为"分歧"。
    parsed = [extract_json(t, allow_literal=True) for t in canonical]
    json_objs = [p.obj if p.ok and isinstance(p.obj, (dict, list)) else None for p in parsed]
    n_json = sum(1 for o in json_objs if o is not None)

    pair_scores: list[float] = []
    pair_detail: list[dict[str, Any]] = []
    for i in range(n):
        for j in range(i + 1, n):
            jac = _jaccard(shingle_sets[i], shingle_sets[j])
            tpl = 1.0 if templates[i] == templates[j] else 0.0
            text_sim = w_shingle * jac + w_template * tpl
            struct_sim = None
            struct_detail = None
            if json_objs[i] is not None and json_objs[j] is not None:
                struct_sim, struct_detail = structural_similarity(json_objs[i], json_objs[j])
            sim = text_sim if struct_sim is None else max(text_sim, struct_sim)
            pair_scores.append(sim)
            if len(pair_detail) < 8:
                item = {"pair": [i, j], "jaccard": round(jac, 4),
                        "template_equal": bool(tpl),
                        "text_similarity": round(text_sim, 4),
                        "similarity": round(sim, 4)}
                if struct_sim is not None:
                    item["structural"] = round(struct_sim, 4)
                    item["structural_detail"] = struct_detail
                pair_detail.append(item)
    score = sum(pair_scores) / len(pair_scores) if pair_scores else 0.0
    ok = score >= tau
    notes = list(notes)
    notes.append(f"consistency: {n} 条样本 {len(pair_scores)} 对，平均相似度 "
                 f"{score:.3f}（阈值 {tau:.2f}）")
    if len(set(templates)) <= 1:
        notes.append("consistency: 模板完全一致")
    else:
        notes.append(f"consistency: 出现 {len(set(templates))} 种不同模板")
    notes.append("consistency: 样本一致" if ok else "consistency: 样本分歧")
    if n_json >= 2:
        notes.append(f"consistency: {n_json}/{n} 条样本可解析为 JSON，"
                     f"已启用结构感知比较（取文本与结构相似度中的较大值）")
    return CheckerResult(name="consistency", ok=ok, score=clamp01(score),
                         notes=notes,
                         detail={"score": score, "tau": tau, "n": n,
                                 "pairs": len(pair_scores),
                                 "distinct_templates": len(set(templates)),
                                 "json_parsed": n_json,
                                 "pair_samples": pair_detail,
                                 "weights": {"shingle": w_shingle,
                                             "template": w_template}})


def check_entropy(samples: Any, *, tau: float = DEFAULT_ENTROPY_TAU,
                  max_samples: int = DEFAULT_MAX_SAMPLES,
                  max_sample_chars: int = DEFAULT_MAX_SAMPLE_CHARS) -> CheckerResult:
    """n 个样本的模板归一化熵；低于阈值则通过（低熵=模型确定）。永不抛异常。"""
    texts, notes = normalize_samples(samples, max_samples=max_samples,
                                     max_chars=max_sample_chars)
    try:
        tau = float(tau)
    except (TypeError, ValueError):
        tau = DEFAULT_ENTROPY_TAU
    if tau != tau or tau <= 0.0:
        tau = DEFAULT_ENTROPY_TAU
        notes.append(f"tau 非法，已退回默认 {tau}")
    tau = min(1.0, max(tau, 1e-9))

    n = len(texts)
    if n < 2:
        return nota("entropy", f"需要 ≥2 条样本才能估计熵（当前 {n} 条）", n=n)
    if all(not t.strip() for t in texts):
        res = nota("entropy", f"{n} 条样本全为空，无法估计熵")
        res.notes.extend(notes)
        return res

    canonical = [_canonical_text(t) for t in texts]
    templates = [_template_key(t) for t in canonical]
    e = float(normalized_entropy(templates))
    if e == 0.0:  # core 在单模板时可能返回 -0.0，统一成 +0.0 便于展示/比较
        e = 0.0
    e = round(e, 6)
    ok = e <= tau
    score = clamp01(1.0 - e / tau) if tau > 0 else (1.0 if e == 0.0 else 0.0)
    notes = list(notes)
    notes.append(f"entropy: 模板归一化熵 {e:.3f}（阈值 {tau:.2f}，n={n}，"
                 f"不同模板 {len(set(templates))} 种）")
    notes.append("entropy: 低熵（模型确定）" if ok else "entropy: 高熵（模型发散）")
    return CheckerResult(name="entropy", ok=ok, score=score, notes=notes,
                         detail={"entropy": e, "tau": tau, "n": n,
                                 "distinct_templates": len(set(templates)),
                                 "templates": templates[:8]})
