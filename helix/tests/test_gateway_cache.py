"""helix.gateway.cache 单元测试（纯标准库 unittest，**绝不真联网**）。

运行方式（两种都可以）::

    cd /root/444 && python3 -m unittest helix.tests.test_gateway_cache -v
    cd /root/444 && python3 helix/tests/test_gateway_cache.py

本文件的核心是 **`TestEmbedCallBudget`**：用计数版假 Embedder 断言
「一次 `get()` 里，查询文本只 embed 一次，每个候选条目最多 embed 一次」。
dsh-ago 的实现（`LlmGateway.kt:816-871` + `EmbeddingEngine.kt:96-103`）在
N=cacheMax=32 时，一次缓存未命中会打 **2N = 64 次** HTTP 嵌入调用；这里是 **1 次**
（稳态 0 次）。

其余覆盖：TTL 过期、容量驱逐后 LSH 索引同步清理（dsh-ago 的泄漏点）、
TinyLFU 老化（dsh-ago 的计数器永不老化）、极性拒绝、负缓存、LRU 去重、
嵌入器故障降级。
"""

from __future__ import annotations

import hashlib
import math
import sys
import unittest
from collections import Counter
from pathlib import Path

if __package__ in (None, ""):  # 支持 `python3 helix/tests/test_gateway_cache.py`
    _WORKSPACE = Path(__file__).resolve().parents[2]
    if str(_WORKSPACE) not in sys.path:
        sys.path.insert(0, str(_WORKSPACE))
else:  # pragma: no cover - 模块方式运行时路径已正确
    _WORKSPACE = Path(__file__).resolve().parents[2]

from helix.gateway.cache import (  # noqa: E402
    LSH_JACCARD_THRESHOLD,
    CacheEntry,
    CacheHit,
    Embedder,
    HttpTransport,
    ResponseCache,
    canonical,
    polarity,
)
from helix.gateway.config import GatewayConfig  # noqa: E402
from helix.gateway.contract import ChatRequest, Message  # noqa: E402


# ---------------------------------------------------------------- 测试工具


class Clock:
    """可手动推进的假时钟（TTL / 老化测试用；不 sleep）。"""

    def __init__(self, t: float = 1000.0) -> None:
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> float:
        self.t += float(dt)
        return self.t

    def set(self, t: float) -> None:
        self.t = float(t)


def pseudo_vec(text: str, dim: int = 64) -> list[float]:
    """由文本派生的确定性伪随机单位向量（模拟嵌入模型输出，无网络）。"""
    seed = int.from_bytes(hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest(), "big")
    vals = []
    mask = (1 << 64) - 1
    for _ in range(dim):
        seed = (seed * 6364136223846793005 + 1442695040888963407) & mask
        vals.append(((seed >> 33) / (1 << 31)) - 1.0)
    norm = math.sqrt(sum(x * x for x in vals)) or 1.0
    return [x / norm for x in vals]


class CountingEmbedder:
    """计数版假嵌入器：**自身没有缓存**，每次 `vec()` 都算一次真实后端调用。

    因此 `calls[text]` 就是"这段文本被真正嵌入了几次"。缓存模块若在 `get()`
    里重新嵌入候选条目，计数会立刻涨上去 —— 这正是本文件要抓的回归。
    """

    def __init__(self, table: dict[str, list[float]] | None = None, dim: int = 64,
                 up: bool = True) -> None:
        self.table = {k: list(v) for k, v in (table or {}).items()}
        self.dim = dim
        self.calls: Counter[str] = Counter()
        self.transport_calls = 0
        self._up = bool(up)

    # -- Embedder 协议 -------------------------------------------------
    def available(self) -> bool:
        return self._up

    def set_available(self, up: bool) -> None:
        self._up = bool(up)

    def vec(self, text: str) -> list[float] | None:
        if not self._up:
            return None
        if not (text or "").strip():
            return None
        self.calls[text] += 1
        self.transport_calls += 1
        v = self.table.get(text)
        return list(v) if v is not None else pseudo_vec(text, self.dim)

    def cosine_vec(self, a, b) -> float:
        return Embedder.cosine_vec(a, b)

    def cosine(self, a_text: str, b_text: str) -> float:
        va = self.vec(a_text)
        vb = self.vec(b_text)
        if va is None or vb is None:
            return -1.0
        return self.cosine_vec(va, vb)

    def stats(self) -> dict:
        return {
            "calls": self.transport_calls,
            "hits": 0,
            "cached": 0,
            "capacity": 0,
            "available": self._up,
        }


class FakeTransport:
    """`Embedder` 的网络层替身：记录每次 POST，永不真联网。"""

    def __init__(self, table: dict[str, list[float]] | None = None, dim: int = 64) -> None:
        self.posts: list[tuple[str, dict]] = []
        self.table = {k: list(v) for k, v in (table or {}).items()}
        self.dim = dim
        self.fail = False

    def post_json(self, url: str, payload: dict, timeout_s: float):
        self.posts.append((url, dict(payload)))
        if self.fail:
            raise RuntimeError("fake transport down")
        text = str(payload.get("input", ""))
        v = self.table.get(text)
        return {"data": [{"embedding": list(v) if v is not None else pseudo_vec(text, self.dim)}]}

    @property
    def calls(self) -> int:
        return len(self.posts)


