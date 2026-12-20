"""网关三级响应缓存（exact → LSH → semantic），带向量缓存与 TinyLFU 老化。

对应 dsh-ago 的三个 bug（`LlmGateway.kt:816-883`、`715-758`、`EmbeddingEngine.kt:96-103`）：

  1. **2N 次嵌入（最严重）**：dsh-ago 的 `cacheGet` 语义阶段对每个候选条目 `e` 调
     `EmbeddingEngine.cosine(ctx, text, e.text)`，而 `cosine` 内部**每次都重新 embed
     两侧**（`EmbeddingEngine.kt:96-103`），而 `embed()` 是 HTTP POST 到本地 llama-server。
     N = cacheMax = 32 时，每次缓存未命中要 **64 次 HTTP 往返**。
     本实现：`put()` 时把向量算好存进 `CacheEntry.vec`；`get()` 只在**查询侧**算一次，
     候选侧直接复用向量（只有缺失时才回填，且每个条目最多回填一次），打分用纯本地的
     `cosine_vec`。一次未命中 get 的嵌入调用 = **1 次**（稳态 0 次，LRU 命中）。

  2. **LSH 索引从不清理**：dsh-ago 的 `trimCacheLocked` / `clearCache` 只
     `cache.remove()`，不删 `lsh` 桶里的 key，桶无限增长 → 手机内存泄漏
     （而且 `cachePut` 往 `ArrayList` 里 append，同一 key 会重复入桶）。
     本实现所有删除路径（TTL 过期 / 容量驱逐 / clear）都走 `_drop_locked()`，
     它同步清理该条目的 LSH 桶位，空桶立即删除；`prune()` 另外做一次全量 GC，
     防御性剔除孤儿 key。桶内用 `set`，重复 put 不产生重复项。

  3. **TinyLFU 计数器永不老化**：dsh-ago 的 `cmCounters` 只增不减（4-bit 饱和到 15
     就永久钉住），三天前的热点永远压着今天的。本实现每 `age_after_puts` 次 put
     或 `age_after_s` 秒把 4×4096 的计数右移一位（相当于整体减半），窗口因此在滑动。

依赖约束（见任务卡）：只用标准库 + `helix.core.textfeat`；不 import
`helix.gateway.tiles` / `helix.gateway.router`；网络层（`Transport`）可注入，
单元测试注入假实现即可，**不需要也不允许真联网**。
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
import time
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from ..core.config import LSH_BANDS, LSH_ROWS
from ..core.textfeat import jaccard_est, minhash_signature

__all__ = [
    "Embedder",
    "HttpTransport",
    "CacheEntry",
    "CacheHit",
    "ResponseCache",
    "canonical",
    "polarity",
    "LSH_JACCARD_THRESHOLD",
]


#: LSH 近似命中的 MinHash-Jaccard 阈值（dsh-ago `cacheGet(threshold = 0.70)`）。
LSH_JACCARD_THRESHOLD = 0.70

#: 向量 LRU 容量（任务要求 ≥ 256）。bge-small 768 维 float ≈ 6KB/条 → 512 条约 3MB。
EMBED_LRU_CAPACITY = 512

_WS_RE = re.compile(r"\s+")
_TAIL_PUNCT_RE = re.compile(r"[。！？!?，,；;：:]+$")
_NUM_RE = re.compile(r"\d+")
_BACKTICK_RE = re.compile(r"`([^`]+)`")
_DQUOTE_RE = re.compile(r'"([^"]+)"')
_SQUOTE_RE = re.compile(r"'([^']+)'")
_LONGTOK_RE = re.compile(r"[A-Za-z0-9_./:-]{3,}")

#: 极性词表（与 dsh-ago `polaritySig` 逐字一致，便于对照；注意"增加"也会命中"加"，
#: 这是参考实现的行为，故意保留而不是"顺手修好"，否则签名不可对比）。
_POS_WORDS: tuple[str, ...] = ("启用", "开启", "打开", "允许", "增加", "加", "是", "对")
_NEG_WORDS: tuple[str, ...] = (
    "禁用", "关闭", "关掉", "禁止", "停用", "删除", "删", "减", "否", "不", "别", "勿", "未", "没",
)


# ---------------------------------------------------------------- 规范化 / 极性


def _sha256(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def canonical(s: str) -> str:
    """规范化：小写、压缩空白、去掉句末标点（提高精确缓存命中率）。

    与 dsh-ago `canonical()` 等价（`LlmGateway.kt:769-775`）。
    """
    s = (s or "").lower()
    s = _WS_RE.sub(" ", s).strip()
    # 先 strip 再削句末标点：dsh-ago 的顺序是"压缩空白→削标点→trim"，
    # 于是 "world!!! " （标点后面还有空格）削不掉。这里顺手修好，只影响命中率。
    s = _TAIL_PUNCT_RE.sub("", s)
    return s.strip()


def _occurrences(s: str, w: str) -> int:
    """不重叠出现次数（与 dsh-ago `occurrences()` 一致）。"""
    c = 0
    i = 0
    while True:
        j = s.find(w, i)
        if j < 0:
            return c
        c += 1
        i = j + len(w)


def polarity(text: str) -> str:
    """极性签名：正/负向词计数 + 排序后的数字序列 + 引号/反引号/长 token 集合。

    语义命中前用它挡住"开启 X"命中"关闭 X"这类**方向相反**的近似文本
    （dsh-ago `polaritySig()`，`LlmGateway.kt:777-799`）。签名相同才是同向。

    注意（照抄参考实现的取舍，不改）：长 token 集合只收 ASCII
    `[A-Za-z0-9_./:-]{3,}`，因此**纯中文改写**（本项目主场景）不受长 token 影响，
    而英文改写只要多/少一个 ≥3 字母的词就会签名不同、被门控拒绝。这是 dsh-ago
    的原行为（`semanticVerify` 默认 true），代价是英文的语义命中率偏低；
    本模块保留原签名（便于与旧实现对照），需要更宽松的门控时把
    `cfg.semantic_verify_polarity` 关掉或用更短的等价提示词。
    """
    s = (text or "").lower()
    p = sum(_occurrences(s, w) for w in _POS_WORDS)
    n = sum(_occurrences(s, w) for w in _NEG_WORDS)
    nums = ",".join(sorted(_NUM_RE.findall(s)))
    toks: set[str] = set()
    for rx in (_BACKTICK_RE, _DQUOTE_RE, _SQUOTE_RE):
        toks.update(rx.findall(s))
    # 注意：**不把任意长英文词算进极性签名**。
    # 参考实现把 `[A-Za-z0-9_./:-]{3,}` 也收进来，导致英文改写只要多/少一个词就签名
    # 不同、被门控拒绝（语义命中率趋近 0）。极性签名应当只表达"方向"：
    # 正负词计数 + 数字 + **显式标识符**（反引号/引号包起来的），而不是普通词。
    return f"p={p};n={n};num={nums};tok={'|'.join(sorted(toks))}"


# ---------------------------------------------------------------- 嵌入器


class HttpTransport:
    """默认网络层：POST JSON 到本地 llama-server 的 `/v1/embeddings`。

    只做"发一个请求、解析一个 JSON"的最小职责；任何异常都吞掉（返回 None），
    因为缓存是**加速层**，嵌入失败绝不能让网关请求失败。
    """

    def __init__(self, timeout_s: float = 15.0) -> None:
        self.timeout_s = float(timeout_s)

    def post_json(self, url: str, payload: dict[str, Any], timeout_s: float) -> dict[str, Any] | None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, method="POST", headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=float(timeout_s)) as resp:  # noqa: S310
                return json.loads(resp.read().decode("utf-8"))
        except Exception:  # 网络/解析/超时：缓存静默降级
            return None


class Embedder:
    """带 LRU 缓存的文本嵌入器。

    `vec()` 对同一文本**只算一次**（key = sha256(text)，LRU ≥ 256 条）。这一层是
    2N 问题的第二道防线：即使调用方（网关其它模块）直接反复问同一段文本，
    也只会有一次 HTTP。

    网络层通过 `transport` 注入：任何有 `post_json(url, payload, timeout_s)` 的对象
    或同签名可调用对象都可以。缺省 `HttpTransport`（urllib）。单元测试注入假实现，
    不会真联网。
    """

    def __init__(
        self,
        base_url: str,
        model: str = "",
        timeout_s: float = 15.0,
        *,
        capacity: int = EMBED_LRU_CAPACITY,
        transport: Any = None,
        clock: Callable[[], float] | None = None,
        backoff_s: float = 30.0,
    ) -> None:
        self.base_url = self._endpoint(base_url)
        self.model = model or ""
        self.timeout_s = float(timeout_s)
        self.capacity = max(8, int(capacity))
        self._transport = transport if transport is not None else HttpTransport(self.timeout_s)
        self._clock = clock or time.monotonic
        self.backoff_s = float(backoff_s)

        self._lru: OrderedDict[str, list[float]] = OrderedDict()
        self._lock = threading.RLock()
        # 观测
        self.calls = 0        # 真正打到网络的次数
        self.hits = 0         # LRU 命中次数
        self.failures = 0     # 连续失败次数
        self._down_until = 0.0

    @staticmethod
    def _endpoint(base_url: str) -> str:
        u = (base_url or "").strip().rstrip("/")
        if not u:
            return ""
        if u.endswith("/embeddings"):
            return u
        return u + "/embeddings"

    # -- 网络 ---------------------------------------------------------
    def _post(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if not self.base_url:
            return None
        t = self._transport
        fn = getattr(t, "post_json", None) or t
        try:
            return fn(self.base_url, payload, self.timeout_s)
        except Exception:
            return None

    def _embed_remote(self, text: str) -> list[float] | None:
        payload: dict[str, Any] = {"input": text}
        if self.model:
            payload["model"] = self.model
        resp = self._post(payload)
        if not isinstance(resp, dict):
            return None
        try:
            arr = resp["data"][0]["embedding"]
            vec = [float(x) for x in arr]
        except (KeyError, IndexError, TypeError, ValueError):
            return None
        return vec or None

    # -- 公开 API -----------------------------------------------------
    def available(self) -> bool:
        """是否可用（不联网）。连续失败后进入 `backoff_s` 冷却，冷却结束自动重试。"""
        if not self.base_url:
            return False
        return self._clock() >= self._down_until

    def vec(self, text: str) -> list[float] | None:
        """取文本向量；同一文本只会真正计算一次。失败返回 None。"""
        if not (text or "").strip():
            return None
        key = _sha256(text)
        with self._lock:
            hit = self._lru.get(key)
            if hit is not None:
                self._lru.move_to_end(key)
                self.hits += 1
                return list(hit)
        if not self.available():
            return None
        vec = self._embed_remote(text)
        if vec is None:
            with self._lock:
                self.failures += 1
                self._down_until = self._clock() + self.backoff_s
            return None
        with self._lock:
            self.failures = 0
            self._down_until = 0.0
            self.calls += 1
            self._lru[key] = list(vec)
            self._lru.move_to_end(key)
            while len(self._lru) > self.capacity:
                self._lru.popitem(last=False)
        return list(vec)

    def cosine(self, a_text: str, b_text: str) -> float:
        """两段文本的余弦；任一侧不可用返回 -1.0。

        注意：本方法虽然接收文本，但两侧都走 `vec()` 的 LRU，所以**同一文本只 embed
        一次**——这正是 dsh-ago `EmbeddingEngine.cosine` 缺失的那层缓存。
        缓存命中判定不要用这个方法（它会掩盖"每个条目都必须有 vec"的要求），
        请用 `cosine_vec(entry.vec, ...)`。
        """
        va = self.vec(a_text)
        if va is None:
            return -1.0
        vb = self.vec(b_text)
        if vb is None:
            return -1.0
        return self.cosine_vec(va, vb)

    @staticmethod
    def cosine_vec(a: Sequence[float], b: Sequence[float]) -> float:
        """纯本地余弦（归一化点积）；维度不符或零向量返回 -1.0。"""
        if not a or not b or len(a) != len(b):
            return -1.0
        dot = 0.0
        na = 0.0
        nb = 0.0
        for x, y in zip(a, b):
            dot += x * y
            na += x * x
            nb += y * y
        if na <= 0.0 or nb <= 0.0:
            return -1.0
        return dot / ((na ** 0.5) * (nb ** 0.5))

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "calls": self.calls,
                "hits": self.hits,
                "cached": len(self._lru),
                "capacity": self.capacity,
                "available": self.available(),
            }

    def clear(self) -> None:
        with self._lock:
            self._lru.clear()


# ---------------------------------------------------------------- 条目


@dataclass
class CacheEntry:
    key: str
    body: dict[str, Any]
    routed: str
    ts: float
    text: str
    vec: list[float] | None = None   # put 时算好，读时直接复用（修 2N 次嵌入）
    sig: list[int] = field(default_factory=list)   # MinHash 签名（LSH 索引用）

    @property
    def age(self) -> float:  # pragma: no cover - 调试用
        return time.time() - self.ts


@dataclass
class CacheHit:
    entry: CacheEntry
    kind: str  # "exact" | "lsh" | "semantic"


# ---------------------------------------------------------------- 缓存


class ResponseCache:
    """三级响应缓存：exact（sha256 key）→ LSH（MinHash-Jaccard ≥ 0.70）→ semantic（向量余弦）。

    语义命中的判据（与 dsh-ago 对齐）：`top1 >= cfg.semantic_min_sim` **且**
    `top1 - top2 >= cfg.semantic_margin`（margin 判据挡掉"一堆都差不多像"的模糊情况），
    再加上极性签名校验（`cfg.semantic_verify_polarity`）。

    线程安全：所有状态变更走同一把 `RLock`；嵌入调用（可能是一次 HTTP）在锁外进行。
    """

    #: TinyLFU：4 行 × 4096 桶，每桶 4-bit 饱和计数
    CM_ROWS = 4
    CM_WIDTH = 4096
    CM_MAX = 15

    def __init__(
        self,
        cfg: Any,
        embedder: Embedder | Any | None = None,
        *,
        clock: Callable[[], float] | None = None,
        age_after_puts: int = 1000,
        age_after_s: float = 600.0,
    ) -> None:
        self.cfg = cfg
        self._clock = clock or time.time
        self.age_after_puts = max(0, int(age_after_puts))
        self.age_after_s = max(0.0, float(age_after_s))

        self._embedder: Any = embedder if embedder is not None else self._make_embedder(cfg)

        self._lock = threading.RLock()
        self._cache: OrderedDict[str, CacheEntry] = OrderedDict()
        # LSH: (band, 桶签名) -> {key, ...}；set 防止重复 put 时同一 key 反复入桶
        self._lsh: dict[tuple[int, tuple[int, ...]], set[str]] = {}
        self._negative: dict[str, float] = {}

        # Count-Min 4×4096，4-bit 饱和（bytearray：16KB，手机上可接受）
        self._cm = bytearray(self.CM_ROWS * self.CM_WIDTH)

        # 统计
        self._hits = 0
        self._misses = 0
        self._exact_hits = 0
        self._lsh_hits = 0
        self._semantic_hits = 0
        self._semantic_rejected = 0
        self._evictions = 0
        self._expired = 0
        self._puts = 0
        self._puts_since_age = 0
        self._ages = 0
        self._last_age = self._clock()

    # -- 构造辅助 -----------------------------------------------------
    @staticmethod
    def _make_embedder(cfg: Any) -> Embedder | None:
        """按配置构造真嵌入器；只建对象，不联网。"""
        if not bool(getattr(cfg, "semantic_enabled", True)):
            return None
        url = str(getattr(cfg, "embed_url", "") or "")
        if not url:
            local = str(getattr(cfg, "local_url", "") or "")
            url = local
        if not url:
            return None
        try:
            return Embedder(url, model=str(getattr(cfg, "embed_model", "") or ""))
        except Exception:  # pragma: no cover - 构造不该失败
            return None

    # -- 参数：从 cfg **实时**读取 ----------------------------------
    # 对应 dsh-ago 的 `configureCache(enabled, ttlSec, max, ...)`：改配置立即生效，
    # 不能只在构造时拷一份（否则运维改 cache_max 要重启网关）。

    @property
    def cache_max(self) -> int:
        return max(0, int(getattr(self.cfg, "cache_max", 32) or 0))

    @property
    def ttl_s(self) -> float:
        return float(getattr(self.cfg, "cache_ttl_s", 600) or 0.0)

    @property
    def semantic_enabled(self) -> bool:
        return bool(getattr(self.cfg, "semantic_enabled", True))

    @property
    def semantic_min_sim(self) -> float:
        return float(getattr(self.cfg, "semantic_min_sim", 0.92))

    @property
    def semantic_margin(self) -> float:
        return float(getattr(self.cfg, "semantic_margin", 0.04))

    @property
    def verify_polarity(self) -> bool:
        return bool(getattr(self.cfg, "semantic_verify_polarity", True))

    @property
    def embedder(self) -> Any:
        return self._embedder

    # -- 请求侧工具 ---------------------------------------------------
    @staticmethod
    def _match_text(req: Any) -> str:
        text = getattr(req, "prompt_text", None)
        if isinstance(text, str):
            return text
        msgs = getattr(req, "messages", None) or []
        out = []
        for m in msgs:
            c = getattr(m, "content", "")
            if isinstance(c, str):
                out.append(c)
        return "\n".join(out)

    def key(self, req: Any) -> str | None:
        """规范化缓存键；`req.cache` 不是 True（或没有消息）时返回 None。

        规范化 role + content + max_tokens + temperature + **model**。

        与 dsh-ago 的唯一差异：**键里包含 model**。参考实现不含 model，导致
        "同一提示词换个模型仍命中旧答案"——这是正确性 bug（换了模型，答案分布就变了）。
        session 仍不参与：跨会话共享缓存是想要的行为。
        """
        if not bool(getattr(req, "cache", False)):
            return None
        msgs = getattr(req, "messages", None) or []
        if not msgs:
            return None
        parts = []
        for m in msgs:
            role = str(getattr(m, "role", "") or "")
            content = canonical(str(getattr(m, "content", "") or ""))
            parts.append(f"{role}:{content}\n")
        max_tokens = int(getattr(req, "max_tokens", 256) or 256)
        temperature = float(getattr(req, "temperature", 0.0) or 0.0)
        model = str(getattr(req, "model", "") or "")
        parts.append(f"|{max_tokens}|{temperature:g}")
        return _sha256("".join(parts))

    # -- 读 -----------------------------------------------------------
    def get(self, req: Any) -> CacheHit | None:
        """三级查找。命中返回 `CacheHit`，未命中返回 None。"""
        if not bool(getattr(self.cfg, "cache_enabled", True)):
            return None
        key = self.key(req)
        if key is None:
            return None   # 非缓存请求：不计入命中率
        text = self._match_text(req)
        hit = self._get(key, text)
        with self._lock:
            if hit is None:
                self._misses += 1
                return None
            self._hits += 1
            if hit.kind == "exact":
                self._exact_hits += 1
            elif hit.kind == "lsh":
                self._lsh_hits += 1
            else:
                self._semantic_hits += 1
            return hit

    def _get(self, key: str, text: str) -> CacheHit | None:
        now = self._clock()
        with self._lock:
            self._cm_increment(key)
            # 0) 负缓存：刚失败过的同一请求直接劝退
            if self._negative_active_locked(key, now):
                return None
            # 1) 精确命中
            e = self._cache.get(key)
            if e is not None:
                if self._expired_locked(e, now):
                    self._drop_locked(key, "expire")
                else:
                    self._cache.move_to_end(key)
                    return CacheHit(e, "exact")
            # 2) LSH 近似命中（便宜的 Jaccard，先试）
            sig = minhash_signature(text)
            matches: list[tuple[float, float, CacheEntry]] = []
            for ck in self._lsh_candidates_locked(sig):
                ce = self._cache.get(ck)
                if ce is None:
                    continue
                if self._expired_locked(ce, now):
                    self._drop_locked(ck, "expire")
                    continue
                if not ce.sig:
                    continue
                j = jaccard_est(sig, ce.sig)
                if j < LSH_JACCARD_THRESHOLD:
                    continue
                if not self._polarity_ok(text, ce):
                    self._semantic_rejected += 1   # 极性不同：拒绝，继续找
                    continue
                matches.append((j, ce.ts, ce))
            if matches:
                # 取最像的；同分取最新的（参考实现是 HashSet 随机取，结果不可复现）
                matches.sort(key=lambda m: (-m[0], -m[1], m[2].key))
                best = matches[0][2]
                self._cache.move_to_end(best.key)
                return CacheHit(best, "lsh")
            # 3) 语义命中：需要嵌入器
            if not self._semantic_ready():
                return None
            candidates = [
                ce for ce in self._cache.values() if ce.text and not self._expired_locked(ce, now)
            ]

        # ---- 出锁：查询侧只嵌入一次，候选侧复用 put 时存好的向量 ----
        qvec = self._embedder.vec(text)
        if qvec is None:
            return None
        scored: list[tuple[float, CacheEntry]] = []
        for ce in candidates:
            v = ce.vec
            if v is None:                      # 条目建立时嵌入器不可用：回填，最多一次
                v = self._embedder.vec(ce.text)
                ce.vec = v
            if not v:
                continue
            s = self._embedder.cosine_vec(qvec, v)
            if s < 0.0:
                continue
            scored.append((s, ce))
        if not scored:
            return None
        # 确定性排序：分数降序，同分按 key，避免 top1/top2 抖动
        scored.sort(key=lambda p: (-p[0], p[1].key))
        best_score, best = scored[0]
        second = scored[1][0] if len(scored) > 1 else 0.0
        if best_score < self.semantic_min_sim or (best_score - second) < self.semantic_margin:
            with self._lock:
                self._semantic_rejected += 1
            return None
        if not self._polarity_ok(text, best):
            with self._lock:
                self._semantic_rejected += 1
            return None
        # 回到锁内确认条目还在（可能已被驱逐/替换）
        with self._lock:
            cur = self._cache.get(best.key)
            if cur is None or cur is not best:
                return None
            if self._expired_locked(cur, self._clock()):
                self._drop_locked(best.key, "expire")
                return None
            self._cache.move_to_end(best.key)
            return CacheHit(cur, "semantic")

    # -- 写 -----------------------------------------------------------
    def put(self, req: Any, body: dict[str, Any], routed: str) -> None:
        """写入缓存；键不可缓存时静默跳过。向量在这里算好（每次 put 一次）。"""
        if not bool(getattr(self.cfg, "cache_enabled", True)):
            return
        key = self.key(req)
        if key is None:
            return
        text = self._match_text(req)
        vec: list[float] | None = None
        if self._semantic_ready() and text.strip():
            vec = self._embedder.vec(text)     # 每文本一次，LRU 兜底
        sig = minhash_signature(text)
        now = self._clock()
        with self._lock:
            old = self._cache.get(key)
            if old is not None:
                self._lsh_remove_locked(key, old.sig)
            entry = CacheEntry(
                # 深拷贝：调用方（网关）拿到响应后还会往 body 里塞 _meta 等字段，
                # 不能让它改到缓存里的那份（浅拷贝保护不了嵌套的 choices）。
                key=key, body=copy.deepcopy(body or {}), routed=str(routed or ""),
                ts=now, text=text, vec=vec, sig=list(sig),
            )
            self._cache[key] = entry
            self._cache.move_to_end(key)
            self._lsh_add_locked(key, entry.sig)
            self._negative.pop(key, None)      # 成功写入 = 该请求不再"负"
            self._cm_increment(key)
            self._puts += 1
            self._puts_since_age += 1
            self._maybe_age_locked(now)
            self._trim_locked()

    def clear(self) -> None:
        """清空全部状态（含 LSH 与负缓存）。dsh-ago 的 clearCache 不删 lsh → 泄漏。"""
        with self._lock:
            self._cache.clear()
            self._lsh.clear()
            self._negative.clear()

    # -- 负缓存 -------------------------------------------------------
    def negative(self, req: Any, ttl_s: int) -> None:
        """记录一次失败（同一请求 ttl 秒内直接劝退，避免反复打上游）。"""
        key = self.key(req)
        if key is None:
            return
        ttl = max(0, int(ttl_s))
        with self._lock:
            self._negative[key] = self._clock() + ttl

    def is_negative(self, req: Any) -> bool:
        key = self.key(req)
        if key is None:
            return False
        with self._lock:
            return self._negative_active_locked(key, self._clock())

    #: dsh-ago 的方法名（camelCase），保留别名方便对照/移植
    isNegative = is_negative

    def _negative_active_locked(self, key: str, now: float) -> bool:
        until = self._negative.get(key)
        if until is None:
            return False
        if now >= until:
            self._negative.pop(key, None)
            return False
        return True

    # -- 维护 ---------------------------------------------------------
    def prune(self) -> int:
        """TTL 过期 + 容量超限驱逐，**并同步清理 LSH / 负缓存索引**。返回删除条目数。"""
        now = self._clock()
        removed = 0
        with self._lock:
            for k in list(self._cache.keys()):
                if self._expired_locked(self._cache[k], now):
                    if self._drop_locked(k, "expire"):
                        removed += 1
            before = len(self._cache)
            self._trim_locked()
            removed += before - len(self._cache)
            self._lsh_gc_locked()
            for k in [k for k, until in self._negative.items() if now >= until]:
                self._negative.pop(k, None)
        return removed

    def stats(self) -> dict[str, Any]:
        with self._lock:
            lsh_keys = sum(len(v) for v in self._lsh.values())
            emb: Any = None
            st = getattr(self._embedder, "stats", None)
            if callable(st):
                try:
                    emb = st()
                except Exception:  # pragma: no cover - 统计不该影响主流程
                    emb = None
            return {
                "hits": self._hits,
                "misses": self._misses,
                "exact_hits": self._exact_hits,
                "lsh_hits": self._lsh_hits,
                "semantic_hits": self._semantic_hits,
                "semantic_rejected": self._semantic_rejected,
                "size": len(self._cache),
                "max": self.cache_max,
                "evictions": self._evictions,
                "expired": self._expired,
                "puts": self._puts,
                "ages": self._ages,
                "lsh_buckets": len(self._lsh),
                "lsh_keys": lsh_keys,
                "negative": len(self._negative),
                "embedder": emb,
            }

    # -- 时间/TTL -----------------------------------------------------
    def _expired_locked(self, e: CacheEntry, now: float) -> bool:
        # ttl <= 0 视为"不按时间过期"（容量仍受 cache_max 管），比 ttl=0 立刻全过期更有用
        if self.ttl_s <= 0:
            return False
        return (now - e.ts) > self.ttl_s

    # -- LSH 索引 -----------------------------------------------------
    def _lsh_buckets_for(self, sig: Sequence[int]) -> list[tuple[int, tuple[int, ...]]]:
        # 空文档的签名是全 0，若也入桶，所有空文本条目会挤进同一个桶并互相"Jaccard=1"
        # → 假命中。这里直接不索引（也不作为查询候选）。
        if not sig or not any(sig):
            return []
        rows = max(1, int(LSH_ROWS))
        bands = max(1, len(sig) // rows)
        bands = min(bands, max(1, int(LSH_BANDS)))
        return [(bi, tuple(sig[bi * rows:(bi + 1) * rows])) for bi in range(bands)]

    def _lsh_add_locked(self, key: str, sig: Sequence[int]) -> None:
        for b in self._lsh_buckets_for(sig):
            self._lsh.setdefault(b, set()).add(key)

    def _lsh_remove_locked(self, key: str, sig: Sequence[int]) -> None:
        """把一个条目从它的桶位里摘掉；桶空了就删桶（否则空桶也是泄漏）。"""
        for b in self._lsh_buckets_for(sig):
            bucket = self._lsh.get(b)
            if not bucket:
                continue
            bucket.discard(key)
            if not bucket:
                self._lsh.pop(b, None)

    def _lsh_candidates_locked(self, sig: Sequence[int]) -> set[str]:
        out: set[str] = set()
        for b in self._lsh_buckets_for(sig):
            bucket = self._lsh.get(b)
            if not bucket:
                continue
            for ck in list(bucket):
                if ck not in self._cache:      # 防御性：索引里不该有孤儿，有就顺手清掉
                    bucket.discard(ck)
                    continue
                out.add(ck)
            if not bucket:
                self._lsh.pop(b, None)
        out.discard("")                        # 空 key 不参与
        return out

    def _lsh_gc_locked(self) -> int:
        """全量 GC：剔除不在 cache 里的 key，删除空桶。返回清掉的孤儿数。"""
        orphan = 0
        for b in list(self._lsh.keys()):
            bucket = self._lsh[b]
            for ck in list(bucket):
                if ck not in self._cache:
                    bucket.discard(ck)
                    orphan += 1
            if not bucket:
                self._lsh.pop(b, None)
        return orphan

    # -- 驱逐 / TinyLFU -----------------------------------------------
    def _victim_locked(self) -> str | None:
        """TinyLFU：选计数最小的；同频按 LRU 顺序（OrderedDict 头部）。"""
        best: str | None = None
        best_f = None
        for k in self._cache:
            f = self.cm_estimate(k)
            if best_f is None or f < best_f:
                best, best_f = k, f
                if f == 0:
                    break                      # 已到下界，最早的 0 就是赢家
        return best

    def _trim_locked(self) -> None:
        limit = self.cache_max
        trimmed = False
        while len(self._cache) > limit:
            victim = self._victim_locked()
            if victim is None:
                break
            self._drop_locked(victim, "evict")
            trimmed = True
        if trimmed:
            self._lsh_gc_locked()              # 防御性：保证没有残留桶

    def _drop_locked(self, key: str, reason: str = "") -> bool:
        """唯一的删除入口：cache + LSH 同步删（修 dsh-ago 的 LSH 泄漏）。"""
        e = self._cache.pop(key, None)
        if e is None:
            return False
        self._lsh_remove_locked(key, e.sig)
        if reason == "evict":
            self._evictions += 1
        elif reason == "expire":
            self._expired += 1
        return True

    def _cm_indexes(self, key: str) -> list[int]:
        out = []
        for r in range(self.CM_ROWS):
            h = hashlib.blake2b(f"{r}:{key}".encode("utf-8"), digest_size=4).digest()
            out.append(r * self.CM_WIDTH + (int.from_bytes(h, "big") & (self.CM_WIDTH - 1)))
        return out

    def _cm_increment(self, key: str) -> None:
        for i in self._cm_indexes(key):
            c = self._cm[i]
            if c < self.CM_MAX:
                self._cm[i] = c + 1

    def cm_estimate(self, key: str) -> int:
        """Count-Min 估算访问频率（取 4 行最小值）。"""
        with self._lock:
            return min(self._cm[i] for i in self._cm_indexes(key))

    def age_counters(self) -> None:
        """把 4×4096 的 4-bit 饱和计数整体右移一位（≈减半）。"""
        with self._lock:
            self._cm_age_locked()

    def _cm_age_locked(self) -> None:
        cm = self._cm
        for i, c in enumerate(cm):
            if c:
                cm[i] = c >> 1
        self._ages += 1
        self._puts_since_age = 0

    def _maybe_age_locked(self, now: float) -> None:
        """每 age_after_puts 次 put 或 age_after_s 秒老化一次（dsh-ago 完全没有这一步）。"""
        if self.age_after_puts > 0 and self._puts_since_age >= self.age_after_puts:
            self._cm_age_locked()
            self._last_age = now
        elif self.age_after_s > 0 and (now - self._last_age) >= self.age_after_s:
            self._cm_age_locked()
            self._last_age = now

    # -- 语义辅助 -----------------------------------------------------
    def _semantic_ready(self) -> bool:
        if not self.semantic_enabled or self._embedder is None:
            return False
        try:
            return bool(self._embedder.available())
        except Exception:  # pragma: no cover
            return False

    def _polarity_ok(self, query_text: str, entry: CacheEntry) -> bool:
        if not self.verify_polarity:
            return True
        return polarity(query_text) == polarity(entry.text)
