"""risk：组合聚合器 —— 把四个检查器按权重聚合成一张证书。

一张证书就是一条 `Trace.cert`（与 helix.core.schema 的约定逐字段兼容）::

    {"schema": bool|None, "assert": bool|None,
     "consistency": bool|None, "entropy": float|None,
     "passed": bool, "score": float, "notes": [...]}

== 默认权重（Engine(role="gate") 即默认值） ==
    schema      0.35
    assert      0.30
    consistency 0.20
    entropy     0.15

  理由（这是本模块最重要的设计决定，写在这里方便后续 P1 校准）：
  1. 显式契约（schema + assert）合计 0.65 —— 它们是**确定性**证据：由任务
     作者给出的结构/语义约束，可审计、可复现、无法被"同分布的错误"骗过。
  2. 统计证据（consistency + entropy）合计 0.35 —— 它们只是**代理指标**：
     模型可以在同一个错误上高度一致（低熵 + 高一致却全错），所以只能调节
     分数，不能单独当硬证据。
  3. schema(0.35) > assert(0.30)：结构契约先于语义契约（结构不对，语义断言
     往往连变量都取不到），且 schema 由机器生成、assert 表达式本身可能写错。
  4. entropy(0.15) 最低：它是二阶信号（样本分布），只用于给"确定/发散"定性。

== 通过判据 ==
    score    = Σ w_i·s_i / Σ w_i            （仅在"适用"的检查器上归一化）
    coverage = Σ w_i(适用) / Σ w_i(全部)
    threshold = pass_score（默认 0.80）; 若**没有任何硬检查器**适用，再 +0.10
    passed = 有适用检查器
             and 没有硬检查器失败（schema/assert 是 veto，一票否决）
             and coverage >= min_coverage（默认 0.30，防止只凭一个弱检查器发证）
             and score >= threshold

  为什么硬检查器要 veto：证书的作用是"敢不敢交答案"。结构契约或语义断言
  明确违反时，无论统计证据多好看都不许发证 —— 否则证书会奖励"自信地错"。
  为什么软失败不 veto：一致性/熵未达标是"值得警惕"，不是"确定错误"；
  由 score 扣分体现，并写进 notes，让 runner 的决策层看到这个信号。

== 六个角色（同一个原语，不同用途） ==
见 ROLE_PRESETS：gate（推理门禁，P0 默认）/ coverage（覆盖定义）/
artifact（工件验收）/ train_gate（训练门禁）/ exam（考卷）/ conflict（冲突仲裁）。
P0 只把 gate 做到可用可测；其余预设是同一聚合器换了权重与阈值，
等 P1/P2 有真实 trace 后再用数据校准（不要在这里拍脑袋改，改要留记录）。
"""

from __future__ import annotations

import math
from typing import Any

from .common import CheckerResult

#: 检查器名固定顺序（写报告、拼 cert 都按这个顺序）。
CHECKER_NAMES: tuple[str, ...] = ("schema", "assert", "consistency", "entropy")
#: 硬约束：明确失败即一票否决。
HARD_CHECKERS: tuple[str, ...] = ("schema", "assert")
#: 软证据：只参与打分，不否决。
SOFT_CHECKERS: tuple[str, ...] = ("consistency", "entropy")

DEFAULT_WEIGHTS: dict[str, float] = {
    "schema": 0.35,
    "assert": 0.30,
    "consistency": 0.20,
    "entropy": 0.15,
}
DEFAULT_PASS_SCORE = 0.80
DEFAULT_MIN_COVERAGE = 0.30
DEFAULT_SOFT_ONLY_PENALTY = 0.10
MAX_NOTES = 60
MAX_NOTE_CHARS = 400

#: 与 Trace.cert 兼容的字段集合（顺序即输出顺序）。
CERT_KEYS: tuple[str, ...] = (
    "schema", "assert", "consistency", "entropy", "passed", "score", "notes",
)