def make_cfg(**kw) -> GatewayConfig:
    cfg = GatewayConfig()
    cfg.embed_url = "http://127.0.0.1:9/v1"   # 测试注入假 embedder，这个 URL 永不会被访问
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def make_req(content: str, *, cache: bool = True, role: str = "user",
             max_tokens: int = 256, temperature: float = 0.0) -> ChatRequest:
    return ChatRequest(
        messages=[Message(role=role, content=content)],
        max_tokens=max_tokens,
        temperature=temperature,
        cache=cache,
    )


def budget_snapshot(emb: CountingEmbedder) -> dict[str, int]:
    return dict(emb.calls)


def budget_delta(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    keys = set(before) | set(after)
    return {k: after.get(k, 0) - before.get(k, 0) for k in keys}


TARGET_VEC = [1.0] + [0.0] * 63     # 与查询同向
OTHER_VEC = [0.0, 1.0] + [0.0] * 62  # 与查询正交


# ---------------------------------------------------------------- 嵌入器（LRU）


class TestEmbedder(unittest.TestCase):
    """嵌入器自身：LRU 去重、端点构造、失败降级、容量上限。"""

    def setUp(self) -> None:
        self.clk = Clock()
        self.ft = FakeTransport(dim=8)
        self.emb = Embedder("http://127.0.0.1:9/v1", "bge-small-zh-q8.gguf",
                            transport=self.ft, clock=self.clk, backoff_s=30.0)

    def test_endpoint_and_payload(self) -> None:
        self.assertEqual(self.emb.base_url, "http://127.0.0.1:9/v1/embeddings")
        self.assertEqual(Embedder("http://127.0.0.1:9/embeddings").base_url,
                         "http://127.0.0.1:9/embeddings")
        self.assertIsNone(self.emb.vec("   "))       # 空文本不打网络
        self.assertEqual(self.ft.calls, 0)
        self.assertIsNotNone(self.emb.vec("hello"))
        url, payload = self.ft.posts[-1]
        self.assertEqual(url, "http://127.0.0.1:9/v1/embeddings")
        self.assertEqual(payload["input"], "hello")
        self.assertEqual(payload["model"], "bge-small-zh-q8.gguf")

    def test_vec_is_embedded_once_per_text(self) -> None:
        v1 = self.emb.vec("same text")
        v2 = self.emb.vec("same text")
        v3 = self.emb.vec("same text")
        self.assertEqual(self.ft.calls, 1, "同一文本只应 embed 一次（LRU）")
        self.assertEqual(v1, v2)
        self.assertEqual(v2, v3)
        self.assertEqual(self.emb.hits, 2)
        self.assertEqual(self.emb.stats()["calls"], 1)

    def test_cosine_reuses_cached_vectors(self) -> None:
        s = self.emb.cosine("a", "b")
        self.assertAlmostEqual(s, Embedder.cosine_vec(self.emb.vec("a"), self.emb.vec("b")), 9)
        self.assertEqual(self.ft.calls, 2, "两侧各 embed 一次")
        s2 = self.emb.cosine("a", "b")
        self.assertAlmostEqual(s, s2, 12)
        self.assertEqual(self.ft.calls, 2, "第二次 cosine 应全部命中 LRU（dsh-ago 这里又 embed 2 次）")

    def test_cosine_vec_never_touches_network(self) -> None:
        va = self.emb.vec("x")
        vb = self.emb.vec("y")
        before = self.ft.calls
        for _ in range(10):
            self.emb.cosine_vec(va, vb)
        self.assertEqual(self.ft.calls, before)

    def test_cosine_vec_edges(self) -> None:
        self.assertEqual(Embedder.cosine_vec([], [1.0]), -1.0)
        self.assertEqual(Embedder.cosine_vec([1.0, 0.0], [1.0]), -1.0)
        self.assertEqual(Embedder.cosine_vec([0.0, 0.0], [1.0, 0.0]), -1.0)
        self.assertAlmostEqual(Embedder.cosine_vec([1.0, 0.0], [1.0, 0.0]), 1.0)
        self.assertAlmostEqual(Embedder.cosine_vec([1.0, 0.0], [0.0, 1.0]), 0.0)

    def test_lru_capacity_evicts_oldest(self) -> None:
        emb = Embedder("http://127.0.0.1:9/v1", transport=self.ft, capacity=8, clock=self.clk)
        for i in range(10):
            emb.vec(f"t{i}")
        self.assertEqual(self.ft.calls, 10)
        self.assertEqual(emb.stats()["cached"], 8)
        emb.vec("t0")                              # 已被挤出 → 重新嵌入
        self.assertEqual(self.ft.calls, 11)
        emb.vec("t9")                              # 还在 → 命中
        self.assertEqual(self.ft.calls, 11)

    def test_failure_degrades_and_backs_off(self) -> None:
        self.ft.fail = True
        self.assertIsNone(self.emb.vec("boom"))
        self.assertFalse(self.emb.available(), "失败后进入冷却")
        n = self.ft.calls
        self.assertIsNone(self.emb.vec("boom"))
        self.assertEqual(self.ft.calls, n, "冷却期内不应重复打网络")
        self.clk.advance(31)
        self.assertTrue(self.emb.available(), "冷却结束应自动恢复")
        self.ft.fail = False
        self.assertIsNotNone(self.emb.vec("boom"))
        self.assertEqual(self.ft.calls, n + 1)

    def test_malformed_response_is_none(self) -> None:
        class Bad:
            def post_json(self, url, payload, timeout_s):
                return {"data": [{"nope": 1}]}
        emb = Embedder("http://127.0.0.1:9/v1", transport=Bad(), clock=self.clk)
        self.assertIsNone(emb.vec("x"))
        self.assertFalse(emb.available())

    def test_http_transport_never_raises(self) -> None:
        # 直接打一个必然拒绝连接的本地端口：必须吞掉异常返回 None（缓存的降级契约）。
        t = HttpTransport(timeout_s=0.05)
        self.assertIsNone(t.post_json("http://127.0.0.1:9/v1/embeddings", {"input": "x"}, 0.05))


# ---------------------------------------------------------------- 键 / 规范化


class TestKeyAndCanonical(unittest.TestCase):
    def setUp(self) -> None:
        self.emb = CountingEmbedder()
        self.cache = ResponseCache(make_cfg(semantic_enabled=False), self.emb, clock=Clock())

    def test_canonical(self) -> None:
        self.assertEqual(canonical("  Hello,   World!!!  "), "hello, world")
        self.assertEqual(canonical("状态？"), "状态")
        self.assertEqual(canonical(""), "")

    def test_key_requires_cache_flag(self) -> None:
        self.assertIsNone(self.cache.key(make_req("hi", cache=False)))
        self.assertIsNotNone(self.cache.key(make_req("hi", cache=True)))

    def test_key_normalization(self) -> None:
        a = self.cache.key(make_req("Hello,   World!!!"))
        b = self.cache.key(make_req("hello, world"))
        self.assertEqual(a, b, "大小写/空白/句末标点不应影响精确命中")

    def test_key_sensitive_to_max_tokens_and_temperature(self) -> None:
        base = self.cache.key(make_req("hi"))
        self.assertNotEqual(base, self.cache.key(make_req("hi", max_tokens=512)))
        self.assertNotEqual(base, self.cache.key(make_req("hi", temperature=0.7)))
        # 浮点归一：0.0 与 0 视为同一温度
        self.assertEqual(base, self.cache.key(make_req("hi", temperature=0.0)))

    def test_key_role_matters(self) -> None:
        self.assertNotEqual(self.cache.key(make_req("hi", role="user")),
                            self.cache.key(make_req("hi", role="system")))

    def test_key_empty_messages(self) -> None:
        req = ChatRequest(messages=[], cache=True)
        self.assertIsNone(self.cache.key(req))

    def test_put_ignored_without_cache_flag(self) -> None:
        self.cache.put(make_req("hi", cache=False), {"ok": True}, "local")
        self.assertEqual(self.cache.stats()["size"], 0)
        self.assertIsNone(self.cache.get(make_req("hi", cache=False)))
        self.assertEqual(self.cache.stats()["hits"], 0)
        self.assertEqual(self.cache.stats()["misses"], 0, "非缓存请求不计入命中率")


# ---------------------------------------------------------------- 精确命中 / TTL


class TestExactAndTtl(unittest.TestCase):
    def setUp(self) -> None:
        self.clk = Clock()
        self.emb = CountingEmbedder()
        self.cache = ResponseCache(make_cfg(semantic_enabled=False, cache_ttl_s=10),
                                   self.emb, clock=self.clk)

    def test_exact_hit(self) -> None:
        req = make_req("你好，世界")
        self.cache.put(req, {"choices": [{"message": {"content": "ok"}}]}, "local")
        hit = self.cache.get(req)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.kind, "exact")
        self.assertEqual(hit.entry.routed, "local")
        self.assertEqual(hit.entry.body["choices"][0]["message"]["content"], "ok")
        st = self.cache.stats()
        self.assertEqual((st["hits"], st["exact_hits"], st["misses"]), (1, 1, 0))

    def test_ttl_expiry(self) -> None:
        req = make_req("你好")
        self.cache.put(req, {"ok": 1}, "local")
        self.clk.advance(9)
        self.assertIsNotNone(self.cache.get(req))
        self.clk.advance(2)                        # 累计 11 > ttl 10
        self.assertIsNone(self.cache.get(req))
        st = self.cache.stats()
        self.assertEqual(st["size"], 0)
        self.assertEqual(st["expired"], 1)
        self.assertEqual(st["misses"], 1)

    def test_ttl_non_positive_means_no_expiry(self) -> None:
        cache = ResponseCache(make_cfg(semantic_enabled=False, cache_ttl_s=0),
                              self.emb, clock=self.clk)
        req = make_req("long lived")
        cache.put(req, {"ok": 1}, "local")
        self.clk.advance(10 ** 6)
        self.assertIsNotNone(cache.get(req))

    def test_overwrite_same_key(self) -> None:
        req = make_req("dup")
        self.cache.put(req, {"v": 1}, "local")
        self.cache.put(req, {"v": 2}, "local")
        hit = self.cache.get(req)
        assert hit is not None
        self.assertEqual(hit.entry.body["v"], 2)
        self.assertEqual(self.cache.stats()["size"], 1)
        # 重复 put 不应让 LSH 桶里出现重复 key
        for bucket in self.cache._lsh.values():
            self.assertEqual(len(bucket), len(set(bucket)))

    def test_prune_removes_expired_and_cleans_lsh(self) -> None:
        cfg = make_cfg(semantic_enabled=False, cache_ttl_s=10, cache_max=64)
        cache = ResponseCache(cfg, self.emb, clock=self.clk)
        for i in range(4):
            cache.put(make_req(f"条目 {i} 内容"), {"i": i}, "local")
        self.assertGreater(cache.stats()["lsh_buckets"], 0)
        self.clk.advance(11)
        removed = cache.prune()
        self.assertEqual(removed, 4)
        st = cache.stats()
        self.assertEqual(st["size"], 0)
        self.assertEqual(st["lsh_buckets"], 0, "TTL 过期必须同步清空 LSH 索引")
        self.assertEqual(st["lsh_keys"], 0)
        self.assertEqual(cache.prune(), 0, "再 prune 应为幂等")

    def test_cache_disabled(self) -> None:
        cache = ResponseCache(make_cfg(cache_enabled=False), self.emb, clock=self.clk)
        req = make_req("x")
        cache.put(req, {"ok": 1}, "local")
        self.assertIsNone(cache.get(req))
        self.assertEqual(cache.stats()["size"], 0)


