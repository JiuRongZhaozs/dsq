"""确定性"参考行为"：任务类型识别、难度估计、标准答案、判分。

P0 没有真实标注集，因此这里提供一套 **确定性、零外部依赖** 的合成 oracle：

* ``difficulty_of``     给每个 prompt 一个 [0, 1] 的难度（长度 / 步骤 / 推理 / 代码…）。
* ``canonical_answer``  给出该 prompt 的"标准答案"（如 ``摘要#a1b2c3d4``）。
* ``answer_matches``    归一化后的判分（精确匹配或包含 gold）。

MockAdapter 用它决定答对/答错；demo 用它给合成轨迹打正确性标签。
真实任务没有 gold 时，outcome 里的正确性字段一律留 ``None``（不伪造标注）。
"""

from __future__ import annotations

from helix.core import grade as core_grade
from helix.core import normalize_text, tokens

from .hashutil import hhex

KINDS: tuple[str, ...] = (
    "summarize",
    "translate",
    "extract",
    "classify",
    "math",
    "code",
    "plan",
    "qa",
)

KIND_LABELS: dict[str, str] = {
    "summarize": "摘要",
    "translate": "翻译",
    "extract": "抽取",
    "classify": "分类",
    "math": "计算",
    "code": "代码",
    "plan": "计划",
    "qa": "问答",
}

# 各任务类型的"固有难度"基线：代码/数学/计划天然比分类/摘要难。
KIND_BASE_DIFFICULTY: dict[str, float] = {
    "summarize": 0.30,
    "translate": 0.40,
    "extract": 0.45,
    "classify": 0.25,
    "math": 0.62,
    "code": 0.70,
    "plan": 0.60,
    "qa": 0.35,
}

# 注意：迭代顺序即 tie-break 顺序（先命中者优先）。
_KIND_KEYWORDS: dict[str, tuple[str, ...]] = {
    "summarize": ("总结", "概括", "摘要", "一句话", "要点", "summarize"),
    "translate": ("翻译", "译成", "译为", "translate", "英文", "中文"),
    "extract": ("抽取", "提取", "字段", "金额", "日期", "人名", "邮箱", "extract"),
    "classify": ("分类", "判断", "属于哪", "正面", "负面", "标签", "classify"),
    "math": ("计算", "多少", "等于", "求值", "算式", "还剩", "总共", "折扣"),
    "code": ("代码", "函数", "def ", "报错", "异常", "python", "bug", "接口"),
    "plan": ("计划", "步骤", "方案", "安排", "议程", "规划", "设计"),
    "qa": ("回答", "根据", "资料", "问：", "为什么"),
}

_STEP_WORDS = ("步骤", "然后", "接着", "逐步", "分步", "先", "再")
_REASON_WORDS = ("证明", "推理", "为什么", "比较", "分析", "权衡", "解释")


def detect_kind(text: str) -> str:
    """基于关键词的任务类型识别。无信号时退化为 qa。"""
    t = (text or "").lower()
    best_kind = "qa"
    best_score = 0
    for kind in KINDS:
        score = sum(1 for kw in _KIND_KEYWORDS.get(kind, ()) if kw in t)
        if score > best_score:
            best_kind, best_score = kind, score
    return best_kind


def difficulty_of(text: str) -> float:
    """难度 ∈ [0, 1]。同一 prompt 恒定，跨进程一致。"""
    t = text or ""
    kind = detect_kind(t)
    toks = tokens(t)
    length_term = min(1.0, len(toks) / 80.0)

    d = 0.55 * KIND_BASE_DIFFICULTY[kind] + 0.30 * length_term
    if any(k in t for k in _STEP_WORDS):
        d += 0.06
    if any(k in t for k in _REASON_WORDS):
        d += 0.08
    if t.count("?") + t.count("？") >= 2:
        d += 0.05
    if any(k in t for k in ("代码", "函数", "def ", "报错", "bug")):
        d += 0.05
    if len(t) > 300:
        d += 0.05
    return round(min(1.0, max(0.0, d)), 4)


def canonical_answer(text: str) -> str:
    """确定性"标准答案"。形式：``<类型标签>#<8 位十六进制>``。"""
    kind = detect_kind(text or "")
    return f"{KIND_LABELS[kind]}#{hhex(text or '', 8)}"


def answer_matches(answer: str, gold: str) -> bool:
    """统一判分口径（helix.core.judge.grade）。

    结构感知：语义相同的 JSON 不会因为代码块围栏 / 空格 / 数字字符串
    差异被判错——实测这三类差异曾把云端判分压到 33%。
    """
    return bool(core_grade(answer, gold))


def grade_answer(answer: str, gold: str | None) -> bool | None:
    """有 gold 才判分，否则返回 None（未知，不是 False）。"""
    if not gold:
        return None
    return answer_matches(answer or "", gold)
