"""helix.gateway.tiles 单元测试（纯 stdlib unittest，无 pytest）。

跑法（从 /root/444）:
    python3 -m unittest helix.tests.test_gateway_tiles -v

覆盖重点（按"会真的省钱/会真的 400"的优先级）:

  * 拓扑排序：违反 TILE_ORDER_CONSTRAINTS 时必须**纠正 + 告警**，不静默出错；
    未注册瓦片名必须告警跳过而不是崩；环退回配置顺序。
  * 12 个瓦片的实际改写：每个瓦片至少一条"改了什么/没改什么"的断言。
  * `middle` 的 tool_call ↔ tool_result 配对清洗（孤儿 tool 消息、无结果 tool_calls），
    这是下游 OpenAI 兼容 API 400 的根因，两个方向都要测。
  * `facts`/`plan` 只追加到**尾部**，前缀（system + 早期消息）逐字不变 —— 前缀缓存不破。
  * `local`/`cloudsum` 注入缺失/后端返回 None/后端抛异常 → 降级 rule，绝不崩。
  * `compose`：0 本地时间上限选不到 local；前缀缓存重要时重罚 tools_off（cost 对比断言）；
    预算耗尽会跳过；返回值必满足偏序。
  * 空 messages / 空 tools / 无 system / 超长历史 —— 12 个瓦片全部不崩。
"""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from helix.gateway import tiles  # noqa: E402
from helix.gateway.config import GatewayConfig  # noqa: E402
from helix.gateway.contract import (  # noqa: E402
    PRESET_TILES,
    TILE_COSTS,
    TILE_NAMES,
    ChatRequest,
    Message,
    TileContext,
    TileCost,
)

BUILTINS = set(TILE_NAMES)


# ---------------------------------------------------------------- 测试基建


def msg(role: str, content: str = "", **kw) -> Message:
    return Message(role=role, content=content, **kw)


def req(messages=None, **kw) -> ChatRequest:
    return ChatRequest(messages=list(messages or []), **kw)


def ctx(r: ChatRequest, tiles_: list[str], target_chars: int = 1200, stats=None) -> TileContext:
    return TileContext(request=r, tiles=list(tiles_), target_chars=target_chars,
                       stats=dict(stats or {}))


def tool_msg(call_id: str, content: str = "结果") -> Message:
    return Message(role="tool", content=content, tool_call_id=call_id)


def assistant_call(call_ids: list[str], content: str = "") -> Message:
    return Message(
        role="assistant",
        content=content,
        tool_calls=[{"id": cid, "type": "function", "function": {"name": "bash", "arguments": "{}"}}
                    for cid in call_ids],
    )