# ---------------------------------------------------------------- 核心：嵌入预算


class TestEmbedCallBudget(unittest.TestCase):
    """验收核心：一次 get() 里查询只 embed 1 次，候选条目 0 次（向量来自 CacheEntry.vec）。

    dsh-ago 的对照数字：N=32 个缓存条目时，一次未命中 = 2N = **64** 次 HTTP 嵌入调用。
    """

    N = 32

    def _build(self):
        texts = [f"entry number {i} about weather patterns in region {i}" for i in range(self.N)]
        texts[0] = "请把手机屏幕亮度调低一些"          # 目标条目：与查询同向、不同字面
        query_text = "帮我把手机屏幕调暗一点"
        table = {texts[0]: TARGET_VEC, query_text: TARGET_VEC}
        for t in texts[1:]:
            table[t] = OTHER_VEC
        emb = CountingEmbedder(table=table, dim=64)
        cfg = make_cfg(cache_max=64, semantic_min_sim=0.92, semantic_margin=0.04)
        cache = ResponseCache(cfg, emb, clock=Clock())
        for i, t in enumerate(texts):
            cache.put(make_req(t), {"i": i}, "local")
        return texts, query_text, emb, cache

    def test_get_embeds_query_once_and_reuses_entry_vectors(self) -> None:
        texts, query_text, emb, cache = self._build()

        # put 阶段：每条目一次（这本身是必要的；且被 LRU 兜底，不会重复）
        self.assertEqual(emb.transport_calls, self.N)
        for t in texts:
            self.assertEqual(emb.calls[t], 1)

        # 查询与所有条目文本都不同 → 必然走到语义打分阶段（32 个候选全部参与）
        before = budget_snapshot(emb)
        hit = cache.get(make_req(query_text))
        delta = budget_delta(before, emb.calls)
        total = sum(delta.values())

        self.assertIsNotNone(hit, "语义应命中（向量同向且 margin 足够）")
        assert hit is not None
        self.assertEqual(hit.kind, "semantic")
        self.assertEqual(hit.entry.text, texts[0])

        self.assertEqual(delta.get(query_text, 0), 1, "查询文本在一次 get 里只应 embed 一次")
        for t in texts:
            self.assertEqual(delta.get(t, 0), 0,
                             f"候选条目不应在 get 里重新嵌入：{t!r}")
        old_2n = 2 * self.N
        self.assertEqual(total, 1, f"改前 2N={old_2n} 次/未命中 get，改后 {total} 次")
        self.assertLessEqual(total, 1, f"必须 ≤1 次（dsh-ago 是 {old_2n} 次）")

        # 再 get 一次：条目仍然 0 次；查询由 LRU 兜底（本假 embedder 无缓存，故 1 次）
        before2 = budget_snapshot(emb)
        hit2 = cache.get(make_req(query_text))
        delta2 = budget_delta(before2, emb.calls)
        self.assertIsNotNone(hit2)
        for t in texts:
            self.assertEqual(delta2.get(t, 0), 0)
        self.assertEqual(sum(delta2.values()), 1)

    def test_real_embedder_makes_steady_state_free(self) -> None:
        """真 Embedder（LRU）+ 假网络：32 条目 put 后，首次 get=1 次 POST，第二次 get=0 次。"""
        texts = [f"entry number {i} about weather patterns in region {i}" for i in range(self.N)]
        texts[0] = "请把手机屏幕亮度调低一些"          # 目标条目：与查询同向、不同字面
        query_text = "帮我把手机屏幕调暗一点"
        table = {texts[0]: TARGET_VEC, query_text: TARGET_VEC}
        for t in texts[1:]:
            table[t] = OTHER_VEC
        ft = FakeTransport(table=table, dim=64)
        emb = Embedder("http://127.0.0.1:9/v1", transport=ft, clock=Clock())
        cache = ResponseCache(make_cfg(cache_max=64), emb, clock=Clock())
        for i, t in enumerate(texts):
            cache.put(make_req(t), {"i": i}, "local")
        self.assertEqual(ft.calls, self.N, "put 阶段每条目一次")

        hit = cache.get(make_req(query_text))
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.kind, "semantic")
        self.assertEqual(ft.calls, self.N + 1, "get 只多一次（查询）；候选全部复用 CacheEntry.vec")

        cache.get(make_req(query_text))
        self.assertEqual(ft.calls, self.N + 1, "重复查询应完全命中 LRU → 0 次网络")
        self.assertEqual(cache.stats()["embedder"]["calls"], self.N + 1)

    def test_backfill_happens_at_most_once_per_entry(self) -> None:
        """嵌入器不可用时 put 的条目 vec=None；恢复后语义读最多回填一次。"""
        texts = ["回填条目零号", "回填条目一号", "回填条目二号"]
        query_text = "回填查询指令"
        table = {texts[0]: TARGET_VEC, query_text: TARGET_VEC}
        for t in texts[1:]:
            table[t] = OTHER_VEC
        emb = CountingEmbedder(table=table, dim=64, up=False)
        cache = ResponseCache(make_cfg(cache_max=64), emb, clock=Clock())
        for t in texts:
            cache.put(make_req(t), {"ok": 1}, "local")
        self.assertEqual(emb.transport_calls, 0, "嵌入器不可用时 put 不嵌入")
        self.assertIsNone(cache.get(make_req(query_text)), "不可用时语义层直接降级")

        emb.set_available(True)
        before = budget_snapshot(emb)
        hit = cache.get(make_req(query_text))
        delta = budget_delta(before, emb.calls)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.kind, "semantic")
        self.assertEqual(delta.get(query_text, 0), 1)
        for t in texts:
            self.assertLessEqual(delta.get(t, 0), 1, f"每个候选最多回填一次：{t!r}")

        before2 = budget_snapshot(emb)
        cache.get(make_req(query_text))
        delta2 = budget_delta(before2, emb.calls)
        for t in texts:
            self.assertEqual(delta2.get(t, 0), 0, "回填后向量应留在 CacheEntry.vec 里复用")

    def test_no_embedder_no_network(self) -> None:
        """未配置嵌入端点时：语义层关闭，不尝试网络，精确/LSH 仍可用。"""
        cfg = make_cfg(semantic_enabled=True, embed_url="", local_url="")
        cache = ResponseCache(cfg)
        self.assertIsNone(cache.embedder)
        req = make_req("deterministic answer")
        cache.put(req, {"ok": 1}, "local")
        hit = cache.get(req)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.kind, "exact")
        self.assertIsNone(cache.get(make_req("something else")))


