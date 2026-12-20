"""工件（Artifact）：把智能结晶成"本地可确定性执行的东西"。

这是 HELIX 的核心假设所在：
    classify 的本质是「把一句话映射到 N 个标签之一」——
    这件事**不需要神经网络**，需要一条判定规则。
    而规则可以由云端离线写好、验证好，然后永久免费地在本地执行，
    且对错**可判定**（不依赖模型、不依赖云端）。

工件与"提示词"的区别只有一条：**执行结果是确定的**。
同样的输入，跑一万次得同一个答案，不需要采样、不需要温度、不需要模型。

判定一个工件是否合格（P2 章程）：
    在云端完全不参与的前提下，它能否把证书精确率推到 ≥95%？
做不到就不算工件。

当前只实现最基础的一种：**决策列表（decision list）**。

    {
      "kind": "decision_list",
      "skill": "classify",
      "labels": ["投诉", "咨询", "表扬", "其他"],
      "rules": [
        {"id": "r1", "any": ["投诉", "差评", "退款"], "label": "投诉"},
        {"id": "r2", "all": ["请问", "怎么"],        "label": "咨询"}
      ],
      "on_no_match": "abstain"        // abstain | <label>
    }

匹配语义（全部对**归一化后的小写文本**做）：
  any   : 命中任意一个子串
  all   : 同时命中全部子串
  none  : 一个都不命中
  regex : 正则搜索（受长度限制，防 ReDoS 的基本约束）

规则按顺序求值，**第一条命中的规则决定标签**；全部不命中则按 on_no_match 处理。
`abstain` 表示"不判，交给云端"——这是精度换覆盖率的关键开关，不是失败。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

MAX_TEXT = 8000
MAX_RULES = 200
MAX_PATTERN = 200

KINDS = ("decision_list",)


class ArtifactInvalid(ValueError):
    """工件不合法。加载期就报错，绝不带病执行。"""


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


@dataclass
class Rule:
    rid: str
    label: str | None
    any_: list[str] = field(default_factory=list)
    all_: list[str] = field(default_factory=list)
    none_: list[str] = field(default_factory=list)
    regex: str = ""

    def matches(self, text: str) -> bool:
        if self.any_ and not any(w in text for w in self.any_):
            return False
        if self.all_ and not all(w in text for w in self.all_):
            return False
        if self.none_ and any(w in text for w in self.none_):
            return False
        if self.regex:
            try:
                if not re.search(self.regex, text):
                    return False
            except re.error:
                return False
        return True


@dataclass
class DecisionList:
    skill: str
    labels: list[str]
    rules: list[Rule]
    on_no_match: str = "abstain"
    raw: dict[str, Any] = field(default_factory=dict)

    # -- 加载与校验 ----------------------------------------------------
    @classmethod
    def from_dict(cls, d: Any) -> "DecisionList":
        if not isinstance(d, dict):
            raise ArtifactInvalid(f"工件必须是对象，实际 {type(d).__name__}")
        kind = d.get("kind")
        if kind not in KINDS:
            raise ArtifactInvalid(f"不支持的工件类型: {kind!r}（支持 {KINDS}）")
        labels = d.get("labels")
        if not isinstance(labels, list) or not labels or not all(isinstance(x, str) for x in labels):
            raise ArtifactInvalid("labels 必须是非空字符串数组")
        raw_rules = d.get("rules")
        if not isinstance(raw_rules, list) or not raw_rules:
            raise ArtifactInvalid("rules 必须是非空数组")
        if len(raw_rules) > MAX_RULES:
            raise ArtifactInvalid(f"规则数 {len(raw_rules)} 超过上限 {MAX_RULES}")

        rules: list[Rule] = []
        for i, r in enumerate(raw_rules):
            if not isinstance(r, dict):
                raise ArtifactInvalid(f"rules[{i}] 必须是对象")
            label = r.get("label")
            if label not in labels:
                raise ArtifactInvalid(f"rules[{i}].label={label!r} 不在 labels 里")
            conds = [r.get("any"), r.get("all"), r.get("none")]
            if not any(conds) and not r.get("regex"):
                raise ArtifactInvalid(f"rules[{i}] 没有任何条件（会无条件命中，危险）")
            for name, val in zip(("any", "all", "none"), conds):
                if val is not None and (not isinstance(val, list)
                                        or not all(isinstance(x, str) for x in val)):
                    raise ArtifactInvalid(f"rules[{i}].{name} 必须是字符串数组")
            rx = r.get("regex") or ""
            if rx and len(rx) > MAX_PATTERN:
                raise ArtifactInvalid(f"rules[{i}].regex 过长（>{MAX_PATTERN}）")
            rules.append(Rule(
                rid=str(r.get("id") or f"r{i}"),
                label=label,
                any_=[normalize(x) for x in (r.get("any") or [])],
                all_=[normalize(x) for x in (r.get("all") or [])],
                none_=[normalize(x) for x in (r.get("none") or [])],
                regex=rx,
            ))

        on_no_match = d.get("on_no_match", "abstain")
        if on_no_match != "abstain" and on_no_match not in labels:
            raise ArtifactInvalid(f"on_no_match={on_no_match!r} 必须是 abstain 或 labels 之一")

        return cls(skill=str(d.get("skill") or ""), labels=labels, rules=rules,
                   on_no_match=on_no_match, raw=d)

    # -- 执行 ----------------------------------------------------------
    def run(self, text: str) -> tuple[str | None, str]:
        """返回 (label 或 None, 命中的规则 id 或 reason)。确定性，无模型。"""
        t = normalize(text)[:MAX_TEXT]
        for r in self.rules:
            if r.matches(t):
                return r.label, r.rid
        return (None if self.on_no_match == "abstain" else self.on_no_match), "on_no_match"

    def to_dict(self) -> dict[str, Any]:
        return self.raw


def load(obj: dict[str, Any]) -> DecisionList:
    return DecisionList.from_dict(obj)


# 确定性前置层（放在文件末尾避免循环导入）
from .ensemble import DeterministicLayer, Resolution  # noqa: E402,F401