def normalize_weights(weights: Any | None) -> dict[str, float]:
    """校验并规整权重。非法配置抛 ValueError（这是编程错误，不是数据错误）。"""
    if weights is None:
        return dict(DEFAULT_WEIGHTS)
    if not isinstance(weights, dict):
        raise ValueError(f"weights 必须是 dict，实际 {type(weights).__name__}")
    unknown = set(weights) - set(CHECKER_NAMES)
    if unknown:
        raise ValueError(f"未知检查器权重: {sorted(unknown)}；"
                         f"只允许 {list(CHECKER_NAMES)}")
    out: dict[str, float] = {}
    for name in CHECKER_NAMES:
        if name not in weights:
            raise ValueError(f"weights 缺少检查器 {name!r}（四个都必须给，避免隐式默认）")
        value = weights[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"weights[{name!r}] 必须是数字，实际 {type(value).__name__}")
        value = float(value)
        if math.isnan(value) or math.isinf(value) or value < 0:
            raise ValueError(f"weights[{name!r}] 必须是有限非负数，实际 {value}")
        out[name] = value
    total = sum(out.values())
    if total <= 0:
        raise ValueError("weights 之和必须为正数")
    return out


def _require_unit(value: Any, name: str, default: float, *,
                  allow_above_one: bool = False) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须是数字，实际 {type(value).__name__}")
    value = float(value)
    upper = 2.0 if allow_above_one else 1.0
    if math.isnan(value) or math.isinf(value) or value < 0.0 or value > upper:
        raise ValueError(f"{name} 必须在 [0,{upper}] 内，实际 {value}")
    return value


def _short(text: str, limit: int = MAX_NOTE_CHARS) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "…"


def _cap_notes(notes: list[str]) -> list[str]:
    out = [_short(n) for n in notes if str(n).strip()]
    if len(out) > MAX_NOTES:
        extra = len(out) - MAX_NOTES
        out = out[:MAX_NOTES] + [f"…（另有 {extra} 条 notes 被截断）"]
    return out


def make_failed_cert(note: str, *, score: float = 0.0) -> dict[str, Any]:
    """构造一张"未发证"的证书（用于内部异常兜底等场景）。"""
    return {
        "schema": None, "assert": None, "consistency": None, "entropy": None,
        "passed": False, "score": float(score),
        "notes": _cap_notes([note]),
    }