# ---------------------------------------------------------------- LSH


class TestLshTier(unittest.TestCase):
    BASE = ("alpha bravo charlie delta echo foxtrot golf hotel india juliet "
            "kilo lima mike november oscar papa quebec romeo sierra tango "
            "uniform victor whiskey xray yankee zulu one two three four five six")

    def setUp(self) -> None:
        self.emb = CountingEmbedder()
        self.cache = ResponseCache(make_cfg(semantic_enabled=False, cache_max=64),
                                   self.emb, clock=Clock())

    def test_near_duplicate_hits_lsh(self) -> None:
        entry_text = self.BASE
        # 只差标点：token 集合相同（极性签名一致），但 canonical 后精确键不同
        # → 必须由 LSH 层接住
        query_text = self.BASE.replace(" ", ", ")
        self.cache.put(make_req(entry_text), {"ok": "base"}, "local")
        hit = self.cache.get(make_req(query_text))
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.kind, "lsh")
        self.assertEqual(hit.entry.text, entry_text)
        self.assertEqual(self.cache.stats()["lsh_hits"], 1)

    def test_unrelated_text_misses(self) -> None:
        self.cache.put(make_req(self.BASE), {"ok": 1}, "local")
        self.assertIsNone(self.cache.get(make_req("完全不同的一段中文提示词内容测试")))

    def test_lsh_respects_polarity(self) -> None:
        entry_text = "请 开启 beta 功能模块 并 记录 日志 " + self.BASE
        query_text = entry_text.replace("开启", "关闭")
        self.cache.put(make_req(entry_text), {"ok": 1}, "local")
        self.assertIsNone(self.cache.get(make_req(query_text)),
                          "极性相反（开启→关闭）必须拒绝，哪怕 LSH 很像")
        self.assertGreaterEqual(self.cache.stats()["semantic_rejected"], 1)

    def test_lsh_bucket_has_no_duplicates(self) -> None:
        req = make_req(self.BASE)
        for _ in range(5):
            self.cache.put(req, {"ok": 1}, "local")
        for bucket in self.cache._lsh.values():
            self.assertLessEqual(len(bucket), 1)

    def test_jaccard_threshold_constant(self) -> None:
        self.assertEqual(LSH_JACCARD_THRESHOLD, 0.70)


