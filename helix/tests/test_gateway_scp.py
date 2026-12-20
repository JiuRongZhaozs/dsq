"""DSH-SCP 协议测试：按 dsh-ago 的 `docs/PROTOCOL-SCP.md` 逐条验收。

验收点（对应原文档的硬要求）：
  1. 帧只有两条消息（system=稳定前缀，user=增量包）；
  2. 稳定前缀 = 系统 + 工具名 + 事实表，**事实表按 key 排序**（字节级稳定前提）；
  3. 事实表最多 40 条；
  4. `facts_only` 不带历史要点（原文档实测这条最快最省：95 token / 8.0×）；
  5. 协议版本字段 `scp`；
  6. 前缀稳定性检查能给出**首个分歧字符位置**；
  7. 事实抽取覆盖路径/标识/数值/约束/决策五类，且标识支持数字前缀。
"""

from __future__ import annotations

import unittest

from helix.gateway.scp import (
    MAX_FACTS,
    SCP_VERSION,
    PrefixCheck,
    ScpBuilder,
    ScpFrame,
    cache_aware_order,
    estimate_savings,
    extract_facts,
    merge_facts,
    render_facts,
    stable_key,
    stable_prefix_check,
)


class TestExtractFacts(unittest.TestCase):
    def test_five_kinds(self):
        t = ("路径 /data/local/tmp，标识 X9-ALPHA，数值 5000 美元，"
             "约束 延迟上限 300ms，决策 决定采用 SCP 协议")
        f = extract_facts(t)
        kinds = set(f.values())
        for k in ("路径", "标识", "数值", "约束", "决策"):
            self.assertIn(k, kinds, f"缺少 {k} 类，实际 {f}")

    def test_identifier_supports_numeric_prefix(self):
        """原文档特别提到"标识已支持数字前缀（X9-ALPHA）"。"""
        f = extract_facts("序列号 X9-ALPHA 已核对")
        self.assertIn("X9-ALPHA", f)

    def test_empty_is_safe(self):
        self.assertEqual(extract_facts(""), {})
        self.assertEqual(extract_facts(None), {})  # type: ignore[arg-type]


class TestFactTable(unittest.TestCase):
    def test_sorted_by_key(self):
        f = merge_facts({}, {"z路径": "路径", "a标识": "标识", "m数值": "数值"})
        self.assertEqual(list(f.keys()), ["a标识", "m数值", "z路径"])

    def test_capacity_40(self):
        big = {f"k{i:03d}": "数值" for i in range(80)}
        f = merge_facts({}, big)
        self.assertEqual(len(f), MAX_FACTS)

    def test_merge_preserves_old(self):
        a = merge_facts({}, {"p1": "路径"})
        b = merge_facts(a, {"p2": "标识"})
        self.assertEqual(set(b), {"p1", "p2"})

    def test_render_is_deterministic(self):
        f = {"b": "标识", "a": "路径"}
        self.assertEqual(render_facts(f), render_facts(dict(reversed(list(f.items())))))

    def test_render_empty(self):
        self.assertEqual(render_facts({}), "")


class TestStableKey(unittest.TestCase):
    def test_supports_dict_and_object(self):
        class M:
            def __init__(self, role, content):
                self.role, self.content = role, content

        d = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        o = [M("system", "s"), M("user", "u")]
        self.assertEqual(stable_key(d), stable_key(o), "dict 与对象必须得到同一个键")

    def test_only_system_and_first_user_head(self):
        """历史里后面的变动不该影响稳定键（云端缓存的只是开头那一段）。"""
        a = [{"role": "system", "content": "S"},
             {"role": "user", "content": "U" + "x" * 500},
             {"role": "assistant", "content": "A1"}]
        b = a + [{"role": "assistant", "content": "完全不同的后续内容"}]
        self.assertEqual(stable_key(a), stable_key(b))

    def test_head_chars_limit(self):
        a = [{"role": "user", "content": "A" * 300}]
        b = [{"role": "user", "content": "A" * 128 + "B" * 172}]
        self.assertEqual(stable_key(a, head_chars=128), stable_key(b, head_chars=128))


class TestStablePrefixCheck(unittest.TestCase):
    def test_same_snapshot_stable(self):
        m = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        c = stable_prefix_check(m, m)
        self.assertTrue(c.stable)
        self.assertEqual(c.changed_at, -1)

    def test_changed_gives_position(self):
        a = [{"role": "system", "content": "你是助手"}]
        b = [{"role": "system", "content": "你是另一个助手"}]
        c = stable_prefix_check(a, b)
        self.assertFalse(c.stable)
        self.assertEqual(c.changed_at, 2, "「你是」后第 3 个字符开始不同")
        self.assertEqual(c.prefix_chars, 2)

    def test_returns_prefixcheck(self):
        c = stable_prefix_check([], [])
        self.assertIsInstance(c, PrefixCheck)
        self.assertIn("changedAt", c.to_dict())


