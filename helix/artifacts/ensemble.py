"""确定性前置层（Deterministic First）：能用规则判的，就不叫模型、不叫云端。

这是 P2 五轮实验之后唯一被数据支持的产品形态：

    两个独立工件的判定一致时，才提交；
    不一致或都弃权时，交给下层（本地模型 / 云端）。

实测（262 条未见样本，见 docs/P2_RESULT.md）：
    覆盖 38%，精确率 95.0%（点估计），零云端成本，微秒级延迟。

为什么"一致才提交"有效：两个工件的**错误不重叠**——
一个从样例归纳（懂领域惯例：退款+催=投诉），
一个凭知识授权（懂通用形态：疑问句=咨询）。
要求一致，等于要求两种独立证据同时支持，这本身就是一种证书。

**它不猜，只担保。** 剩下的 62% 弃权交给云端不是失败，是设计。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from helix.core import DATA_DIR, load_json

from . import DecisionList, load

DEFAULT_PATHS = (
    DATA_DIR / "artifacts" / "classify.json",
    DATA_DIR / "artifacts" / "classify_knowledge.json",
    DATA_DIR / "artifacts" / "classify_extended.json",
)


@dataclass
class Resolution:
    """前置层的判定结果。"""

    hit: bool
    label: str | None = None
    sources: list[str] = field(default_factory=list)
    reason: str = ""
    skill: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"hit": self.hit, "label": self.label,
                "sources": self.sources, "reason": self.reason, "skill": self.skill}


class DeterministicLayer:
    """多个工件的确定性集成：一致才提交。"""

    def __init__(self, artifacts: Iterable[DecisionList], *, skill: str = "classify",
                 names: Iterable[str] | None = None,
                 mode: str = "strict") -> None:
        """mode:
        strict  —— 所有工件都必须给出判定且一致（默认，精度优先）
        any     —— 至少一个判定，且已判定的彼此一致（其余弃权可接受，覆盖率优先）
        """
        if mode not in ("strict", "any"):
            raise ValueError(f"未知 mode: {mode!r}")
        self.mode = mode
        self.artifacts = list(artifacts)
        self.names = list(names) if names else [f"a{i}" for i in range(len(self.artifacts))]
        self.skill = skill
        if not self.artifacts:
            raise ValueError("至少需要一个工件")
        # 允许单工件：实测在分布漂移下，单工件（C 扩展）的覆盖/精度权衡
        # 优于多工件集成（见 docs/P2_ARCHITECTURE.md 的复核一节）。
        # 多工件只在"真的独立"时才有增益，而同一批数据标定出的工件并不独立。

    # -- 构造 ----------------------------------------------------------
    @classmethod
    def from_paths(cls, paths: Iterable[str | Path] | None = None,
                   *, skill: str = "classify",
                   mode: str = "strict") -> "DeterministicLayer":
        ps = [Path(p) for p in (paths or DEFAULT_PATHS)]
        arts, names = [], []
        for p in ps:
            d = load_json(p)
            if not d:
                continue
            kind = (d or {}).get("kind")
            if kind == "extended_list":
                from .extended import load as load_extended
                arts.append(load_extended(d))
            else:
                arts.append(load(d))
            names.append(p.stem)
        if not arts:
            raise FileNotFoundError(f"没有可用的工件：{[str(p) for p in ps]}")
        return cls(arts, skill=skill, names=names, mode=mode)

    # -- 判定 ----------------------------------------------------------
    def resolve(self, text: str) -> Resolution:
        """一致才提交；否则 hit=False（调用方应转发到下层）。"""
        votes = []
        for art in self.artifacts:
            label, rule = art.run(text)
            votes.append((label, rule))
        if len(self.artifacts) == 1:
            label, rule = votes[0]
            if label is None:
                return Resolution(False, None, [], "单工件弃权", self.skill)
            return Resolution(True, label, [f"{self.names[0]}:{rule}"],
                              "单工件判定（无交叉验证）", self.skill)
        labels = [v[0] for v in votes]
        nonnull = [x for x in labels if x is not None]
        if not nonnull:
            return Resolution(False, None, [], "全部工件弃权", self.skill)
        if len(set(nonnull)) > 1:
            return Resolution(False, None, [], f"工件分歧：{labels}", self.skill)
        if len(nonnull) != len(labels):
            if self.mode == "strict":
                return Resolution(False, None, [], f"部分工件无判定：{labels}", self.skill)
            # any 模式：已判定的彼此一致即可
            return Resolution(True, nonnull[0],
                              [f"{n}:{v[1]}" for n, v in zip(self.names, votes) if v[0]],
                              f"部分判定但一致（弃权 {len(labels)-len(nonnull)}）", self.skill)
        return Resolution(True, nonnull[0], [f"{n}:{v[1]}" for n, v in zip(self.names, votes)],
                          "全部工件一致", self.skill)

    # -- 自检 ----------------------------------------------------------
    def coverage_on(self, rows: list[dict]) -> dict[str, Any]:
        """在一批 {text, gold} 上算覆盖率与精确率（不含置信区间）。"""
        commit = wrong = 0
        for r in rows:
            res = self.resolve(r["text"])
            if not res.hit:
                continue
            commit += 1
            if res.label != r["gold"]:
                wrong += 1
        n = len(rows)
        return {
            "n": n, "commit": commit, "wrong": wrong,
            "coverage": commit / n if n else None,
            "precision": (commit - wrong) / commit if commit else None,
        }