# ---------------------------------------------------------------- 语义 / margin / 极性


class TestSemanticTier(unittest.TestCase):
    def _cache(self, table, cfg_kw=None, emb=None, clock=None):
        emb = emb or CountingEmbedder(table=table, dim=2)
        base = dict(cache_max=64, semantic_enabled=True, semantic_min_sim=0.90,
                    semantic_margin=0.04, semantic_verify_polarity=True)
        base.update(cfg_kw or {})
        return ResponseCache(make_cfg(**base), emb, clock=clock or Clock()), emb

    def test_semantic_hit_with_margin(self) -> None:
        entry_text = "把服务重启一下就好"
        query_text = "请帮我重新启动这个服务"
        cache, _ = self._cache({entry_text: [1.0, 0.0], query_text: [1.0, 0.0]})
        cache.put(make_req(entry_text), {"ok": 1}, "local")
        hit = cache.get(make_req(query_text))
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.kind, "semantic")
        self.assertEqual(cache.stats()["semantic_hits"], 1)

    def test_margin_rejects_ambiguous_top(self) -> None:
        # 三个候选余弦都 ≈1，top1-top2 < margin → 不许命中
        query_text = "ambiguous query text"
        table = {query_text: [1.0, 0.0],
                 "candidate one": [math.cos(0.05), math.sin(0.05)],
                 "candidate two": [math.cos(0.06), math.sin(0.06)],
                 "candidate three": [math.cos(0.07), math.sin(0.07)]}
        cache, _ = self._cache(table, {"semantic_margin": 0.04})
        for t in ("candidate one", "candidate two", "candidate three"):
            cache.put(make_req(t), {"ok": 1}, "local")
        self.assertIsNone(cache.get(make_req(query_text)))
        self.assertGreaterEqual(cache.stats()["semantic_rejected"], 1)

    def test_below_min_sim_misses(self) -> None:
        query_text = "below threshold query"
        table = {query_text: [1.0, 0.0], "far candidate": [0.0, 1.0]}
        cache, _ = self._cache(table)
        cache.put(make_req("far candidate"), {"ok": 1}, "local")
        self.assertIsNone(cache.get(make_req(query_text)))
        self.assertGreaterEqual(cache.stats()["semantic_rejected"], 1)

    def test_polarity_rejects_semantic_hit(self) -> None:
        entry_text = "开启 beta 功能模块并记录日志"
        query_text = "关闭 beta 功能模块并记录日志"
        cache, _ = self._cache({entry_text: [1.0, 0.0], query_text: [1.0, 0.0]})
        cache.put(make_req(entry_text), {"ok": 1}, "local")
        self.assertIsNone(cache.get(make_req(query_text)))
        self.assertGreaterEqual(cache.stats()["semantic_rejected"], 1)
        self.assertEqual(cache.stats()["semantic_hits"], 0)

    def test_polarity_off_allows_hit(self) -> None:
        entry_text = "开启 beta 功能模块并记录日志"
        query_text = "关闭 beta 功能模块并记录日志"
        cache, _ = self._cache({entry_text: [1.0, 0.0], query_text: [1.0, 0.0]},
                               {"semantic_verify_polarity": False})
        cache.put(make_req(entry_text), {"ok": 1}, "local")
        hit = cache.get(make_req(query_text))
        self.assertIsNotNone(hit)
        assert hit is not None
        # 关掉校验后，LSH 层就会直接接住（更早、更便宜），也可能走到语义层
        self.assertIn(hit.kind, ("lsh", "semantic"))

    def test_polarity_signature(self) -> None:
        self.assertEqual(polarity("开启 X"), polarity("开启 X"))
        self.assertNotEqual(polarity("开启 X"), polarity("关闭 X"))
        self.assertNotEqual(polarity("设置 3 个"), polarity("设置 7 个"))
        self.assertNotEqual(polarity("用 `alpha`"), polarity("用 `beta`"))
        self.assertIn("tok=", polarity("use config.json now"))

    def test_semantic_disabled(self) -> None:
        cache, emb = self._cache({}, {"semantic_enabled": False})
        entry_text = "x1"
        query_text = "x2"
        cache.put(make_req(entry_text), {"ok": 1}, "local")
        self.assertIsNone(cache.get(make_req(query_text)))
        self.assertEqual(emb.transport_calls, 0)