def long_history(n: int = 8, chars: int = 400) -> list[Message]:
    out = [msg("system", "你是 HELIX 助手。\n\n规则 A。")]
    for i in range(n):
        out.append(msg("user", f"第 {i} 轮问题：" + "背景信息" * (chars // 4)))
        out.append(msg("assistant", f"第 {i} 轮回答：" + "结论说明" * (chars // 4)))
    out.append(msg("user", "现在请总结上面所有内容。"))
    return out


class Base(unittest.TestCase):
    """每个测试前后把注册表和注入后端恢复到干净状态。"""

    def setUp(self) -> None:
        tiles.reset_registry()
        tiles.configure()

    def tearDown(self) -> None:
        tiles.reset_registry()
        tiles.configure()


# ---------------------------------------------------------------- 注册表


class TestRegistry(Base):
    def test_available_contains_12_builtins(self):
        self.assertEqual(list(tiles.available()), list(TILE_NAMES))
        self.assertEqual(len(tiles.available()), 12)

    def test_register_and_unregister(self):
        def custom(r, c):
            c.stats["custom_ran"] = True
            return r

        tiles.register("dedupe", custom)
        self.assertIn("dedupe", tiles.available())
        self.assertIsNotNone(tiles.get_tile("dedupe"))
        r = req([msg("user", "hi")])
        c = ctx(r, ["dedupe"])
        tiles.run_pipeline(r, c)
        self.assertTrue(c.stats.get("custom_ran"))
        self.assertTrue(tiles.unregister("dedupe"))
        self.assertNotIn("dedupe", tiles.available())
        self.assertFalse(tiles.unregister("dedupe"))

    def test_register_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            tiles.register("", lambda r, c: r)
        with self.assertRaises(TypeError):
            tiles.register("x", 42)  # 不可调用

    def test_register_accepts_tile_object(self):
        class MyTile:
            name = "mytile"

            def apply(self, r, c):
                c.stats["obj_tile"] = True
                return r

        tiles.register("mytile", MyTile())
        r = req([msg("user", "hi")])
        c = ctx(r, ["mytile"])
        tiles.run_pipeline(r, c)
        self.assertTrue(c.stats.get("obj_tile"))

    def test_cost_lookup(self):
        c = tiles.cost("tools_off")
        self.assertIsInstance(c, TileCost)
        self.assertTrue(c.breaks_prefix_cache)
        self.assertEqual(c.saves_tokens, 371)
        self.assertIsNone(tiles.cost("no-such-tile"))
        self.assertEqual(set(TILE_COSTS), set(TILE_NAMES))

    def test_unregistered_tile_is_skipped_with_warning(self):
        r = req([msg("user", "hi")])
        c = ctx(r, ["nope", "prefix"])
        out = tiles.run_pipeline(r, c)
        self.assertEqual(c.stats["pipeline"]["tiles"], ["prefix"])
        self.assertTrue(any("nope" in w for w in c.stats["pipeline"]["warnings"]))
        self.assertEqual(out.to_dict(), r.to_dict())


# ---------------------------------------------------------------- 拓扑排序


class TestOrdering(Base):
    def test_valid_order_untouched(self):
        order, warns = tiles.ordered(["prefix", "cache", "tools", "middle"])
        self.assertEqual(order, ["prefix", "cache", "tools", "middle"])
        self.assertEqual(warns, [])

    def test_violation_corrected_and_warned(self):
        order, warns = tiles.ordered(["middle", "tools"])
        self.assertEqual(order, ["tools", "middle"])
        self.assertEqual(len(warns), 1)
        self.assertIn("tools→middle", warns[0])
        self.assertIn("纠正", warns[0])

    def test_preset_frugal_and_lean_are_corrected(self):
        order, warns = tiles.ordered(list(PRESET_TILES["frugal"]))
        self.assertLess(order.index("tools"), order.index("middle"))
        self.assertTrue(warns)
        order2, warns2 = tiles.ordered(list(PRESET_TILES["lean"]))
        self.assertLess(order2.index("shrink_tools"), order2.index("tools"))
        self.assertLess(order2.index("shrink_sys"), order2.index("middle"))
        self.assertEqual(len(warns2), 2)

    def test_preset_helper(self):
        order, warns = tiles.preset("compress")
        self.assertEqual(order, ["prefix", "cache", "middle", "rule"])
        self.assertEqual(warns, [])
        order2, warns2 = tiles.preset("chat")
        self.assertIn("tools_off", order2)
        self.assertEqual(warns2, [])
        order3, warns3 = tiles.preset("no-such-mode")
        self.assertEqual(order3, ["prefix", "cache"])
        self.assertTrue(warns3)

    def test_unknown_and_duplicate(self):
        order, warns = tiles.ordered(["prefix", "prefix", "bogus", "cache", "prefix"])
        self.assertEqual(order, ["prefix", "cache"])
        msgs = " ".join(warns)
        self.assertIn("bogus", msgs)
        self.assertIn("重复", msgs)

    def test_cycle_falls_back_to_config_order(self):
        def a(r, c):
            return r

        def b(r, c):
            return r

        tiles.register("a", a)
        tiles.register("b", b)
        with mock.patch.object(tiles, "TILE_ORDER_CONSTRAINTS", (("a", "b"), ("b", "a"))):
            order, warns = tiles.ordered(["b", "a"])
        self.assertEqual(order, ["b", "a"])
        self.assertTrue(any("环" in w for w in warns))

    def test_empty(self):
        self.assertEqual(tiles.ordered([]), ([], []))
        self.assertEqual(tiles.ordered(None), ([], []))


# ---------------------------------------------------------------- 标记瓦片


class TestMarkers(Base):
    def test_prefix_marks_only(self):
        r = req([msg("system", "稳定的系统提示"), msg("user", "hi")])
        before = copy.deepcopy(r.to_dict())
        out = tiles.run_pipeline(r, ctx(r, ["prefix"]))
        self.assertEqual(out.to_dict(), before)                 # 不改请求
        self.assertEqual(out.to_dict(), r.to_dict())
        self.assertEqual(r.to_dict(), before)                   # 也不改原对象
        self.assertEqual(out.messages, r.messages)

    def test_prefix_sig_stable_and_sensitive(self):
        c1 = ctx(req([msg("system", "A"), msg("user", "x")]), ["prefix"])
        c2 = ctx(req([msg("system", "A"), msg("user", "y")]), ["prefix"])
        c3 = ctx(req([msg("system", "B"), msg("user", "x")]), ["prefix"])
        for c, r in ((c1, c1.request), (c2, c2.request), (c3, c3.request)):
            tiles.run_pipeline(r, c)
        self.assertEqual(c1.stats["prefix_sig"], c2.stats["prefix_sig"])
        self.assertNotEqual(c1.stats["prefix_sig"], c3.stats["prefix_sig"])
        self.assertTrue(c1.stats["prefix_ok"])
        self.assertGreater(c1.stats["prefix_tokens"], 0)

    def test_cache_key_stable_and_sensitive(self):
        r1 = req([msg("user", "同一句")], model="m")
        r2 = req([msg("user", "同一句")], model="m")
        r3 = req([msg("user", "另一句")], model="m")
        self.assertEqual(tiles.cache_key(r1), tiles.cache_key(r2))
        self.assertNotEqual(tiles.cache_key(r1), tiles.cache_key(r3))

    def test_cache_marks_only(self):
        r = req([msg("user", "hi")], cache=True)
        c = ctx(r, ["cache"])
        out = tiles.run_pipeline(r, c)
        self.assertEqual(out.to_dict(), r.to_dict())
        self.assertTrue(c.stats["cache_requested"])
        self.assertEqual(c.stats["cache_key"], tiles.cache_key(r))

    def test_no_system_message_prefix_ok_false(self):
        r = req([msg("user", "hi")])
        c = ctx(r, ["prefix"])
        tiles.run_pipeline(r, c)
        self.assertFalse(c.stats["prefix_ok"])


# ---------------------------------------------------------------- tools


class TestToolsTile(Base):
    def _mk(self, contents):
        msgs = [msg("system", "sys"), msg("user", "查一下")]
        for i, content in enumerate(contents):
            msgs.append(assistant_call([f"c{i}"]))
            msgs.append(tool_msg(f"c{i}", content))
        return req(msgs)

    def test_keep_last_two_and_truncate_others(self):
        r = self._mk(["A" * 900, "B" * 900, "C" * 900, "D" * 900])
        out = tiles.run_pipeline(r, ctx(r, ["tools"]))
        tools_msgs = [m for m in out.messages if m.role == "tool"]
        self.assertEqual([m.content for m in tools_msgs[:2]],
                         ["A" * 800 + tiles.TOOL_TRUNC_MARKER,
                          "B" * 800 + tiles.TOOL_TRUNC_MARKER])
        self.assertEqual(tools_msgs[2].content, "C" * 900)   # 最近两条不动
        self.assertEqual(tools_msgs[3].content, "D" * 900)

    def test_short_outputs_untouched(self):
        r = self._mk(["短", "短2", "短3", "短4"])
        out = tiles.run_pipeline(r, ctx(r, ["tools"]))
        self.assertEqual(out.to_dict(), r.to_dict())

    def test_no_tool_messages(self):
        r = req([msg("user", "hi")])
        out = tiles.run_pipeline(r, ctx(r, ["tools"]))
        self.assertEqual(out.to_dict(), r.to_dict())

    def test_exactly_two_tool_outputs_untouched(self):
        r = self._mk(["A" * 900, "B" * 900])
        out = tiles.run_pipeline(r, ctx(r, ["tools"]))
        self.assertEqual(out.to_dict(), r.to_dict())


# ---------------------------------------------------------------- tools_off


class TestToolsOffTile(Base):
    TOOLS = [{"type": "function", "function": {"name": "bash", "parameters": {"type": "object"}}}]

    def test_question_strips_tools(self):
        r = req([msg("system", "sys"), msg("user", "什么是前缀缓存？")], tools=self.TOOLS)
        c = ctx(r, ["tools_off"])
        out = tiles.run_pipeline(r, c)
        self.assertEqual(out.tools, [])
        self.assertTrue(c.stats["tools_dropped"])
        self.assertEqual(len(out.messages), 2)          # 消息不动

    def test_action_keeps_tools(self):
        r = req([msg("user", "帮我运行 python 脚本并跑测试")], tools=self.TOOLS)
        c = ctx(r, ["tools_off"])
        out = tiles.run_pipeline(r, c)
        self.assertEqual(len(out.tools), 1)
        self.assertFalse(c.stats.get("tools_dropped", False))

    def test_long_user_input_keeps_tools(self):
        r = req([msg("user", "x" * 700)], tools=self.TOOLS)
        out = tiles.run_pipeline(r, ctx(r, ["tools_off"]))
        self.assertEqual(len(out.tools), 1)

    def test_no_user_message_keeps_tools(self):
        r = req([msg("system", "sys")], tools=self.TOOLS)
        out = tiles.run_pipeline(r, ctx(r, ["tools_off"]))
        self.assertEqual(len(out.tools), 1)

    def test_without_tools_noop(self):
        r = req([msg("user", "什么是缓存？")])
        out = tiles.run_pipeline(r, ctx(r, ["tools_off"]))
        self.assertEqual(out.to_dict(), r.to_dict())

    def test_looks_like_action_helper(self):
        self.assertFalse(tiles.looks_like_action(req([msg("user", "解释一下这段算法")])))
        self.assertTrue(tiles.looks_like_action(req([msg("user", "git status 报错了")])))
        self.assertTrue(tiles.looks_like_action(req([msg("user", "帮我 build 一下")])))
        self.assertFalse(tiles.looks_like_action(req([msg("user", "随便聊聊")])))
        self.assertTrue(tiles.looks_like_action(req([msg("user", "x" * 700)])))
        self.assertTrue(tiles.looks_like_action(req([msg("system", "只有系统提示")])))


# ---------------------------------------------------------------- middle


class TestMiddleTile(Base):
    def test_structure_and_recent_window(self):
        r = req([msg("system", "S")] + [msg("user", f"u{i}" + "内容" * 100) for i in range(6)])
        out = tiles.run_pipeline(r, ctx(r, ["middle"], target_chars=200))
        self.assertEqual(out.messages[0].role, "system")
        self.assertEqual(out.messages[0].content, "S")
        self.assertTrue(out.messages[1].content.startswith(tiles.MIDDLE_HEADER))
        self.assertEqual([m.content for m in out.messages[2:]],
                         [f"u{i}" + "内容" * 100 for i in (3, 4, 5)])

    def test_short_history_is_not_rebuilt(self):
        r = req([msg("system", "S"), msg("user", "a"), msg("assistant", "b"), msg("user", "c")])
        out = tiles.run_pipeline(r, ctx(r, ["middle"]))
        self.assertEqual(out.to_dict(), r.to_dict())

    def test_empty_messages(self):
        r = req([])
        out = tiles.run_pipeline(r, ctx(r, ["middle"]))
        self.assertEqual(out.messages, [])

    def test_orphan_tool_result_dropped(self):
        # assistant(tool_call c9) 落在中间段被压掉，它的 tool 结果留在最近 3 条里 → 孤儿，必须丢
        msgs = [
            msg("system", "S"),
            msg("user", "q1"),
            assistant_call(["c1"]),
            tool_msg("c1", "结果1" + "细节" * 200),
            msg("user", "q2"),
            assistant_call(["c2"]),
            msg("user", "q3"),
            tool_msg("c2", "结果2"),
            msg("user", "q4"),
            msg("assistant", "答"),
        ]
        r = req(msgs)
        out = tiles.run_pipeline(r, ctx(r, ["middle"]))
        # 中间压缩后最近 3 条 = [tool c2, user q4, assistant 答]，
        # 而 assistant(c2) 在中间段被替换 → c2 变成孤儿 → 必须删掉
        self.assertNotIn("c2", [m.tool_call_id for m in out.messages if m.role == "tool"])
        for m in out.messages:
            if m.role == "tool":
                self.assertIn(m.tool_call_id, {"c1", "c2"})

    def test_tool_calls_without_result_are_stripped(self):
        # assistant 的 tool_call c7 在最近 3 条内，但它的结果在中间段 → 必须剥 tool_calls
        msgs = [
            msg("system", "S"),
            msg("user", "q1"),
            tool_msg("c7", "结果7"),
            msg("user", "q2"),
            msg("user", "q3"),
            assistant_call(["c7"], content="我要查一下"),
            msg("user", "q4"),
            msg("user", "q5"),
        ]
        r = req(msgs)
        out = tiles.run_pipeline(r, ctx(r, ["middle"]))
        kept_calls = [m for m in out.messages if m.tool_calls]
        self.assertEqual(kept_calls, [])
        stripped = [m for m in out.messages if m.content == "我要查一下"]
        self.assertTrue(stripped, "assistant 的 content 必须保留")
        # 配对清洗后不允许出现"有 tool_calls 但没有结果"的消息
        call_ids = {tc["id"] for m in out.messages for tc in m.tool_calls}
        result_ids = {m.tool_call_id for m in out.messages if m.role == "tool"}
        self.assertTrue(call_ids <= result_ids)
        self.assertTrue(result_ids <= call_ids)

    def test_valid_pairs_survive(self):
        msgs = [
            msg("system", "S"),
            msg("user", "q1"),
            msg("user", "q2"),
            msg("user", "q3"),
            msg("user", "q4"),
            assistant_call(["ok"]),
            tool_msg("ok", "结果"),
        ]
        r = req(msgs)
        out = tiles.run_pipeline(r, ctx(r, ["middle"]))
        self.assertEqual([m.tool_call_id for m in out.messages if m.role == "tool"], ["ok"])
        self.assertEqual(len([m for m in out.messages if m.tool_calls]), 1)

    def test_stats_recorded(self):
        r = req([msg("system", "S")] + [msg("user", f"u{i}" + "很长" * 200) for i in range(6)])
        c = ctx(r, ["middle"], target_chars=200)
        tiles.run_pipeline(r, c)
        self.assertTrue(c.stats["middle_done"])
        self.assertIn(c.stats["middle_method"], ("rule", "passthrough"))
        self.assertLess(c.stats["middle_chars"], sum(len(m.content) for m in r.messages))


# ---------------------------------------------------------------- facts / plan


class TestFactsTile(Base):
    def test_extract_five_categories(self):
        text = (
            "配置在 /root/444/helix/config.py，任务编号 TASK-12 已完成。"
            "内存上限 8 GB，延迟要求 200 ms。"
            "预算不能超过 3000 美元。"
            "结论：决定采用本地压缩方案。"
        )
        facts = tiles.extract_facts(text)
        self.assertIsInstance(facts, tiles.OrderedDict)
        kinds = set(facts.values())
        self.assertEqual(kinds, {"路径", "标识", "数值", "约束", "决策"})
        self.assertIn("/root/444/helix/config.py", facts)
        self.assertEqual(facts["/root/444/helix/config.py"], "路径")
        self.assertEqual(facts["TASK-12"], "标识")
        self.assertEqual(facts["8 GB"], "数值")
        self.assertEqual(facts["200 ms"], "数值")
        self.assertTrue(any(k.startswith("预算") and v == "约束" for k, v in facts.items()))
        # 决策词从"结论"或"决定"起都算（参考实现的正则从最早出现的词开始匹配）
        self.assertTrue(any(v == "决策" and ("决定" in k or "结论" in k)
                            for k, v in facts.items()))

    def test_identifier_after_chinese(self):
        # Python 的 \b 是 Unicode 感知的，中文紧邻会吃掉边界 —— 这里必须照样抽出来
        facts = tiles.extract_facts("标识ABC-1234在这里")
        self.assertIn("ABC-1234", facts)

    def test_empty_and_garbage(self):
        self.assertEqual(list(tiles.extract_facts("")), [])
        self.assertEqual(list(tiles.extract_facts(None)), [])
        self.assertEqual(list(tiles.extract_facts("哈哈")), [])

    def test_appends_at_tail_and_preserves_prefix(self):
        head = [msg("system", "S"), msg("user", "任务在 /root/444 下，上限 512 MB")]
        r = req(head + [msg("assistant", "收到")])
        out = tiles.run_pipeline(r, ctx(r, ["facts"]))
        self.assertEqual(len(out.messages), len(r.messages) + 1)
        self.assertEqual([m.to_dict() for m in out.messages[: len(r.messages)]],
                         [m.to_dict() for m in r.messages])       # 前缀逐字不变
        last = out.messages[-1]
        self.assertEqual(last.role, "user")
        self.assertIn("## 事实表", last.content)
        self.assertIn("/root/444", last.content)
        self.assertIn("512 MB", last.content)

    def test_no_facts_noop(self):
        r = req([msg("user", "你好")])
        out = tiles.run_pipeline(r, ctx(r, ["facts"]))
        self.assertEqual(out.to_dict(), r.to_dict())

    def test_fact_limit(self):
        text = " ".join(f"/p{i}/file.py" for i in range(40))
        r = req([msg("user", text)])
        out = tiles.run_pipeline(r, ctx(r, ["facts"]))
        lines = [ln for ln in out.messages[-1].content.split("\n") if ln.startswith("- ")]
        self.assertEqual(len(lines), tiles.FACT_LIMIT)


class TestPlanTile(Base):
    def test_appends_at_tail(self):
        r = req([msg("system", "S"), msg("user", "hi")])
        c = ctx(r, ["plan"], stats={"plan": "1. 跑测试\n2. 交报告"})
        out = tiles.run_pipeline(r, c)
        self.assertEqual(out.messages[:2], r.messages)
        self.assertEqual(out.messages[-1].content, "## 共享计划\n1. 跑测试\n2. 交报告")

    def test_shared_plan_alias(self):
        r = req([msg("user", "hi")])
        out = tiles.run_pipeline(r, ctx(r, ["plan"], stats={"shared_plan": "只做一件事"}))
        self.assertIn("只做一件事", out.messages[-1].content)

    def test_blank_plan_noop(self):
        r = req([msg("user", "hi")])
        for value in ("", "   ", None):
            out = tiles.run_pipeline(r, ctx(r, ["plan"], stats={"plan": value}))
            self.assertEqual(out.to_dict(), r.to_dict())


# ---------------------------------------------------------------- rule / local / cloudsum


class TestRuleTile(Base):
    def test_compresses_long_history(self):
        r = req(long_history(6, 400))
        out = tiles.run_pipeline(r, ctx(r, ["rule"], target_chars=400))
        self.assertEqual(out.messages[0].role, "system")
        self.assertEqual(out.messages[0].content, "你是 HELIX 助手。\n\n规则 A。")
        self.assertTrue(out.messages[1].content.startswith(tiles.MIDDLE_HEADER))
        self.assertLess(out.total_chars, r.total_chars)
        self.assertEqual(out.messages[-1].content, "现在请总结上面所有内容。")
        self.assertLessEqual(len(out.messages), 1 + 1 + tiles.KEEP_RECENT)

    def test_short_history_untouched(self):
        r = req([msg("user", "a" * 10), msg("assistant", "b"), msg("user", "c")])
        out = tiles.run_pipeline(r, ctx(r, ["rule"]))
        self.assertEqual(out.to_dict(), r.to_dict())

    def test_rule_summary_text_is_deterministic(self):
        text = "。".join(f"第{i}句：这是关于预算和限制的说明" for i in range(40))
        a = tiles._rule_summary_text(text, 100)
        b = tiles._rule_summary_text(text, 100)
        self.assertEqual(a, b)
        self.assertTrue(a)

    def test_empty_text(self):
        self.assertEqual(tiles._rule_summary_text("", 100), "")
        self.assertEqual(tiles._rule_summary_text("太短", 100), "太短")


class TestInjectedCompressors(Base):
    def _long_req(self) -> ChatRequest:
        # 10 条 × ~600 字 → 中间段 ~4200 字，超过 local 单块 4000 字，会分两块
        return req([msg("system", "S")] +
                   [msg("user", f"u{i}：" + "细节" * 300) for i in range(10)])

    def test_local_callback_used(self):
        calls: list[tuple[int, int]] = []

        def local_compress(text: str, target: int) -> str:
            calls.append((len(text), target))
            return "LOCAL-SUMMARY"

        tiles.configure(local_compress=local_compress)
        r = self._long_req()
        # local 瓦片必须在流水线里，middle 的 auto 才会选本地后端
        c = ctx(r, ["middle", "local"], target_chars=1200)
        out = tiles.run_pipeline(r, c)
        self.assertEqual(c.stats["middle_method"], "local")
        self.assertTrue(calls)
        self.assertIn("LOCAL-SUMMARY", out.messages[1].content)

    def test_cloudsum_callback_used(self):
        seen = []

        def cloud(text: str, target: int) -> str:
            seen.append(len(text))
            return "CLOUD-SUMMARY"

        tiles.configure(cloud_compress=cloud)
        r = self._long_req()
        c = ctx(r, ["cloudsum"])
        out = tiles.run_pipeline(r, c)
        self.assertEqual(c.stats["middle_method"], "cloudsum")
        self.assertTrue(seen)
        self.assertIn("CLOUD-SUMMARY", out.messages[1].content)

    def test_local_preferred_over_cloud_when_both_injected(self):
        tiles.configure(local_compress=lambda t, n: "L", cloud_compress=lambda t, n: "C")
        r = self._long_req()
        c = ctx(r, ["middle", "local", "cloudsum"], target_chars=1200)
        out = tiles.run_pipeline(r, c)
        self.assertEqual(c.stats["middle_method"], "local")
        self.assertIn("L", out.messages[1].content)

    def test_long_text_is_chunked(self):
        calls = []

        def local_compress(text: str, target: int) -> str:
            calls.append(len(text))
            return f"块{len(calls)}"

        tiles.configure(local_compress=local_compress)
        r = self._long_req()
        out = tiles.run_pipeline(r, ctx(r, ["local"]))
        self.assertGreater(len(calls), 1)
        self.assertTrue(all(n <= tiles.LOCAL_CHUNK_CHARS for n in calls))
        self.assertIn("块1", out.messages[1].content)

    def test_missing_injection_degrades_to_rule(self):
        r = self._long_req()
        for tile in ("local", "cloudsum"):
            c = ctx(r, [tile])
            out = tiles.run_pipeline(r, c)
            self.assertEqual(c.stats["middle_method"], "rule", tile)
            self.assertTrue(out.messages[1].content.startswith(tiles.MIDDLE_HEADER))
            self.assertLess(out.total_chars, r.total_chars)
            notes = " ".join(c.stats["tile_notes"])
            self.assertIn("降级 rule", notes)

    def test_callback_returning_none_degrades_to_rule(self):
        tiles.configure(local_compress=lambda t, n: None)
        r = self._long_req()
        c = ctx(r, ["middle"])
        out = tiles.run_pipeline(r, c)
        self.assertEqual(c.stats["middle_method"], "rule")
        self.assertLess(out.total_chars, r.total_chars)

    def test_callback_raising_degrades_to_rule(self):
        def boom(text: str, target: int) -> str:
            raise RuntimeError("模型挂了")

        tiles.configure(local_compress=boom)
        r = self._long_req()
        c = ctx(r, ["middle"])
        out = tiles.run_pipeline(r, c)
        self.assertEqual(c.stats["middle_method"], "rule")
        self.assertEqual(c.stats["pipeline"]["errors"], {})
        self.assertLess(out.total_chars, r.total_chars)

    def test_no_double_compression(self):
        tiles.configure(local_compress=lambda t, n: "L")
        r = self._long_req()
        c = ctx(r, ["middle", "rule", "local", "cloudsum"])
        out = tiles.run_pipeline(r, c)
        # 只有一条 [历史摘要]，后面的压缩瓦片都跳过
        summaries = [m for m in out.messages if m.content.startswith(tiles.MIDDLE_HEADER)]
        self.assertEqual(len(summaries), 1)
        self.assertIn("L", summaries[0].content)


# ---------------------------------------------------------------- shrink_tools / shrink_sys


class TestShrinkToolsTile(Base):
    def _tools(self):
        return [{
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "读取文件内容。" * 30,
                "parameters": {
                    "type": "object",
                    "description": "参数对象描述",
                    "properties": {
                        "path": {"type": "string", "description": "文件路径说明"},
                        "opts": {
                            "type": "object",
                            "description": "选项",
                            "properties": {"deep": {"type": "boolean", "description": "是否深读"}},
                        },
                        "list": {"type": "array", "description": "数组", "items": {
                            "type": "string", "description": "元素说明"}},
                    },
                    "required": ["path"],
                },
            },
        }]

    def test_description_truncated_and_params_stripped(self):
        tools = self._tools()
        r = req([msg("user", "hi")], tools=tools)
        before = copy.deepcopy(tools)
        out = tiles.run_pipeline(r, ctx(r, ["shrink_tools"]))
        fn = out.tools[0]["function"]
        self.assertLessEqual(len(fn["description"]), tiles.SHRINK_DESC_CHARS + 1)
        self.assertTrue(fn["description"].endswith("…"))
        params = fn["parameters"]
        self.assertNotIn("description", params)
        self.assertEqual(params["required"], ["path"])
        self.assertEqual(params["properties"]["path"]["type"], "string")
        self.assertNotIn("description", params["properties"]["path"])
        self.assertNotIn("description", params["properties"]["opts"])
        self.assertNotIn("description", params["properties"]["opts"]["properties"]["deep"])
        self.assertNotIn("description", params["properties"]["list"]["items"])
        self.assertEqual(tools, before, "不能改到调用方的 tools 对象")

    def test_short_tools_untouched(self):
        tools = [{"type": "function", "function": {"name": "x", "description": "短"}}]
        r = req([msg("user", "hi")], tools=copy.deepcopy(tools))
        out = tiles.run_pipeline(r, ctx(r, ["shrink_tools"]))
        self.assertEqual(out.tools, tools)

    def test_no_tools(self):
        r = req([msg("user", "hi")])
        out = tiles.run_pipeline(r, ctx(r, ["shrink_tools"]))
        self.assertEqual(out.to_dict(), r.to_dict())


class TestShrinkSysTile(Base):
    def test_normalizes_system_only(self):
        r = req([
            msg("system", "  规则A  \n\n规则A\n规则B  \n   \n规则B"),
            msg("user", "  用户消息不动  "),
        ])
        out = tiles.run_pipeline(r, ctx(r, ["shrink_sys"]))
        self.assertEqual(out.messages[0].content, "规则A\n规则B")
        self.assertEqual(out.messages[1].content, "  用户消息不动  ")

    def test_clean_system_noop(self):
        r = req([msg("system", "A\nB"), msg("user", "hi")])
        out = tiles.run_pipeline(r, ctx(r, ["shrink_sys"]))
        self.assertEqual(out.to_dict(), r.to_dict())

    def test_empty_system(self):
        r = req([msg("system", ""), msg("user", "hi")])
        out = tiles.run_pipeline(r, ctx(r, ["shrink_sys"]))
        self.assertEqual(out.messages[0].content, "")


# ---------------------------------------------------------------- compose


class TestEffectiveCost(Base):
    def test_tools_off_is_expensive_with_prefix_cache(self):
        expensive = tiles.effective_cost("tools_off", prefix_tokens=400, cache_weight=1.0)
        cheap = tiles.effective_cost("tools", prefix_tokens=400, cache_weight=1.0)
        self.assertIsNotNone(expensive)
        self.assertIsNotNone(cheap)
        self.assertGreater(expensive, 0)                 # 赔得比省得多
        self.assertLess(cheap, 0)                        # 净省
        self.assertGreater(expensive - cheap, 300)
        # 711 = 731(破缓存) + 45(风险) − 371(账面省)
        self.assertAlmostEqual(expensive, 405.0, places=6)

    def test_without_cache_penalty_tools_off_is_cheap(self):
        eff = tiles.effective_cost("tools_off", prefix_tokens=400, cache_weight=0.0)
        self.assertLess(eff, 0)

    def test_no_prefix_no_penalty(self):
        eff = tiles.effective_cost("tools_off", prefix_tokens=0, cache_weight=1.0)
        self.assertLess(eff, 0)

    def test_unknown_tile_cost_is_none(self):
        self.assertIsNone(tiles.effective_cost("no-such-tile"))


class TestCompose(Base):
    def _req(self, with_system=True):
        msgs = [msg("system", "你是 HELIX 助手。" + "规则。" * 60)] if with_system else []
        msgs += long_history(4, 200)[1:]
        return req(msgs)

    def test_zero_local_seconds_never_selects_local(self):
        picked, reasons = tiles.compose(self._req(), GatewayConfig(), max_local_seconds=0.0)
        self.assertNotIn("local", picked)
        self.assertTrue(any("跳过 local" in r for r in reasons))
        self.assertTrue(any("本地耗时" in r for r in reasons))

    def test_local_selectable_with_time_budget(self):
        picked, _reasons = tiles.compose(self._req(), GatewayConfig(), max_local_seconds=60.0)
        self.assertIn("local", picked)

    def test_tools_off_not_selected_when_cache_matters(self):
        picked, reasons = tiles.compose(self._req(), GatewayConfig())
        self.assertNotIn("tools_off", picked)
        self.assertIn("tools", picked)
        self.assertTrue(any("跳过 tools_off" in r for r in reasons))
        # 直接用代价对比断言：tools_off 比 tools 贵 690 token
        off = tiles.effective_cost("tools_off", prefix_tokens=200, cache_weight=1.0)
        on = tiles.effective_cost("tools", prefix_tokens=200, cache_weight=1.0)
        self.assertGreater(off - on, 500)

    def test_tools_off_selected_when_cache_disabled(self):
        cfg = GatewayConfig(cache_enabled=False)
        picked, _reasons = tiles.compose(self._req(), cfg)
        self.assertIn("tools_off", picked)
        self.assertNotIn("prefix", picked)      # 缓存关掉就不要前缀标记瓦片

    def test_tools_off_selected_when_no_stable_prefix(self):
        picked, _reasons = tiles.compose(self._req(with_system=False), GatewayConfig())
        self.assertIn("tools_off", picked)

    def test_budget_limits_selection(self):
        tight, tight_reasons = tiles.compose(self._req(), GatewayConfig(), budget_tokens=60)
        loose, _ = tiles.compose(self._req(), GatewayConfig())
        self.assertLess(len(tight), len(loose))
        self.assertNotIn("middle", tight)          # 900 字摘要的代价 > 60 预算
        self.assertIn("middle", loose)
        self.assertTrue(any("预算剩余" in r for r in tight_reasons))

    def test_output_satisfies_partial_order(self):
        picked, _ = tiles.compose(self._req(), GatewayConfig(), max_local_seconds=60.0)
        check, warnings = tiles.ordered(picked)
        self.assertEqual(check, picked)
        self.assertEqual(warnings, [])
        if "tools" in picked and "middle" in picked:
            self.assertLess(picked.index("tools"), picked.index("middle"))

    def test_cfg_budget_is_used_when_arg_missing(self):
        cfg = GatewayConfig(budget_tokens=60)
        picked, reasons = tiles.compose(self._req(), cfg)
        self.assertTrue(any("预算剩余" in r for r in reasons))
        self.assertNotIn("middle", picked)

    def test_unknown_cost_tile_not_auto_selected(self):
        tiles.register("mystery", lambda r, c: r)
        picked, reasons = tiles.compose(self._req(), GatewayConfig())
        self.assertNotIn("mystery", picked)
        self.assertTrue(any("mystery" in r and "代价画像" in r for r in reasons))

    def test_reasons_end_with_final_tiles(self):
        picked, reasons = tiles.compose(self._req(), GatewayConfig())
        self.assertTrue(reasons)
        self.assertEqual(reasons[-1], "最终瓦片：" + ",".join(picked) if picked
                         else "最终瓦片：（空）")

    def test_middle_runs_before_compressors(self):
        """compose 出来的顺序里 middle 必须在 rule/local/cloudsum 之前，
        否则规则压缩抢先，本地后端永远轮不上。"""
        tiles.configure(local_compress=lambda t, n: "L")
        picked, _ = tiles.compose(self._req(), GatewayConfig(), max_local_seconds=60.0)
        self.assertIn("middle", picked)
        self.assertIn("local", picked)
        self.assertLess(picked.index("middle"), picked.index("rule"))
        self.assertLess(picked.index("middle"), picked.index("local"))
        self.assertLess(picked.index("middle"), picked.index("cloudsum"))
        r = self._req()
        c = ctx(r, picked)
        out = tiles.run_pipeline(r, c)
        self.assertEqual(c.stats["middle_method"], "local")
        self.assertIn("L", out.messages[1].content)

    def test_empty_request_does_not_crash(self):
        picked, _reasons = tiles.compose(req([]), GatewayConfig())
        self.assertIn("prefix", picked)
        self.assertIn("cache", picked)

    def test_compose_ignores_session_length(self):
        """auto 是代价优化，不是"按会话长度查表"：短会话和长会话选出同一组。"""
        short = req([msg("system", "你是助手。" + "规则。" * 60), msg("user", "短问题")])
        long_ = self._req()
        a, _ = tiles.compose(short, GatewayConfig())
        b, _ = tiles.compose(long_, GatewayConfig())
        self.assertEqual(a, b)
        self.assertTrue({"prefix", "cache"} <= set(a))


# ---------------------------------------------------------------- 流水线


class TestPipeline(Base):
    def test_order_is_corrected_in_pipeline(self):
        r = req([msg("system", "S")] + [msg("user", f"u{i}" + "内容" * 200) for i in range(6)])
        c = ctx(r, ["middle", "tools", "facts"])
        tiles.run_pipeline(r, c)
        got = c.stats["pipeline"]["tiles"]
        self.assertLess(got.index("tools"), got.index("middle"))
        self.assertLess(got.index("middle"), got.index("facts"))
        self.assertTrue(c.stats["pipeline"]["warnings"])

    def test_tile_exception_is_isolated(self):
        def boom(r, c):
            raise RuntimeError("瓦片炸了")

        tiles.register("boom", boom)
        r = req([msg("user", "hi")])
        c = ctx(r, ["prefix", "boom", "cache"])
        out = tiles.run_pipeline(r, c)
        self.assertEqual(c.stats["pipeline"]["errors"]["boom"], "RuntimeError: 瓦片炸了")
        self.assertEqual(c.stats["pipeline"]["applied"], ["prefix", "cache"])
        self.assertEqual(out.to_dict(), r.to_dict())

    def test_ctx_request_is_updated(self):
        r = req([msg("user", "任务在 /root/444，上限 8 GB")])
        c = ctx(r, ["facts"])
        out = tiles.run_pipeline(r, c)
        self.assertIs(c.request, out)

    def test_pipeline_report_shape(self):
        r = req([msg("system", "S"), msg("user", "hi")])
        c = ctx(r, ["prefix", "cache"])
        out = tiles.run_pipeline(r, c)
        report = c.stats["pipeline"]
        for key in ("tiles", "applied", "warnings", "errors", "notes",
                    "chars_before", "chars_after", "saved_chars", "ms"):
            self.assertIn(key, report)
        self.assertEqual(report["chars_before"], r.total_chars)
        self.assertEqual(report["chars_after"], out.total_chars)
        self.assertIsInstance(report["ms"], float)

    def test_empty_request_all_tiles(self):
        r = req([])
        c = ctx(r, list(TILE_NAMES))
        out = tiles.run_pipeline(r, c)
        self.assertEqual(c.stats["pipeline"]["errors"], {})
        self.assertEqual(out.messages, [])


class TestEveryTileEmptyRequest(Base):
    def test_no_tile_crashes_on_empty_request(self):
        for name in tiles.available():
            r = req([])
            c = ctx(r, [name])
            out = tiles.run_pipeline(r, c)
            self.assertEqual(out.messages, [], name)
            self.assertEqual(c.stats["pipeline"]["errors"], {}, name)

    def test_no_tile_crashes_on_weird_input(self):
        weird = req([msg("", ""), msg("tool", ""), msg("user", "仅有文字")])
        for name in tiles.available():
            c = ctx(weird, [name])
            out = tiles.run_pipeline(weird, c)
            self.assertEqual(c.stats["pipeline"]["errors"], {}, name)
            self.assertIsInstance(out, ChatRequest)

    def test_all_tiles_together_on_long_session(self):
        r = req(long_history(8, 300), tools=[{
            "type": "function",
            "function": {"name": "bash", "description": "跑命令" * 40,
                         "parameters": {"type": "object",
                                        "properties": {"cmd": {"type": "string",
                                                               "description": "命令"}},
                                        "required": ["cmd"]}}}])
        # 事实富集的 system 提示：facts 瓦片要能真抽到东西
        r.messages[0] = msg("system", "你是 HELIX 助手。\n\n规则 A。项目在 /root/444，内存上限 8 GB。")
        tiles.configure(local_compress=lambda t, n: "本地摘要",
                        cloud_compress=lambda t, n: "云端摘要")
        c = ctx(r, list(TILE_NAMES), stats={"plan": "1. 压缩\n2. 交给云端"})
        out = tiles.run_pipeline(r, c)
        self.assertEqual(c.stats["pipeline"]["errors"], {})
        self.assertLess(out.total_chars, r.total_chars)
        self.assertTrue(out.messages[0].content.startswith("你是 HELIX 助手"))
        self.assertTrue(any("## 事实表" in m.content for m in out.messages))
        self.assertIn("## 共享计划", out.messages[-1].content)
        # system 只被 shrink_sys 做空白归一（去空行），其余瓦片不碰前缀
        self.assertEqual(out.messages[0].content,
                         "你是 HELIX 助手。\n规则 A。项目在 /root/444，内存上限 8 GB。")

    def test_all_tiles_together_without_injection(self):
        r = req(long_history(8, 300))
        c = ctx(r, list(TILE_NAMES))
        out = tiles.run_pipeline(r, c)
        self.assertEqual(c.stats["pipeline"]["errors"], {})
        self.assertLess(out.total_chars, r.total_chars)


if __name__ == "__main__":
    unittest.main(verbosity=2)