def aggregate(results: dict[str, CheckerResult] | None, *,
              weights: dict[str, float] | None = None,
              pass_score: float = DEFAULT_PASS_SCORE,
              min_coverage: float = DEFAULT_MIN_COVERAGE,
              soft_only_penalty: float = DEFAULT_SOFT_ONLY_PENALTY,
              extra_notes: list[str] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """把四个检查器结果聚合成证书。返回 (cert, detail)。

    results 里缺失的检查器视为"不适用"。Cert 字段严格限定为 CERT_KEYS，
    额外信息只放在 detail（不污染 Trace.cert）。
    """
    w = normalize_weights(weights)
    pass_score = _require_unit(pass_score, "pass_score", DEFAULT_PASS_SCORE)
    min_coverage = _require_unit(min_coverage, "min_coverage", DEFAULT_MIN_COVERAGE)
    soft_only_penalty = _require_unit(soft_only_penalty, "soft_only_penalty",
                                      DEFAULT_SOFT_ONLY_PENALTY)
    results = results or {}

    applicable: dict[str, CheckerResult] = {}
    for name in CHECKER_NAMES:
        result = results.get(name)
        if result is not None and result.applicable:
            applicable[name] = result

    # -- cert 的四个检查器字段 ----------------------------------------
    cert: dict[str, Any] = {
        "schema": None, "assert": None, "consistency": None, "entropy": None,
        "passed": False, "score": 0.0, "notes": [],
    }
    for name in CHECKER_NAMES:
        result = applicable.get(name)
        if result is None:
            continue
        if name == "entropy":
            value = result.detail.get("entropy")
            cert["entropy"] = float(value) if isinstance(value, (int, float)) else None
        else:
            cert[name] = bool(result.ok)

    # -- 分数 ----------------------------------------------------------
    total_weight = sum(w.values())
    covered_weight = sum(w[name] for name in applicable)
    sub_scores: dict[str, float] = {}
    for name, result in applicable.items():
        if name == "entropy":
            sub = result.score if result.score is not None else 0.0
        elif name == "consistency":
            sub = result.score if result.score is not None else (1.0 if result.ok else 0.0)
        else:
            sub = 1.0 if result.ok else 0.0
        sub_scores[name] = max(0.0, min(1.0, float(sub)))
    weighted = sum(w[name] * sub_scores[name] for name in applicable)
    score = weighted / covered_weight if covered_weight > 0 else 0.0
    coverage = covered_weight / total_weight if total_weight > 0 else 0.0

    hard_applicable = [n for n in applicable if n in HARD_CHECKERS]
    hard_failed = [n for n in hard_applicable if applicable[n].ok is False]
    threshold = pass_score + (0.0 if hard_applicable else soft_only_penalty)

    passed = (
        bool(applicable)
        and not hard_failed
        and coverage + 1e-9 >= min_coverage
        and score + 1e-9 >= threshold
    )

    # -- notes ---------------------------------------------------------
    notes: list[str] = list(extra_notes or [])
    for name in CHECKER_NAMES:
        result = results.get(name)
        if result is not None:
            # 适用的检查器给出结论；不适用的给出"为什么没这项检查"，
            # 两者都必须进 notes：证书要能解释自己为什么没发。
            notes.extend(result.notes)
    notes.append(
        f"聚合: score={score:.3f} coverage={coverage:.2f} "
        f"threshold={threshold:.2f} 适用检查器={list(applicable) or '无'}"
    )
    inapplicable = [n for n in CHECKER_NAMES
                    if results.get(n) is not None and n not in applicable]
    if not applicable:
        if inapplicable:
            notes.append(f"聚合: 检查器 {inapplicable} 均不适用（见上方原因）→ 保守不发证")
        else:
            notes.append("聚合: 未提供任何可判定的检查器 → 保守不发证（没有证据就没有证书）")
    else:
        if hard_failed:
            notes.append(f"聚合: 硬约束未通过 {hard_failed} → 一票否决")
        if not hard_applicable:
            notes.append(f"聚合: 仅统计证据（无 schema/assert），门槛提高到 {threshold:.2f}")
        if coverage + 1e-9 < min_coverage:
            notes.append(
                f"聚合: 证据覆盖不足（coverage={coverage:.2f} < {min_coverage:.2f}），不发证")
        if score + 1e-9 < threshold:
            notes.append(f"聚合: 综合分 {score:.3f} < 阈值 {threshold:.2f}，不发证")
        if passed:
            notes.append("聚合: 发证（passed=True）")

    cert["passed"] = bool(passed)
    cert["score"] = round(float(score), 4)
    cert["notes"] = _cap_notes(notes)

    detail = {
        "score": round(float(score), 6),
        "coverage": round(float(coverage), 6),
        "threshold": round(float(threshold), 6),
        "pass_score": pass_score,
        "min_coverage": min_coverage,
        "soft_only_penalty": soft_only_penalty,
        "weights": {k: round(v, 6) for k, v in w.items()},
        "applicable": list(applicable),
        "hard_applicable": hard_applicable,
        "hard_failed": hard_failed,
        "sub_scores": {k: round(v, 6) for k, v in sub_scores.items()},
        "passed": bool(passed),
    }
    return cert, detail


def validate_cert(cert: Any) -> list[str]:
    """检查一张证书是否与 Trace.cert 约定兼容。返回问题列表（空=合规）。"""
    problems: list[str] = []
    if not isinstance(cert, dict):
        return [f"cert 必须是 dict，实际 {type(cert).__name__}"]
    missing = [k for k in CERT_KEYS if k not in cert]
    if missing:
        problems.append(f"缺少字段: {missing}")
    extra = [k for k in cert if k not in CERT_KEYS]
    if extra:
        problems.append(f"多余字段: {extra}")
    for name in ("schema", "assert", "consistency"):
        value = cert.get(name)
        if value is not None and not isinstance(value, bool):
            problems.append(f"{name} 必须是 bool 或 None，实际 {type(value).__name__}")
    entropy = cert.get("entropy")
    if entropy is not None:
        if isinstance(entropy, bool) or not isinstance(entropy, (int, float)):
            problems.append(f"entropy 必须是 float 或 None，实际 {type(entropy).__name__}")
        elif math.isnan(float(entropy)) or not (0.0 <= float(entropy) <= 1.0):
            problems.append(f"entropy 必须在 [0,1] 内，实际 {entropy}")
    passed = cert.get("passed")
    if not isinstance(passed, bool):
        problems.append(f"passed 必须是 bool，实际 {type(passed).__name__}")
    score = cert.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        problems.append(f"score 必须是 float，实际 {type(score).__name__}")
    elif math.isnan(float(score)) or not (0.0 <= float(score) <= 1.0):
        problems.append(f"score 必须在 [0,1] 内，实际 {score}")
    notes = cert.get("notes")
    if not isinstance(notes, list) or not all(isinstance(n, str) for n in notes):
        problems.append("notes 必须是字符串列表")
    return problems


# ---------------------------------------------------------------- 六个角色

ROLE_PRESETS: dict[str, dict[str, Any]] = {
    "gate": {
        "description": "①推理门禁（P0 默认）：要不要把本地答案直接交给用户",
        "weights": dict(DEFAULT_WEIGHTS),
        "pass_score": 0.80, "min_coverage": 0.30,
        "consistency_tau": 0.75, "entropy_tau": 0.35,
        "soft_only_penalty": 0.10,
    },
    "coverage": {
        "description": "②覆盖定义：某技能「算不算覆盖」（只要求结构契约稳定）",
        "weights": {"schema": 0.40, "assert": 0.20, "consistency": 0.25, "entropy": 0.15},
        "pass_score": 0.75, "min_coverage": 0.30,
        "consistency_tau": 0.70, "entropy_tau": 0.35, "soft_only_penalty": 0.10,
    },
    "artifact": {
        "description": "③工件验收：产物（文件/代码/JSON）是否可入库，偏重显式契约",
        "weights": {"schema": 0.45, "assert": 0.35, "consistency": 0.10, "entropy": 0.10},
        "pass_score": 0.85, "min_coverage": 0.40,
        "consistency_tau": 0.75, "entropy_tau": 0.35, "soft_only_penalty": 0.10,
    },
    "train_gate": {
        "description": "④训练门禁：这个技能值不值得训（偏重稳定/低熵，弱化显式契约）",
        "weights": {"schema": 0.20, "assert": 0.20, "consistency": 0.30, "entropy": 0.30},
        "pass_score": 0.70, "min_coverage": 0.50,
        "consistency_tau": 0.70, "entropy_tau": 0.30, "soft_only_penalty": 0.10,
    },
    "exam": {
        "description": "⑤考卷：已训模型的上线考试，判据最严（一题不过即不过）",
        "weights": {"schema": 0.30, "assert": 0.40, "consistency": 0.15, "entropy": 0.15},
        "pass_score": 0.90, "min_coverage": 0.40,
        "consistency_tau": 0.80, "entropy_tau": 0.35, "soft_only_penalty": 0.10,
    },
    "conflict": {
        "description": "⑥冲突仲裁：本地与云端答案冲突时，判谁的证据更强",
        "weights": {"schema": 0.25, "assert": 0.25, "consistency": 0.30, "entropy": 0.20},
        "pass_score": 0.75, "min_coverage": 0.40,
        "consistency_tau": 0.70, "entropy_tau": 0.35, "soft_only_penalty": 0.10,
    },
}
