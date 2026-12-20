"""记忆分层（MemGPT 式 L0–L3）+ 精简 RAPTOR 摘要树。

来源：dsh-ago `docs/PROTOCOL-SCP.md` §4「记忆分层」+ `MemoryOs` / `RaptorMemory`。

## 四层

| 层 | 内容 | 存放 | 谁读 | 进哪里 |
|---|---|---|---|---|
| **L0 热** | 事实表（主谓宾 + 有效期） | `shared.FactStore` | 云端每轮、本地 | **稳定前缀** |
| **L1 温** | 会话摘要 | 本模块 | 云端 | 增量包 |
| **L2 冷** | 原始对话片段 | 本模块（可持久化） | 按需检索 | 增量包 |
| **L3 归档** | 工具输出、附件等大块 | 本模块（带 key） | 按需取回 | 增量包 |

**分层的意义不是"存得多"，是"默认不注入"**：
L0 因为稳定且短，进稳定前缀（缓存友好）；L1–L3 只在检索命中时才进增量包。
这样上下文大小与对话长度**解耦**——这是 SCP 能省 87% 的根本原因。

## 检索打分（三因子，缺一不可）

    score = 0.55·相关度 + 0.25·新近度 + 0.20·重要度

* **相关度**：字符集重叠（不用嵌入——手机上一次检索不能等 100ms）
* **新近度**：`exp(-Δt / τ)`，τ 默认 2 小时
* **重要度**：写入时给的 0..1（决策/结论高，寒暄低）

## 精简 RAPTOR

真正的 RAPTOR 是递归摘要树。这里做**一层聚类摘要**：
把连续 `cluster_size` 条片段聚成一个"章节摘要"，检索时若命中多条同章节片段，
就只回该章节摘要（少 token、少噪声）。无摘要器时用**抽取式**（取前 N 条拼接），
保证零依赖可用。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

#: 检索权重（三因子）
W_RELEVANCE = 0.55
W_RECENCY = 0.25
W_IMPORTANCE = 0.20

#: 新近度衰减时间常数（秒）
RECENCY_TAU_S = 2 * 3600.0

#: **相关度门禁**。为什么要单独设门禁：三因子里的新近度项给每条新片段一个
#: 0.25 的底分，如果只用总分阈值，任何刚写入的无关内容都会命中。
#: 所以相关度是**门禁**（低于它直接不考虑），三因子是**排序**。
MIN_RELEVANCE = 0.02

#: 实字重合数下限。中文里一个"的"就能让短查询的 Jaccard 到 0.08，
#: 所以除了比例门禁，还要求**至少 2 个实字重合**，否则纯噪声也能过。
MIN_OVERLAP_CHARS = 2

#: 中文高频虚字（算相关度前剔掉）。不追求语言学完备，只求别让虚字制造假命中。
_STOP_CHARS = set("的了和是在我你他她它这那有也就都而及与或但於因为所以一个我们他们"
                  "可以需要经过通过以及这个那个什么怎么如何吗呢吧啊呀哦嗯"
                  "的是在与和了着過")

#: 单片最长字符（超出截断，避免一条记录吃掉整个上下文）
MAX_EPISODE_CHARS = 4000

#: 归档块上限
MAX_ARCHIVE_ENTRIES = 512


def _now() -> float:
    return time.time()


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _charset(text: str) -> set[str]:
    return set(_norm(text).lower())


def _meaningful(text: str) -> set[str]:
    """去掉空白、标点与中文虚字后的"实字"集合。"""
    out = set()
    for ch in _norm(text).lower():
        if ch in _STOP_CHARS:
            continue
        if ch.isspace() or not ch.isalnum():
            continue
        out.add(ch)
    return out


def relevance(query: str, text: str) -> float:
    """实字 Jaccard。虚字先剔掉，否则中文里一个"的"就能伪造相关性。"""
    a, b = _meaningful(query), _meaningful(text)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def overlap_chars(query: str, text: str) -> int:
    """实字重合个数（配合 `MIN_OVERLAP_CHARS` 当门禁用）。"""
    return len(_meaningful(query) & _meaningful(text))


@dataclass
class Episode:
    """L2 原始对话片段。"""

    id: str
    ts: float
    session: str
    role: str
    text: str
    importance: float = 0.5
    tags: list[str] = field(default_factory=list)
    cluster: int = -1          # 所属 RAPTOR 章节（-1 = 未聚类）
    archived_key: str = ""     # 若正文被移到 L3，这里存 key

    def render(self, limit: int = 240) -> str:
        body = self.text if len(self.text) <= limit else self.text[:limit] + "…"
        return f"[{self.role}] {body}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Episode":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in (d or {}).items() if k in known})


@dataclass
class Summary:
    """L1 会话摘要。"""

    id: str
    ts: float
    session: str
    text: str
    covers: int = 0            # 覆盖了多少条片段

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Cluster:
    """RAPTOR 章节（一层）。"""

    idx: int
    start_ts: float
    end_ts: float
    members: list[str] = field(default_factory=list)   # episode ids
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MemoryHit:
    kind: str            # "episode" | "summary" | "cluster"
    text: str
    score: float
    ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MemoryOS:
    """四层记忆 + 三因子检索 + 一层 RAPTOR 聚类摘要。"""

    def __init__(self, *, capacity_episodes: int = 2000,
                 recency_tau_s: float = RECENCY_TAU_S,
                 cluster_size: int = 6,
                 summarize: Callable[[str], str | None] | None = None) -> None:
        self.capacity = capacity_episodes
        self.tau_s = recency_tau_s
        self.cluster_size = max(2, cluster_size)
        self._summarize = summarize
        self.episodes: list[Episode] = []
        self.summaries: list[Summary] = []
        self.archives: dict[str, str] = {}
        self.clusters: list[Cluster] = []
        self.retrievals = 0
        self.hits = 0

    # ---------------------------------------------------------------- L2
    def add_episode(self, session: str, role: str, text: str, *,
                    importance: float = 0.5, tags: Sequence[str] = ()) -> Episode:
        t = _norm(text)
        if not t:
            raise ValueError("片段文本不能为空")
        # 超长正文挪到 L3，只留指针（L2 只放可检索的短文本）
        key = ""
        if len(t) > MAX_EPISODE_CHARS:
            key = self.archive(f"ep-{uuid.uuid4().hex[:10]}", t)
            t = t[:MAX_EPISODE_CHARS] + f"…[已归档:{key}]"
        ep = Episode(id=uuid.uuid4().hex[:12], ts=_now(), session=session or "default",
                     role=role or "user", text=t,
                     importance=max(0.0, min(1.0, float(importance))),
                     tags=list(tags or ()), archived_key=key)
        self.episodes.append(ep)
        self._trim()
        return ep

    def add_turn(self, session: str, messages: Sequence[Any], *,
                 importance: float = 0.5) -> list[Episode]:
        out = []
        for m in messages or []:
            role = str(getattr(m, "role", "") or (m.get("role") if isinstance(m, dict) else "") or "user")
            text = str(getattr(m, "content", "") or (m.get("content") if isinstance(m, dict) else "") or "")
            if role == "system" or not text.strip():
                continue
            out.append(self.add_episode(session, role, text, importance=importance))
        return out

    def _trim(self) -> None:
        if len(self.episodes) <= self.capacity:
            return
        # 先丢重要度最低、最旧的
        self.episodes.sort(key=lambda e: (e.importance, e.ts))
        drop = len(self.episodes) - self.capacity
        self.episodes = self.episodes[drop:]

    # ---------------------------------------------------------------- L1
    def add_summary(self, session: str, text: str, *, covers: int = 0) -> Summary:
        s = Summary(id=uuid.uuid4().hex[:12], ts=_now(), session=session or "default",
                    text=_norm(text)[:2000], covers=covers)
        self.summaries.append(s)
        while len(self.summaries) > 200:
            self.summaries.pop(0)
        return s

    def latest_summary(self, session: str = "") -> Summary | None:
        pool = [s for s in self.summaries if not session or s.session == session]
        return max(pool, key=lambda s: s.ts) if pool else None

    # ---------------------------------------------------------------- L3
    def archive(self, key: str, content: str) -> str:
        self.archives[key] = content
        while len(self.archives) > MAX_ARCHIVE_ENTRIES:
            oldest = next(iter(self.archives))
            self.archives.pop(oldest, None)
        return key

    def recall_archive(self, key: str) -> str | None:
        return self.archives.get(key)

    # ---------------------------------------------------------------- RAPTOR
    def build_clusters(self, *, session: str = "") -> list[Cluster]:
        """把连续 episode 聚成章节并生成摘要（一层）。"""
        eps = [e for e in self.episodes if not session or e.session == session]
        if len(eps) < self.cluster_size:
            self.clusters = []
            return []
        clusters: list[Cluster] = []
        for ci, start in enumerate(range(0, len(eps), self.cluster_size)):
            chunk = eps[start:start + self.cluster_size]
            if len(chunk) < 2:
                continue
            body = "\n".join(e.render(150) for e in chunk)
            summary = ""
            if self._summarize is not None:
                try:
                    summary = (self._summarize(body) or "").strip()
                except Exception:  # noqa: BLE001 - 摘要器失败退化为抽取式
                    summary = ""
            if not summary:
                # 抽取式兜底：取每条的首句
                firsts = []
                for e in chunk:
                    first = re.split(r"[。！？\n]", e.text, 1)[0][:60]
                    if first:
                        firsts.append(first)
                summary = "；".join(firsts[:6])
            c = Cluster(idx=ci, start_ts=chunk[0].ts, end_ts=chunk[-1].ts,
                        members=[e.id for e in chunk], summary=summary[:600])
            for e in chunk:
                e.cluster = ci
            clusters.append(c)
        self.clusters = clusters
        return clusters

    # ---------------------------------------------------------------- 检索
    def scores(self, query: str, *, session: str = "",
               now: float | None = None) -> list[tuple[float, Episode]]:
        now = now if now is not None else _now()
        out = []
        for e in self.episodes:
            if session and e.session != session:
                continue
            rel = relevance(query, e.text)
            rec = math.exp(-max(0.0, now - e.ts) / self.tau_s)
            sc = W_RELEVANCE * rel + W_RECENCY * rec + W_IMPORTANCE * e.importance
            out.append((sc, e))
        out.sort(key=lambda x: x[0], reverse=True)
        return out

    def page_in(self, query: str, *, k: int = 6, session: str = "",
                min_score: float = 0.05,
                min_relevance: float = MIN_RELEVANCE) -> list[Episode]:
        """按需取回片段（L2 检索）。

        两道过滤：**相关度门禁**（`min_relevance`）+ 总分阈值（`min_score`）。
        只用总分会被新近度底分骗过——刚写入的无关内容也能拿 0.25 分。
        """
        self.retrievals += 1
        hits = [e for sc, e in self.scores(query, session=session)
                if sc >= min_score
                and relevance(query, e.text) >= min_relevance
                and overlap_chars(query, e.text) >= MIN_OVERLAP_CHARS]
        picks = hits[:k]
        if picks:
            self.hits += len(picks)
        return picks

    def retrieve(self, query: str, *, k: int = 6, session: str = "",
                 min_score: float = 0.05,
                 min_relevance: float = MIN_RELEVANCE,
                 use_clusters: bool = True) -> list[MemoryHit]:
        """分层检索：L2 片段 → 若同章节命中过多则折叠成 L1/章节摘要。

        折叠的意义：命中 5 条同章节片段时，回 1 条章节摘要比回 5 条原文
        更省 token、噪声更小——这正是 RAPTOR 的原始动机。
        """
        eps = self.page_in(query, k=k, session=session, min_score=min_score,
                           min_relevance=min_relevance)
        if not eps:
            s = self.latest_summary(session)
            return [MemoryHit("summary", s.text, 0.0, s.id)] if s else []

        sc_map = {e.id: sc for sc, e in self.scores(query, session=session)}
        if use_clusters and self.clusters:
            by_cluster: dict[int, list[Episode]] = {}
            for e in eps:
                if e.cluster >= 0:
                    by_cluster.setdefault(e.cluster, []).append(e)
            for ci, members in by_cluster.items():
                if len(members) >= 3:      # 同章节 ≥3 条 → 折叠成章节摘要
                    cl = next((c for c in self.clusters if c.idx == ci), None)
                    if cl and cl.summary:
                        best = max(sc_map.get(e.id, 0.0) for e in members)
                        return [MemoryHit("cluster", cl.summary, best, f"cluster:{ci}")]

        return [MemoryHit("episode", e.render(240), sc_map.get(e.id, 0.0), e.id)
                for e in eps]

    def retrieve_text(self, query: str, *, k: int = 6, session: str = "",
                      header: str = "## 相关记忆",
                      min_score: float | None = None,
                      min_relevance: float | None = None) -> str:
        """给增量包用的紧凑文本。无命中返回空串（调用方据此跳过注入）。

        `min_score` / `min_relevance` 用于**补救**：检索一个都没命中时，
        除了加大 `k`，还可以放宽阈值再看一眼——真正相关的记忆常常栽在
        阈值上，而不是量不够。None = 用 `retrieve` 的默认值。
        """
        kwargs: dict[str, float] = {}
        if min_score is not None:
            kwargs["min_score"] = float(min_score)
        if min_relevance is not None:
            kwargs["min_relevance"] = float(min_relevance)
        hits = self.retrieve(query, k=k, session=session, **kwargs)
        if not hits:
            return ""
        lines = [h.text for h in hits]
        return header + "\n" + "\n".join(f"- {x}" for x in lines)

    # ---------------------------------------------------------------- 持久化
    def save(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "episodes": [e.to_dict() for e in self.episodes],
            "summaries": [s.to_dict() for s in self.summaries],
            "clusters": [c.to_dict() for c in self.clusters],
            "archives": self.archives,
            "saved_at": _now(),
        }
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
        return p

    @classmethod
    def load(cls, path: str | Path, **kw: Any) -> "MemoryOS":
        st = cls(**kw)
        p = Path(path)
        if not p.exists():
            return st
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return st
        st.episodes = [Episode.from_dict(x) for x in d.get("episodes") or []]
        st.summaries = [Summary(**x) for x in d.get("summaries") or []]
        st.clusters = [Cluster(**x) for x in d.get("clusters") or []]
        st.archives = dict(d.get("archives") or {})
        return st

    def stats(self) -> dict[str, Any]:
        return {"episodes": len(self.episodes), "summaries": len(self.summaries),
                "clusters": len(self.clusters), "archives": len(self.archives),
                "retrievals": self.retrievals, "hits": self.hits,
                "hit_rate": round(self.hits / (self.retrievals * 6), 3) if self.retrievals else 0.0}

    def clear(self) -> None:
        self.episodes.clear()
        self.summaries.clear()
        self.clusters.clear()
        self.archives.clear()
        self.retrievals = self.hits = 0