# ---------------------------------------------------------------- 容量驱逐 + LSH 清理


class TestEvictionAndLshCleanup(unittest.TestCase):
    def setUp(self) -> None:
        self.emb = CountingEmbedder()
        self.cfg = make_cfg(semantic_enabled=False, cache_max=3, cache_ttl_s=0)
        self.cache = ResponseCache(self.cfg, self.emb, clock=Clock())

    def _orphans(self) -> list[str]:
        return [k for bucket in self.cache._lsh.values() for k in bucket
                if k not in self.cache._cache]

    def test_capacity_eviction_cleans_lsh(self) -> None:
        for i in range(6):
            self.cache.put(make_req(f"eviction entry {i}"), {"i": i}, "local")
        st = self.cache.stats()
        self.assertEqual(st["size"], 3)
        self.assertEqual(st["evictions"], 3)
        self.assertEqual(self._orphans(), [], "驱逐后 LSH 桶里不许留孤儿 key")
        self.assertGreater(st["lsh_buckets"], 0)
        for bucket in self.cache._lsh.values():
            self.assertTrue(all(k in self.cache._cache for k in bucket))

    def test_prune_to_zero_clears_lsh(self) -> None:
        for i in range(3):
            self.cache.put(make_req(f"prune entry {i}"), {"i": i}, "local")
        self.assertGreater(self.cache.stats()["lsh_keys"], 0)
        self.cfg.cache_max = 0
        removed = self.cache.prune()
        self.assertEqual(removed, 3)
        st = self.cache.stats()
        self.assertEqual(st["size"], 0)
        self.assertEqual(st["lsh_buckets"], 0)
        self.assertEqual(st["lsh_keys"], 0)
        self.assertEqual(self.cache.prune(), 0)

    def test_clear_cleans_lsh_and_negative(self) -> None:
        req = make_req("clear me")
        self.cache.put(req, {"ok": 1}, "local")
        self.cache.negative(make_req("bad one"), 30)
        self.assertGreater(self.cache.stats()["lsh_keys"], 0)
        self.assertEqual(self.cache.stats()["negative"], 1)
        self.cache.clear()
        st = self.cache.stats()
        self.assertEqual((st["size"], st["lsh_buckets"], st["lsh_keys"], st["negative"]),
                         (0, 0, 0, 0))

    def test_cache_max_zero(self) -> None:
        cache = ResponseCache(make_cfg(semantic_enabled=False, cache_max=0),
                              self.emb, clock=Clock())
        req = make_req("never stored")
        cache.put(req, {"ok": 1}, "local")
        self.assertIsNone(cache.get(req))
        self.assertEqual(cache.stats()["size"], 0)
        self.assertEqual(cache.stats()["lsh_buckets"], 0)

    def test_eviction_prefers_low_frequency(self) -> None:
        """TinyLFU：被反复访问的键应活下来，冷键先走。"""
        cache = ResponseCache(make_cfg(semantic_enabled=False, cache_max=2),
                              CountingEmbedder(), clock=Clock())
        hot = make_req("hot entry")
        cold = make_req("cold entry")
        cache.put(hot, {"h": 1}, "local")
        cache.put(cold, {"c": 1}, "local")
        for _ in range(6):
            self.assertIsNotNone(cache.get(hot))
        cache.put(make_req("third entry"), {"t": 1}, "local")   # 超限触发驱逐
        self.assertIsNotNone(cache.get(hot), "热点必须留下")
        self.assertIsNone(cache.get(cold), "冷键应被 TinyLFU 选中驱逐")


