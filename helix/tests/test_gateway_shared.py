"""共享状态层测试：四个通道的语义与不变量。

对应关系：
  * `SharedPlan`   ← 参考实现 dsh-ago 的 `SharedPlan`（6h 衰减 / 0.82 去重 / 容量 32）
  * `IdeaBoard`    ← 本实现新增（参考实现没有"还没定的事"这个通道）
  * `ContextSync`  ← 参考实现的 SCP 协议（稳定前缀 + 增量包）
  * `FactStore`    ← 参考实现的 memoryList 的结构化 + 带有效期版本
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from helix.gateway.shared import (
    CAPACITY_IDEA,
    CAPACITY_PLAN,
    DUPLICATE_OVERLAP,
    ContextSync,
    FactStore,
    IdeaBoard,
    SharedPlan,
    SharedState,
    content_hash,
    overlap,
)


class TestOverlap(unittest.TestCase):
    def test_identical_is_one(self):
        self.assertAlmostEqual(overlap("预算五千美元", "预算五千美元"), 1.0)

    def test_disjoint_is_zero(self):
        self.assertEqual(overlap("完全无关", "另一个东西"), 0.0)

    def test_paraphrase_above_threshold(self):
        # 只改标点/顺序，字符集几乎相同 → 应判为同一条
        self.assertGreater(overlap("预算 5000 美元", "预算5000美元。"), DUPLICATE_OVERLAP)

    def test_empty_safe(self):
        self.assertEqual(overlap("", "x"), 0.0)


class TestSharedPlan(unittest.TestCase):
    def test_add_and_render(self):
        p = SharedPlan()
        p.add("goal", "把网关跑起来")
        self.assertEqual(p.text(), "[goal] 把网关跑起来")

    def test_dedupe_by_overlap(self):
        p = SharedPlan()
        p.add("decision", "预算 5000 美元")
        p.add("decision", "预算 5000 美元")   # 完全相同
        self.assertEqual(len(p), 1)
        # 同 kind + 高度重叠（只改标点）
        p.add("decision", "预算5000美元。")
        self.assertEqual(len(p), 1, "重叠 >0.82 应视为同一条")

    def test_different_kind_not_deduped(self):
        p = SharedPlan()
        p.add("goal", "预算 5000 美元")
        p.add("decision", "预算 5000 美元")
        self.assertEqual(len(p), 2, "不同 kind 是不同的条目")

    def test_capacity_evicts_lowest_score(self):
        p = SharedPlan(capacity=CAPACITY_PLAN)
        for i in range(CAPACITY_PLAN + 5):
            p.add("note", f"第{i}条完全不同的记录内容")
        self.assertLessEqual(len(p), CAPACITY_PLAN)

    def test_decay_reduces_score(self):
        p = SharedPlan(tau_s=0.001)   # 极小半衰期，测衰减
        p.add("goal", "会被衰减掉的条目文本")
        time.sleep(0.01)
        top = p.top(1)
        self.assertTrue(top)
        self.assertLess(top[0].score, 1.0)

    def test_top_k_limit(self):
        p = SharedPlan()
        # 注意：中文短句的字符集重叠很容易 >0.82（这是 0.82 阈值在中文上的真实缺陷），
        # 所以这里用**字符集几乎不重叠**的文本，才能真的测到 12 条。
        distinct = ["阿尔法", "贝塔", "伽马", "德尔塔", "艾普西龙", "泽塔",
                    "伊塔", "西塔", "约塔", "卡帕", "兰姆达", "缪"]
        for i, w in enumerate(distinct):
            p.add("note", w)
        self.assertEqual(len(p.top(8)), 8)

    def test_empty_text_rejected(self):
        p = SharedPlan()
        with self.assertRaises(ValueError):
            p.add("goal", "   ")


class TestIdeaBoard(unittest.TestCase):
    def test_add_and_status_marks(self):
        b = IdeaBoard()
        i = b.add("可能是缓存导致的", "hypothesis")
        self.assertEqual(i.status, "open")
        self.assertIn("?", b.text())

    def test_resolve_by_text(self):
        b = IdeaBoard()
        b.add("试试换量化档", "hypothesis")
        self.assertTrue(b.resolve("试试换量化档", "rejected"))
        self.assertEqual(b.open_items(), [], "rejected 不该出现在 open_items")

    def test_resolve_by_id(self):
        b = IdeaBoard()
        i = b.add("走本地压缩", "hypothesis")
        self.assertTrue(b.resolve(i.id, "confirmed"))
        self.assertEqual(b.open_items(), [])

    def test_invalid_status_raises(self):
        b = IdeaBoard()
        b.add("x", "hypothesis")
        with self.assertRaises(ValueError):
            b.resolve("x", "not_a_status")

    def test_deadend_decays_faster(self):
        b = IdeaBoard(tau_s=1000.0)
        live = b.add("还在考虑的假设内容", "hypothesis")
        dead = b.add("已经否掉的死路内容", "deadend")
        # 把两者 ts 对齐，否则"后创建的衰减更少"会盖住真实差异
        t = time.time() - 0.05
        live.ts = dead.ts = t
        b._decayed()
        self.assertLess(dead.score, live.score, "死路衰减应更快")

    def test_capacity(self):
        b = IdeaBoard(capacity=CAPACITY_IDEA)
        for i in range(CAPACITY_IDEA + 4):
            b.add(f"互不相同的想法第{i}条", "hypothesis")
        self.assertLessEqual(len(b._ideas), CAPACITY_IDEA)

    def test_unknown_kind_falls_back(self):
        b = IdeaBoard()
        i = b.add("随便写点什么", "不存在的类型")
        self.assertEqual(i.kind, "hypothesis")


class TestContextSync(unittest.TestCase):
    def _msgs(self):
        class M:
            def __init__(self, role, content):
                self.role, self.content = role, content
        return [M("system", "你是助手"), M("user", "干活")]

    def test_stable_prefix_is_deterministic(self):
        """同样的稳定输入 → 同样的前缀哈希（这是缓存命中的前提）。"""
        a = ContextSync().build(self._msgs(), plan_text="目标：跑通", facts=["代号 AURORA-7731"])
        b = ContextSync().build(self._msgs(), plan_text="目标：跑通", facts=["代号 AURORA-7731"])
        self.assertEqual(a.prefix_hash, b.prefix_hash)

    def test_prefix_changes_when_plan_changes(self):
        a = ContextSync().build(self._msgs(), plan_text="目标：跑通")
        b = ContextSync().build(self._msgs(), plan_text="目标：换一个")
        self.assertNotEqual(a.prefix_hash, b.prefix_hash)

    def test_delta_holds_volatile_parts(self):
        p = ContextSync().build(self._msgs(), summary="之前聊了排期", task="现在问预算")
        self.assertIn("排期", p.delta)
        self.assertIn("现在问预算", p.delta)
        self.assertNotIn("现在问预算", p.stable, "易变内容不能进入稳定前缀")

    def test_stable_changed_detection(self):
        s = ContextSync()
        p1 = s.build(self._msgs(), plan_text="A")
        self.assertFalse(s.stable_changed(p1), "首轮没有上一轮可比")
        p2 = s.build(self._msgs(), plan_text="B")
        self.assertTrue(s.stable_changed(p2))

    def test_to_messages_is_two(self):
        p = ContextSync().build(self._msgs(), summary="s", task="t")
        msgs = ContextSync().to_messages(p)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["role"], "system")
        self.assertEqual(msgs[1]["role"], "user")

    def test_content_hash_stable(self):
        self.assertEqual(content_hash("abc"), content_hash("abc"))
        self.assertNotEqual(content_hash("abc"), content_hash("abd"))


class TestFactStore(unittest.TestCase):
    def test_ttl_expiry(self):
        s = FactStore()
        s.add("用户", "位置", "北京", ttl_s=0.01)
        self.assertEqual(len(s.active()), 1)
        time.sleep(0.02)
        self.assertEqual(len(s.active()), 0, "过期事实不该再出现")

    def test_no_ttl_never_expires(self):
        s = FactStore()
        s.add("项目", "代号", "AURORA-7731", ttl_s=0)
        time.sleep(0.01)
        self.assertEqual(len(s.active()), 1)

    def test_supersede_lowers_old_confidence(self):
        s = FactStore()
        s.add("用户", "位置", "北京")
        s.add("用户", "位置", "上海")
        act = s.active()
        self.assertEqual(len(act), 2, "旧值保留以便追溯")
        conf = {f.obj: f.confidence for f in act}
        self.assertLess(conf["北京"], conf["上海"])

    def test_query_ranks_by_overlap(self):
        s = FactStore()
        s.add("项目", "代号", "AURORA-7731")
        s.add("服务器", "核数", "8")
        hit = s.query("项目代号是什么")
        self.assertTrue(hit)
        self.assertEqual(hit[0].predicate, "代号")

    def test_empty_subject_rejected(self):
        s = FactStore()
        with self.assertRaises(ValueError):
            s.add("", "位置", "北京")


class TestSharedState(unittest.TestCase):
    def test_inject_text_combines_channels(self):
        st = SharedState()
        st.plan.add("goal", "跑通网关")
        st.ideas.add("可能是缓存问题", "hypothesis")
        st.facts.add("项目", "代号", "AURORA-7731")
        txt = st.inject_text(task="项目代号")
        self.assertIn("共享计划", txt)
        self.assertIn("未定想法", txt)
        self.assertIn("事实", txt)

    def test_save_load_roundtrip(self):
        st = SharedState()
        st.plan.add("goal", "跑通网关")
        st.ideas.add("可能是缓存问题", "hypothesis")
        st.facts.add("项目", "代号", "AURORA-7731", ttl_s=0)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "shared.json"
            st.save(p)
            back = SharedState.load(p)
        self.assertEqual(len(back.plan), 1)
        self.assertEqual(len(back.ideas._ideas), 1)
        self.assertEqual(len(back.facts.active()), 1)
        self.assertIn("AURORA-7731", back.inject_text())

    def test_load_missing_file_is_empty(self):
        st = SharedState.load("/tmp/definitely-not-here-xyz.json")
        self.assertEqual(st.stats()["plan"], 0)

    def test_stats(self):
        st = SharedState()
        st.facts.add("a", "b", "c")
        self.assertEqual(st.stats()["facts_active"], 1)


if __name__ == "__main__":
    unittest.main()