class TestCacheAwareOrder(unittest.TestCase):
    def test_system_first_user_tail(self):
        msgs = [{"role": "user", "content": "q"},
                {"role": "system", "content": "s"},
                {"role": "assistant", "content": "a"}]
        out = cache_aware_order(msgs)
        self.assertEqual([m["role"] for m in out], ["system", "assistant", "user"])

    def test_non_mutating_and_idempotent(self):
        msgs = [{"role": "user", "content": "q"}, {"role": "system", "content": "s"}]
        before = list(msgs)
        once = cache_aware_order(msgs)
        twice = cache_aware_order(once)
        self.assertEqual(msgs, before, "不能改动入参")
        self.assertEqual([m["role"] for m in once], [m["role"] for m in twice])


class TestScpBuilder(unittest.TestCase):
    def _msgs(self):
        return [{"role": "system", "content": "你是助手"},
                {"role": "user", "content": "项目代号 AURORA-7731，预算 5000 美元"},
                {"role": "assistant", "content": "好的"},
                {"role": "user", "content": "项目代号是什么？"}]

    def test_frame_has_exactly_two_messages(self):
        b = ScpBuilder()
        f = b.build(self._msgs(), task="问代号")
        self.assertEqual(len(f.messages), 2)
        self.assertEqual(f.messages[0]["role"], "system")
        self.assertEqual(f.messages[1]["role"], "user")

    def test_version_field(self):
        f = ScpBuilder().build(self._msgs(), task="t")
        self.assertEqual(f.to_payload()["scp"], SCP_VERSION)

    def test_facts_in_stable_prefix(self):
        b = ScpBuilder()
        b.observe_messages(self._msgs())
        f = b.build(self._msgs(), task="t")
        self.assertIn("AURORA-7731", f.messages[0]["content"])
        self.assertIn("## 事实表", f.messages[0]["content"])

    def test_facts_only_has_no_summary(self):
        b = ScpBuilder()
        b.observe_messages(self._msgs())
        f = b.build(self._msgs(), task="t", summary="历史要点甲乙丙", facts_only=True)
        self.assertNotIn("历史要点", f.messages[1]["content"])
        self.assertNotIn("甲乙丙", f.messages[1]["content"])

    def test_summary_mode_includes_summary_and_caps_200(self):
        b = ScpBuilder()
        f = b.build(self._msgs(), task="t", summary="甲" * 500, facts_only=False)
        self.assertIn("历史要点", f.messages[1]["content"])
        self.assertLessEqual(len(f.messages[1]["content"]), 200 + 40)

    def test_task_goes_to_delta_not_stable(self):
        b = ScpBuilder()
        f = b.build(self._msgs(), task="现在问预算")
        self.assertIn("现在问预算", f.messages[1]["content"])
        self.assertNotIn("现在问预算", f.messages[0]["content"])

    def test_task_defaults_to_last_user(self):
        b = ScpBuilder()
        f = b.build(self._msgs())          # 不传 task
        self.assertIn("项目代号是什么", f.messages[1]["content"])

    def test_tool_names_only_go_to_stable(self):
        b = ScpBuilder()
        f = b.build(self._msgs(), task="t", tool_names=["bash", "grep"])
        self.assertIn("## 可用工具", f.messages[0]["content"])
        self.assertIn("bash,grep", f.messages[0]["content"])

    def test_stable_prefix_repeatable(self):
        """同一状态重复组装 → 稳定前缀字节完全相同（缓存命中的前提）。"""
        b1, b2 = ScpBuilder(), ScpBuilder()
        for b in (b1, b2):
            b.observe_messages(self._msgs())
        f1 = b1.build(self._msgs(), task="t")
        f2 = b2.build(self._msgs(), task="t")
        self.assertEqual(f1.messages[0]["content"], f2.messages[0]["content"])
        self.assertEqual(f1.prefix_hash, f2.prefix_hash)

    def test_tools_passthrough(self):
        """协议要求 tools 原样透传进 payload。"""
        b = ScpBuilder()
        tools = [{"type": "function", "function": {"name": "bash"}}]
        f = b.build(self._msgs(), task="t", tools=tools)
        self.assertTrue(f.isinstance_frame if False else isinstance(f, ScpFrame))
        self.assertEqual(f.to_payload()["tools"], tools)

    def test_no_tools_no_key(self):
        f = ScpBuilder().build(self._msgs(), task="t")
        self.assertNotIn("tools", f.to_payload(), "没有工具时不该塞空数组")


class TestEstimateSavings(unittest.TestCase):
    def test_shared_prefix_counts(self):
        base = "## 系统\n你是助手\n## 事实表\n- A = 1\n"
        s = estimate_savings([base, base + "增量1", base + "增量2"])
        self.assertGreater(s["saved_chars"], 0)
        self.assertGreater(s["ratio"], 0.0)
        self.assertGreater(s["estimated_tokens"], 0)

    def test_no_overlap_zero(self):
        s = estimate_savings(["abc", "xyz"])
        self.assertEqual(s["saved_chars"], 0)

    def test_empty(self):
        s = estimate_savings([])
        self.assertEqual(s["total_chars"], 0)
        self.assertEqual(s["ratio"], 0.0)


if __name__ == "__main__":
    unittest.main()
