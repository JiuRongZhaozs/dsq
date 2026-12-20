"""记忆分层测试：L0–L3 + 三因子检索 + 一层 RAPTOR。

验收点：
  1. 超长正文自动移到 L3，L2 只留指针；
  2. 三因子打分：相关度 / 新近度 / 重要度；
  3. 分层检索：同章节命中 ≥3 条时**折叠成章节摘要**（RAPTOR 的原始动机）；
  4. 无命中时退回最近摘要，而不是返回噪声；
  5. 容量与持久化。
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from helix.gateway.memory import (
    MAX_EPISODE_CHARS,
    MemoryOS,
    relevance,
)


class TestRelevance(unittest.TestCase):
    def test_identical_high(self):
        self.assertAlmostEqual(relevance("预算五千", "预算五千"), 1.0)

    def test_disjoint_zero(self):
        self.assertEqual(relevance("完全无关", "另一个话题"), 0.0)

    def test_partial_between(self):
        s = relevance("预算 5000 美元", "预算 5000")
        self.assertGreater(s, 0.0)
        self.assertLess(s, 1.0)

    def test_empty_safe(self):
        self.assertEqual(relevance("", "x"), 0.0)
        self.assertEqual(relevance("x", ""), 0.0)


class TestEpisodes(unittest.TestCase):
    def test_add_and_render(self):
        m = MemoryOS()
        ep = m.add_episode("s1", "user", "项目代号 AURORA-7731")
        self.assertEqual(ep.session, "s1")
        self.assertIn("AURORA-7731", ep.render())

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            MemoryOS().add_episode("s", "user", "   ")

    def test_long_text_archived_to_l3(self):
        m = MemoryOS()
        big = "x" * (MAX_EPISODE_CHARS + 500)
        ep = m.add_episode("s", "tool", big)
        self.assertTrue(ep.archived_key, "超长正文应移到 L3")
        self.assertLessEqual(len(ep.text), MAX_EPISODE_CHARS + 60)
        self.assertEqual(m.recall_archive(ep.archived_key), big)

    def test_add_turn_skips_system(self):
        class M:
            def __init__(self, role, content):
                self.role, self.content = role, content
        m = MemoryOS()
        eps = m.add_turn("s", [M("system", "提示"), M("user", "问题"), M("assistant", "回答")])
        self.assertEqual(len(eps), 2, "system 不该进记忆")

    def test_capacity_trim(self):
        m = MemoryOS(capacity_episodes=10)
        for i in range(30):
            m.add_episode("s", "user", f"第{i}条互不相同的内容{i*97}")
        self.assertLessEqual(len(m.episodes), 10)


class TestSummaryAndArchive(unittest.TestCase):
    def test_latest_summary(self):
        m = MemoryOS()
        m.add_summary("s1", "第一次摘要")
        time.sleep(0.01)
        latest = m.add_summary("s1", "第二次摘要")
        self.assertEqual(m.latest_summary("s1").id, latest.id)

    def test_archive_capacity(self):
        m = MemoryOS()
        for i in range(700):
            m.archive(f"k{i}", f"v{i}")
        self.assertLessEqual(len(m.archives), 512)


class TestRetrieval(unittest.TestCase):
    def _corpus(self):
        m = MemoryOS()
        m.add_episode("s", "user", "项目代号是 AURORA-7731，请记住", importance=0.9)
        m.add_episode("s", "user", "今天中午吃什么好呢", importance=0.1)
        m.add_episode("s", "user", "预算批下来了 5000 美元", importance=0.8)
        return m

    def test_page_in_finds_relevant(self):
        m = self._corpus()
        eps = m.page_in("项目代号是什么", k=3)
        self.assertTrue(eps)
        self.assertIn("AURORA-7731", eps[0].text)

    def test_importance_lifts_ranking(self):
        m = MemoryOS(recency_tau_s=1e12)   # 关掉新近度影响
        m.add_episode("s", "user", "预算相关甲", importance=0.95)
        m.add_episode("s", "user", "预算相关乙", importance=0.05)
        eps = m.page_in("预算", k=2)
        self.assertGreaterEqual(eps[0].importance, eps[-1].importance)

    def test_retrieve_text_empty_when_no_hit(self):
        m = MemoryOS()
        m.add_episode("s", "user", "完全无关的内容", importance=0.5)
        txt = m.retrieve_text("zzzz不存在的词", k=3)
        self.assertEqual(txt, "", "无命中应返回空串，让调用方跳过注入")

    def test_summary_fallback_when_no_hit(self):
        m = MemoryOS()
        m.add_summary("s", "很久以前的摘要内容")
        hits = m.retrieve("zzzz完全无匹配", k=3, session="s")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].kind, "summary")

    def test_cluster_folding(self):
        """同章节命中 ≥3 条 → 折叠成章节摘要。"""
        m = MemoryOS(cluster_size=4)
        for i in range(6):
            m.add_episode("s", "user", f"缓存相关讨论第{i}条：缓存命中率与淘汰策略")
        m.build_clusters(session="s")
        self.assertTrue(m.clusters)
        hits = m.retrieve("缓存 命中率", k=6, session="s")
        self.assertTrue(any(h.kind in ("cluster", "episode") for h in hits))
        # 至少有一次能折成 cluster
        kinds = {h.kind for h in m.retrieve("缓存", k=6, session="s")}
        self.assertIn("cluster", kinds)

    def test_cluster_with_custom_summarizer(self):
        m = MemoryOS(cluster_size=2, summarize=lambda body: "自定义摘要")
        for i in range(4):
            m.add_episode("s", "user", f"内容{i}互不相同")
        cls = m.build_clusters(session="s")
        self.assertTrue(cls)
        self.assertEqual(cls[0].summary, "自定义摘要")

    def test_cluster_extractive_fallback(self):
        m = MemoryOS(cluster_size=2)
        m.add_episode("s", "user", "第一句。后面还有。")
        m.add_episode("s", "user", "另一条。也在。")
        m.add_episode("s", "user", "第三条。继续。")
        cls = m.build_clusters(session="s")
        self.assertTrue(cls[0].summary, "无摘要器时应抽取式兜底")

    def test_session_isolation(self):
        m = MemoryOS()
        m.add_episode("a", "user", "会话A的机密内容", importance=0.9)
        m.add_episode("b", "user", "会话B的机密内容", importance=0.9)
        eps = m.page_in("机密内容", k=5, session="a")
        self.assertTrue(all(e.session == "a" for e in eps))


class TestPersistence(unittest.TestCase):
    def test_roundtrip(self):
        m = MemoryOS()
        m.add_episode("s", "user", "要保存的片段")
        m.add_summary("s", "要保存的摘要")
        m.archive("k1", "归档内容")
        m.build_clusters()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "mem.json"
            m.save(p)
            back = MemoryOS.load(p)
        self.assertEqual(len(back.episodes), 1)
        self.assertEqual(len(back.summaries), 1)
        self.assertEqual(back.recall_archive("k1"), "归档内容")
        self.assertIsInstance(back.clusters, list)

    def test_load_missing_is_empty(self):
        m = MemoryOS.load("/tmp/no-such-memory-file-xyz.json")
        self.assertEqual(m.stats()["episodes"], 0)


class TestStats(unittest.TestCase):
    def test_stats_keys(self):
        m = MemoryOS()
        m.add_episode("s", "user", "x")
        s = m.stats()
        for k in ("episodes", "summaries", "clusters", "archives",
                  "retrievals", "hits", "hit_rate"):
            self.assertIn(k, s)


if __name__ == "__main__":
    unittest.main()
