"""统一判分与结构比较（全系统唯一口径）。

为什么必须统一：实测发现三处各自为政的实现会把语义相同的答案判成不同——
  * runner 的 answers_agree：归一化后精确相等（代码块围栏/空格差异即判否）
  * runner 的 answer_matches：gold 子串匹配（`"500"` vs `500` 判否）
  * certs 的一致性检查：词级 Jaccard（日期格式差异判否）
结果就是**假阴性 → 无效升级 → G1 门禁永远 FAIL**。

这里给出唯一口径：
  grade(answer, gold)        —— 有标准答案时的判分
  answers_equal(a, b)        —— 两个答案是否语义相同（跨模型一致性）
  structural_similarity(a,b) —— 结构相似度明细（供证书/分析复用）

判分优先级：
  1. 两侧都能解析为 JSON  → 结构相似度 ≥ TAU_JSON 判对
  2. 否则归一化文本：去标点/空白/大小写后相等，或 gold 作为子串出现
"""

from __future__ import annotations

import json
import re
from typing import Any

#: 结构化答案判对阈值。0.9 意味着"键全对 + 取值几乎全对"，
#: 单键且值不同时最高只能到 0.6，绝不会被结构漂亮蒙混过去。
TAU_JSON = 0.9

_MAX_FLATTEN_DEPTH = 4
_MAX_KEYS = 512
_DIGITS_RE = re.compile(r"\d+")
_PUNCT_RE = re.compile(r"[\s\u3000。，、；：？！“”‘’（）()\[\]{}<>,.;:?!\"'`~@#$%^&*_+=|\\/-]+")
_FENCE_RE = re.compile(r"^```[a-zA-Z0-9]*\s*|\s*```$")


def strip_fence(s: str) -> str:
    t = (s or "").strip()
    if t.startswith("```"):
        t = _FENCE_RE.sub("", t)
    return t.strip()


def parse_json_loose(s: str) -> Any | None:
    """尽力从答案里取出 JSON 值；取不到返回 None（不抛异常）。"""
    if not s:
        return None
    t = strip_fence(s)
    for candidate in (t, _first_balanced(t)):
        if not candidate:
            continue
        try:
            return json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
    return None


def _first_balanced(s: str) -> str:
    for i, ch in enumerate(s):
        if ch in "{[":
            depth = 0
            for j in range(i, min(len(s), i + 100_000)):
                if s[j] in "{[":
                    depth += 1
                elif s[j] in "}]":
                    depth -= 1
                    if depth == 0:
                        return s[i:j + 1]
            break
    return ""


def _kind(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "num"
    if isinstance(v, str):
        return "str"
    if isinstance(v, (list, tuple)):
        return "list"
    if isinstance(v, dict):
        return "dict"
    return type(v).__name__


def _digits_of(s: str) -> list[int]:
    return [int(x) for x in _DIGITS_RE.findall(s)]


def _value_match(a: Any, b: Any) -> float:
    """叶子取值一致度：1.0 相同 / 0.8 数值与数字字符串等价 / 0.7 仅格式不同 / 0 真不同。"""
    ka, kb = _kind(a), _kind(b)
    if ka == "num" and kb == "str":
        return 0.8 if _digits_of(str(a)) == _digits_of(b) and _digits_of(b) else 0.0
    if ka == "str" and kb == "num":
        return 0.8 if _digits_of(a) == _digits_of(str(b)) and _digits_of(a) else 0.0
    if ka != kb:
        return 0.0
    if ka in ("num", "bool", "null"):
        return 1.0 if a == b else 0.0
    if ka == "str":
        if a.strip() == b.strip():
            return 1.0
        da, db = _digits_of(a), _digits_of(b)
        if da and da == db:
            return 0.7
        return 0.0
    return 1.0 if a == b else 0.0


def _flatten(obj: Any, prefix: str = "", depth: int = 0,
             out: dict[str, tuple[str, Any]] | None = None) -> dict[str, tuple[str, Any]]:
    if out is None:
        out = {}
    if depth > _MAX_FLATTEN_DEPTH or len(out) > _MAX_KEYS:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, (dict, list)) and depth < _MAX_FLATTEN_DEPTH:
                _flatten(v, path, depth + 1, out)
            else:
                out[path] = (_kind(v), v)
    elif isinstance(obj, list):
        out[prefix or "$"] = ("list", f"len={len(obj)}")
        for i, v in enumerate(obj[:32]):
            path = f"{prefix}[{i}]"
            if isinstance(v, (dict, list)) and depth < _MAX_FLATTEN_DEPTH:
                _flatten(v, path, depth + 1, out)
            else:
                out[path] = (_kind(v), v)
    else:
        out[prefix or "$"] = (_kind(obj), obj)
    return out


def structural_similarity(a: Any, b: Any) -> tuple[float, dict[str, Any]]:
    """两个已解析 JSON 值的结构相似度 ∈ [0,1]。

    score = 0.4·键路径 Jaccard + 0.4·共同键取值一致率 + 0.2·类型一致率
    """
    fa, fb = _flatten(a), _flatten(b)
    ka, kb = set(fa), set(fb)
    union = ka | kb
    key_jac = len(ka & kb) / len(union) if union else 1.0
    common = ka & kb
    if common:
        val = sum(_value_match(fa[k][1], fb[k][1]) for k in common) / len(common)
        # 类型一致：严格同类型，或数值与数字字符串等价（500 vs "500"）
        # 后者在真实小模型输出里极常见，不该判错。
        typ = sum(1 for k in common
                  if fa[k][0] == fb[k][0] or _value_match(fa[k][1], fb[k][1]) >= 0.8) / len(common)
    else:
        val = typ = 0.0
    sim = 0.4 * key_jac + 0.4 * val + 0.2 * typ
    return sim, {
        "key_jaccard": round(key_jac, 4),
        "value_agree": round(val, 4),
        "type_agree": round(typ, 4),
        "keys_a": len(ka), "keys_b": len(kb), "keys_common": len(common),
    }


def normalize_for_match(s: str) -> str:
    return _PUNCT_RE.sub("", (s or "").lower())


def answers_equal(a: str, b: str, tau: float = TAU_JSON) -> bool:
    """两个答案是否语义相同。空答案永不相同。"""
    if not (a or "").strip() or not (b or "").strip():
        return False
    oa, ob = parse_json_loose(a), parse_json_loose(b)
    if oa is not None and ob is not None:
        sim, _ = structural_similarity(oa, ob)
        return sim >= tau
    na, nb = normalize_for_match(a), normalize_for_match(b)
    if not na or not nb:
        return False
    return na == nb or na in nb or nb in na


def grade(answer: str, gold: str | None, tau: float = TAU_JSON) -> bool | None:
    """有 gold 才判分，没有返回 None（未知 ≠ 错）。"""
    if not gold:
        return None
    ans = (answer or "").strip()
    if not ans:
        return False
    oa, og = parse_json_loose(ans), parse_json_loose(gold)
    if oa is not None and og is not None:
        sim, _ = structural_similarity(oa, og)
        return sim >= tau
    na, ng = normalize_for_match(ans), normalize_for_match(gold)
    if not ng:
        return None
    return na == ng or ng in na
