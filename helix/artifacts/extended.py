"""扩展工件（extended_list）：在 decision_list 之上加"被怀疑缺失的表达力"。

**本模块不改动 `decision_list` 的任何行为**，只是并列的第二种工件类型。
`decision_list` 的语义、校验、执行全部原样保留（`helix/tests` 依赖它）。

为什么要这个模块：
    P2 的两个工件在 262 条未见样本上覆盖 38%、精确率 95.0%（点估计），
    5% 的错误几乎全是语用歧义（"请大家确认**是否**参加"被判咨询、
    "这让我怎么接受？"这种反问式投诉被判咨询）。
    于是有个假设需要被证伪：**是不是规则表达力不够？**

    如果表达力不够，那就把常见的那几种更强的字符串判据都给它：
      * `min_len` / `max_len`  —— 按归一化后字符数的长度闸门（长通知文 vs 短提问）
      * `min_hits`             —— `any` 里至少命中 k 个（要求"多条证据同时出现"）
      * `weighted`             —— 关键词带权重，累计分 ≥ 阈值才命中（分级证据）
      * `regex_any`            —— 多个正则任一命中（形态类判据：反问、请求式）
    如果这四种都救不了精度，那就说明瓶颈不在表达力。

工件形态（`kind` 必须是 `extended_list`）::

    {
      "kind": "extended_list",
      "skill": "classify",
      "labels": ["投诉", "咨询", "表扬", "其他"],
      "rules": [
        {"id": "r1", "label": "投诉", "any": ["退款", "没人管"], "min_hits": 2},
        {"id": "r2", "label": "咨询", "regex_any": ["[?？]\\\\s*$"], "max_len": 40},
        {"id": "r3", "label": "其他", "min_len": 40, "all": ["请", "会议"],
         "weighted": {"请": 1.0, "会议": 1.5}, "threshold": 2.0}
      ],
      "on_no_match": "abstain"
    }

匹配语义（一律对**归一化后的小写文本**做，与 decision_list 完全一致）：
  min_len/max_len : 归一化后字符数必须落在 [min_len, max_len] 区间内
  any             : 命中 `any` 中**至少 min_hits 个**（默认 1，"至少一个"与旧语义兼容）
  all             : 同时命中全部子串
  none            : 一个都不命中
  regex_any       : **任一**正则命中（旧版只有单条 regex）
  weighted        : 命中关键词的权重求和 ≥ threshold

规则按顺序求值，**第一条命中的规则决定标签**，其余照抄 decision_list。
所有条件之间是 AND；同类条件内部见上面的语义。

加载期硬校验（比 decision_list 更严，宁可拒绝也不带病执行）：
  * `kind` / `labels` / `rules` 的形状与数量上限；
  * 标签必须在 `labels` 里；未知字段直接报错（防拼写错误静默失效）；
  * **必须有正向锚点**：一条只有 `none` / 只有长度闸门的规则会（近似）无条件命中，
    危险，直接拒绝；
  * 关键词不得为空/纯空白（空串 `in` 任何文本都为真，是个静默地雷）；
  * `min_hits ≥ 1`、`min_hits ≤ len(any)`、`min_len ≤ max_len`；
  * 正则**加载期编译**：编译不过就报错；长度超限、疑似灾难性回溯的嵌套量词也拒绝；
  * 权重规则必须给 `threshold`，且阈值必须可达（≤ 正权重之和），否则规则永不命中。

确定性保证：不依赖模型、不依赖采样、不依赖语言环境；同样的输入永远同样的输出。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from . import MAX_PATTERN, MAX_RULES, MAX_TEXT, ArtifactInvalid, normalize

KIND = "extended_list"
KINDS = (KIND,)

# 数量与长度上限（与 decision_list 同一套常量，外加本类型自己的）
MAX_KEYWORDS = 64          # 单个 any/all/none 数组的关键词数上限
MAX_KEYWORD = MAX_PATTERN  # 单个关键词的字符数上限（200）
MAX_REGEX_PER_RULE = 8     # 单条规则的 regex_any 条数上限
MAX_WEIGHTS = 128          # 单条规则的加权词表长度上限
MAX_LEN = 100_000          # 长度闸门的量级上限（防手滑写错位数）

RULE_KEYS = frozenset({
    "id", "label", "any", "all", "none", "regex_any",
    "weighted", "threshold", "min_len", "max_len", "min_hits",
})
LIST_KEYS = frozenset({"kind", "skill", "labels", "rules", "on_no_match", "meta"})

# 明显的嵌套量词（(?:a+)+ 这类灾难性回溯的常见形态）。
# 这是个保守启发式：宁可漏放，也不让工件把本地拖死。
_NESTED_QUANT = re.compile(r"[+*}]\)[*+{]")


def _is_int(x: Any) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def _is_num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


@dataclass
class ExtendedRule:
    """一条扩展规则。所有条件 AND；同类条件内部语义见模块 docstring。"""

    rid: str
    label: str | None
    any_: list[str] = field(default_factory=list)
    all_: list[str] = field(default_factory=list)
    none_: list[str] = field(default_factory=list)
    regex_any: list[re.Pattern[str]] = field(default_factory=list)
    weights: list[tuple[str, float]] = field(default_factory=list)
    threshold: float | None = None
    min_len: int | None = None
    max_len: int | None = None
    min_hits: int = 1

    # -- 执行 ----------------------------------------------------------
    def matches(self, text: str, n_chars: int) -> bool:
        """text 已归一化（可能已按 MAX_TEXT 截断）；n_chars 是归一化后的全长。"""
        if self.min_len is not None and n_chars < self.min_len:
            return False
        if self.max_len is not None and n_chars > self.max_len:
            return False
        if self.any_:
            hits = 0
            for w in self.any_:
                if w in text:
                    hits += 1
                    if hits >= self.min_hits:
                        break
            if hits < self.min_hits:
                return False
        if self.all_ and not all(w in text for w in self.all_):
            return False
        if self.none_ and any(w in text for w in self.none_):
            return False
        if self.regex_any and not any(rx.search(text) for rx in self.regex_any):
            return False
        if self.weights:
            score = 0.0
            for w, weight in self.weights:
                if w in text:
                    score += weight
            if self.threshold is None or score < self.threshold:
                return False
        return True

    def anchor_terms(self) -> list[str]:
        """规则的正向锚点（可读形式，用于报告与自检）。"""
        terms = list(self.any_) + list(self.all_) + [w for w, _ in self.weights]
        terms += [rx.pattern for rx in self.regex_any]
        return terms


@dataclass
class ExtendedList:
    skill: str
    labels: list[str]
    rules: list[ExtendedRule]
    on_no_match: str = "abstain"
    meta: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    # -- 加载与校验 ----------------------------------------------------
    @classmethod
    def from_dict(cls, d: Any) -> "ExtendedList":
        if not isinstance(d, dict):
            raise ArtifactInvalid(f"工件必须是对象，实际 {type(d).__name__}")
        unknown = sorted(set(d) - LIST_KEYS)
        if unknown:
            raise ArtifactInvalid(f"工件含未知字段：{unknown}（拼错会静默失效，故拒绝）")
        kind = d.get("kind")
        if kind != KIND:
            raise ArtifactInvalid(f"不支持的工件类型: {kind!r}（本模块支持 {KIND}）")

        labels = d.get("labels")
        if (not isinstance(labels, list) or not labels
                or not all(isinstance(x, str) and x for x in labels)):
            raise ArtifactInvalid("labels 必须是非空字符串数组")
        if len(set(labels)) != len(labels):
            raise ArtifactInvalid(f"labels 有重复：{labels}")

        raw_rules = d.get("rules")
        if not isinstance(raw_rules, list) or not raw_rules:
            raise ArtifactInvalid("rules 必须是非空数组")
        if len(raw_rules) > MAX_RULES:
            raise ArtifactInvalid(f"规则数 {len(raw_rules)} 超过上限 {MAX_RULES}")

        rules: list[ExtendedRule] = []
        seen_ids: set[str] = set()
        for i, r in enumerate(raw_rules):
            where = f"rules[{i}]"
            if not isinstance(r, dict):
                raise ArtifactInvalid(f"{where} 必须是对象")
            unknown = sorted(set(r) - RULE_KEYS)
            if unknown:
                raise ArtifactInvalid(f"{where} 含未知字段：{unknown}")
            label = r.get("label")
            if label not in labels:
                raise ArtifactInvalid(f"{where}.label={label!r} 不在 labels 里")

            # 子串条件
            kw_lists: dict[str, list[str]] = {}
            for name in ("any", "all", "none"):
                val = r.get(name)
                if val is None:
                    kw_lists[name] = []
                    continue
                if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                    raise ArtifactInvalid(f"{where}.{name} 必须是字符串数组")
                if len(val) > MAX_KEYWORDS:
                    raise ArtifactInvalid(f"{where}.{name} 关键词数 {len(val)} 超过上限 {MAX_KEYWORDS}")
                norm: list[str] = []
                for x in val:
                    if len(x) > MAX_KEYWORD:
                        raise ArtifactInvalid(f"{where}.{name} 关键词过长（>{MAX_KEYWORD}）")
                    nx = normalize(x)
                    if not nx:
                        # 空串 `in` 任何文本都为真 —— 静默地雷，绝不接受
                        raise ArtifactInvalid(f"{where}.{name} 含空/纯空白关键词 {x!r}")
                    norm.append(nx)
                kw_lists[name] = norm

            # 多个正则
            raw_rx = r.get("regex_any")
            if raw_rx is None:
                raw_rx = []
            if not isinstance(raw_rx, list) or not all(isinstance(x, str) for x in raw_rx):
                raise ArtifactInvalid(f"{where}.regex_any 必须是字符串数组")
            if len(raw_rx) > MAX_REGEX_PER_RULE:
                raise ArtifactInvalid(f"{where}.regex_any 条数 {len(raw_rx)} 超过上限 {MAX_REGEX_PER_RULE}")
            compiled: list[re.Pattern[str]] = []
            for j, pat in enumerate(raw_rx):
                if not pat:
                    raise ArtifactInvalid(f"{where}.regex_any[{j}] 为空正则")
                if len(pat) > MAX_PATTERN:
                    raise ArtifactInvalid(f"{where}.regex_any[{j}] 过长（>{MAX_PATTERN}）")
                if _NESTED_QUANT.search(pat):
                    raise ArtifactInvalid(
                        f"{where}.regex_any[{j}] 疑似嵌套量词（灾难性回溯风险）：{pat!r}")
                try:
                    compiled.append(re.compile(pat))
                except re.error as e:
                    raise ArtifactInvalid(f"{where}.regex_any[{j}] 正则编译失败：{e}") from e

            # 加权词表
            raw_w = r.get("weighted")
            weights: list[tuple[str, float]] = []
            threshold: float | None = None
            if raw_w is not None:
                if not isinstance(raw_w, dict) or not raw_w:
                    raise ArtifactInvalid(f"{where}.weighted 必须是非空对象 {{关键词: 权重}}")
                if len(raw_w) > MAX_WEIGHTS:
                    raise ArtifactInvalid(f"{where}.weighted 词数 {len(raw_w)} 超过上限 {MAX_WEIGHTS}")
                for k, v in raw_w.items():
                    if not isinstance(k, str) or not _is_num(v):
                        raise ArtifactInvalid(f"{where}.weighted[{k!r}] 必须是「字符串: 有限数字」")
                    nk = normalize(k)
                    if not nk:
                        raise ArtifactInvalid(f"{where}.weighted 含空/纯空白关键词 {k!r}")
                    weights.append((nk, float(v)))
                th = r.get("threshold")
                if th is None:
                    raise ArtifactInvalid(f"{where} 有 weighted 但缺 threshold（否则等于无条件命中）")
                if not _is_num(th):
                    raise ArtifactInvalid(f"{where}.threshold 必须是有限数字")
                threshold = float(th)
                best = sum(w for _, w in weights if w > 0)
                if best <= 0:
                    raise ArtifactInvalid(f"{where}.weighted 没有任何正权重，阈值不可达")
                if threshold > best:
                    raise ArtifactInvalid(
                        f"{where}.threshold={threshold} 大于正权重之和 {best}，规则永不命中")
                if th is float("inf"):
                    raise ArtifactInvalid(f"{where}.threshold 不能是无穷")
            elif r.get("threshold") is not None:
                raise ArtifactInvalid(f"{where}.threshold 给了但没有 weighted（无意义）")

            # 长度闸门
            bounds: dict[str, int | None] = {"min_len": None, "max_len": None}
            for name in ("min_len", "max_len"):
                v = r.get(name)
                if v is None:
                    continue
                if not _is_int(v):
                    raise ArtifactInvalid(f"{where}.{name} 必须是整数")
                if v < 0 or v > MAX_LEN:
                    raise ArtifactInvalid(f"{where}.{name}={v} 超出 [0, {MAX_LEN}]")
                bounds[name] = v
            if (bounds["min_len"] is not None and bounds["max_len"] is not None
                    and bounds["min_len"] > bounds["max_len"]):
                raise ArtifactInvalid(
                    f"{where}.min_len={bounds['min_len']} > max_len={bounds['max_len']}，规则永不命中")

            # min_hits
            mh = r.get("min_hits", 1)
            if not _is_int(mh):
                raise ArtifactInvalid(f"{where}.min_hits 必须是整数")
            if mh < 1:
                raise ArtifactInvalid(f"{where}.min_hits={mh} 必须 ≥1")
            if kw_lists["any"] and mh > len(kw_lists["any"]):
                raise ArtifactInvalid(
                    f"{where}.min_hits={mh} 超过 any 的关键词数 {len(kw_lists['any'])}，规则永不命中")
            if not kw_lists["any"] and mh != 1:
                raise ArtifactInvalid(f"{where}.min_hits 只对 any 生效，但没给 any")

            # 正向锚点：没有它这条规则就是"无条件命中"，是工件里最危险的东西。
            # 只有 none / 只有长度闸门的规则等于「除了这几类，其它全判我」，
            # 一旦放到决策列表最前面就会吞掉全部样本 —— 必须拒绝。
            if not (kw_lists["any"] or kw_lists["all"] or compiled or weights):
                raise ArtifactInvalid(
                    f"{where} 没有正向锚点（只有 none/长度闸门的规则会近似无条件命中）")

            rid = str(r.get("id") or f"r{i}")
            if rid in seen_ids:
                raise ArtifactInvalid(f"{where}.id={rid!r} 与前面的规则重复")
            seen_ids.add(rid)
            rules.append(ExtendedRule(
                rid=rid, label=label,
                any_=kw_lists["any"], all_=kw_lists["all"], none_=kw_lists["none"],
                regex_any=compiled, weights=weights, threshold=threshold,
                min_len=bounds["min_len"], max_len=bounds["max_len"], min_hits=mh,
            ))

        on_no_match = d.get("on_no_match", "abstain")
        if on_no_match != "abstain" and on_no_match not in labels:
            raise ArtifactInvalid(f"on_no_match={on_no_match!r} 必须是 abstain 或 labels 之一")

        meta = d.get("meta") or {}
        if not isinstance(meta, dict):
            raise ArtifactInvalid("meta 必须是对象")

        return cls(skill=str(d.get("skill") or ""), labels=list(labels), rules=rules,
                   on_no_match=on_no_match, meta=dict(meta), raw=d)

    # -- 执行 ----------------------------------------------------------
    def run(self, text: str) -> tuple[str | None, str]:
        """返回 (label 或 None, 命中的规则 id / reason)。确定性，无模型。"""
        norm = normalize(text)
        n_chars = len(norm)
        t = norm[:MAX_TEXT]
        for r in self.rules:
            if r.matches(t, n_chars):
                return r.label, r.rid
        return (None if self.on_no_match == "abstain" else self.on_no_match), "on_no_match"

    def to_dict(self) -> dict[str, Any]:
        return dict(self.raw)

    def stats(self) -> dict[str, Any]:
        """工件自检摘要（规则数、锚点数、用到的扩展能力）。"""
        used = {
            "min_hits": sum(1 for r in self.rules if r.min_hits > 1),
            "weighted": sum(1 for r in self.rules if r.weights),
            "regex_any": sum(1 for r in self.rules if r.regex_any),
            "len_gate": sum(1 for r in self.rules if r.min_len is not None or r.max_len is not None),
        }
        return {
            "kind": KIND, "skill": self.skill, "labels": self.labels,
            "rules": len(self.rules),
            "anchors": sum(len(r.anchor_terms()) for r in self.rules),
            "features": used,
            "on_no_match": self.on_no_match,
        }


def load(obj: dict[str, Any]) -> ExtendedList:
    """从 dict 加载并校验（不合法直接抛 ArtifactInvalid）。"""
    return ExtendedList.from_dict(obj)