# ---------------------------------------------------------------- 老化


class TestTinyLfuAging(unittest.TestCase):
    def test_aging_by_put_count(self) -> None:
        clk = Clock()
        cache = ResponseCache(make_cfg(semantic_enabled=False, cache_max=64),
                              CountingEmbedder(), clock=clk,
                              age_after_puts=2, age_after_s=10 ** 9)
        req = make_req("frequent key")
        cache.put(req, {"ok": 1}, "local")
        key = cache.key(req)
        assert key is not None
        self.assertEqual(cache.cm_estimate(key), 1)
        cache.put(req, {"ok": 2}, "local")          # 第 2 次 put → 老化（1<<1 → 1）
        self.assertEqual(cache.cm_estimate(key), 1)
        self.assertEqual(cache.stats()["ages"], 1)
        cache.put(req, {"ok": 3}, "local")          # 计数 2
        self.assertEqual(cache.cm_estimate(key), 2)
        cache.put(req, {"ok": 4}, "local")          # 第 4 次 put → 老化（2>>1=1）
        self.assertEqual(cache.cm_estimate(key), 1)
        self.assertEqual(cache.stats()["ages"], 2)

    def test_aging_by_time(self) -> None:
        clk = Clock()
        cache = ResponseCache(make_cfg(semantic_enabled=False, cache_max=64),
                              CountingEmbedder(), clock=clk,
                              age_after_puts=0, age_after_s=10.0)
        req = make_req("time aged key")
        cache.put(req, {"ok": 1}, "local")
        key = cache.key(req)
        assert key is not None
        self.assertEqual(cache.cm_estimate(key), 1)
        clk.advance(11)
        cache.put(req, {"ok": 2}, "local")          # inc → 2，然后按时间老化 → 1
        self.assertEqual(cache.cm_estimate(key), 1)
        self.assertEqual(cache.stats()["ages"], 1)

    def test_aging_saturates_and_shifts_down(self) -> None:
        cache = ResponseCache(make_cfg(semantic_enabled=False), CountingEmbedder(),
                              clock=Clock(), age_after_puts=0, age_after_s=10 ** 9)
        key = "k"
        for _ in range(100):
            cache._cm_increment(key)
        self.assertEqual(cache.cm_estimate(key), ResponseCache.CM_MAX, "4-bit 饱和到 15")
        cache.age_counters()
        self.assertEqual(cache.cm_estimate(key), ResponseCache.CM_MAX >> 1)

    def test_counter_size(self) -> None:
        cache = ResponseCache(make_cfg(), CountingEmbedder(), clock=Clock())
        self.assertEqual(len(cache._cm), ResponseCache.CM_ROWS * ResponseCache.CM_WIDTH)
        self.assertEqual((ResponseCache.CM_ROWS, ResponseCache.CM_WIDTH), (4, 4096))
        self.assertEqual(len(cache._cm_indexes("any key")), 4)


# ---------------------------------------------------------------- 负缓存


class TestNegativeCache(unittest.TestCase):
    def setUp(self) -> None:
        self.clk = Clock()
        self.cache = ResponseCache(make_cfg(semantic_enabled=False), CountingEmbedder(),
                                   clock=self.clk)

    def test_negative_blocks_then_expires(self) -> None:
        req = make_req("flaky request")
        self.cache.negative(req, 30)
        self.assertTrue(self.cache.is_negative(req))
        self.assertTrue(self.cache.isNegative(req))     # camelCase 别名
        self.assertIsNone(self.cache.get(req))
        self.clk.advance(31)
        self.assertFalse(self.cache.is_negative(req))
        self.cache.put(req, {"ok": 1}, "local")
        self.assertIsNotNone(self.cache.get(req))

    def test_negative_requires_cache_flag(self) -> None:
        req = make_req("x", cache=False)
        self.cache.negative(req, 30)
        self.assertFalse(self.cache.is_negative(req))
        self.assertEqual(self.cache.stats()["negative"], 0)

    def test_successful_put_clears_negative(self) -> None:
        req = make_req("retry me")
        self.cache.negative(req, 30)
        self.assertTrue(self.cache.is_negative(req))
        self.cache.put(req, {"ok": 1}, "local")
        self.assertFalse(self.cache.is_negative(req))

    def test_prune_drops_expired_negative(self) -> None:
        req = make_req("pruned negative")
        self.cache.negative(req, 5)
        self.assertEqual(self.cache.stats()["negative"], 1)
        self.clk.advance(6)
        self.cache.prune()
        self.assertEqual(self.cache.stats()["negative"], 0)


# ---------------------------------------------------------------- 其它契约


class TestContractDetails(unittest.TestCase):
    def test_dataclasses(self) -> None:
        e = CacheEntry(key="k", body={"a": 1}, routed="local", ts=1.0, text="t",
                       vec=[1.0], sig=[1, 2])
        h = CacheHit(entry=e, kind="exact")
        self.assertEqual(h.kind, "exact")
        self.assertEqual(h.entry.vec, [1.0])
        self.assertEqual(e.sig, [1, 2])

    def test_stats_keys(self) -> None:
        cache = ResponseCache(make_cfg(), CountingEmbedder(), clock=Clock())
        st = cache.stats()
        for k in ("hits", "misses", "semantic_hits", "semantic_rejected", "size",
                  "lsh_buckets", "lsh_keys", "negative", "evictions", "expired"):
            self.assertIn(k, st)
        self.assertEqual(st["size"], 0)

    def test_embedder_from_cfg(self) -> None:
        cfg = make_cfg(embed_url="", local_url="http://127.0.0.1:8080/v1",
                       embed_model="bge-small-zh-q8.gguf")
        cache = ResponseCache(cfg)
        self.assertIsNotNone(cache.embedder)
        assert cache.embedder is not None
        self.assertEqual(cache.embedder.base_url, "http://127.0.0.1:8080/v1/embeddings")
        self.assertEqual(cache.embedder.model, "bge-small-zh-q8.gguf")
        self.assertEqual(cache.embedder.stats()["calls"], 0, "构造缓存不能联网")

    def test_body_is_copied(self) -> None:
        cache = ResponseCache(make_cfg(semantic_enabled=False), CountingEmbedder(),
                              clock=Clock())
        req = make_req("copy body")
        body = {"choices": [{"message": {"content": "v1"}}]}
        cache.put(req, body, "local")
        body["choices"][0]["message"]["content"] = "mutated"
        hit = cache.get(req)
        assert hit is not None
        self.assertEqual(hit.entry.body["choices"][0]["message"]["content"], "v1")

    def test_empty_text_entries_do_not_collide(self) -> None:
        """空文档签名全 0：不许挤进同一个 LSH 桶互相假命中。"""
        cache = ResponseCache(make_cfg(semantic_enabled=False), CountingEmbedder(),
                              clock=Clock())
        empty = ChatRequest(messages=[Message(role="user", content="")], cache=True)
        cache.put(empty, {"empty": True}, "local")
        self.assertEqual(cache.stats()["lsh_buckets"], 0, "空文本不入 LSH 桶")
        self.assertIsNone(cache.get(make_req("任意别的提示词")))
        # 自己精确命中仍然可以（同一个 key）
        self.assertEqual(cache.get(empty).kind, "exact")

    def test_repeated_get_does_not_grow_lsh(self) -> None:
        cache = ResponseCache(make_cfg(semantic_enabled=False, cache_max=64),
                              CountingEmbedder(), clock=Clock())
        req = make_req("stable entry " * 5)
        cache.put(req, {"ok": 1}, "local")
        buckets = cache.stats()["lsh_buckets"]
        for _ in range(5):
            self.assertIsNotNone(cache.get(req))
        self.assertEqual(cache.stats()["lsh_buckets"], buckets, "读操作不应让 LSH 增长")


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
