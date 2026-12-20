"""SCA 落地位（`Placement`）与两级前缀缓存：回归测试。

覆盖三件在真实标定里暴露出来的事：

1. **"破不破前缀缓存"必须能由结构推导**，不能靠手写布尔。
   `middle` 改写整段历史，旧口径只看头部哈希（tools + system），于是把它算成
   "不破前缀"——可它把 11 万 token 的历史换成 1.6 万的新内容之后，从第一个历史
   token 起缓存就全失效了。

2. **两级哈希分工**：`prefix_hash` 管头部（每轮都该复用的那段），`full_hash` 管整段。
   `middle` 的 `prefix_preserved` 是 True 而 `cache_preserved` 是 False，
   这一对组合正是"改中段"的指纹。

3. **`tool_dedupe` 不能吃掉 tools**。它用 `ContextIR.from_messages(out)` 重建 IR，
   漏传 tools 就等于静默删掉 72 个 schema（≈1.6 万 token）。当初是靠
   `prefix_after` 恰好等于空串哈希 `e3b0c442…` 才发现的。

跑法（从 /root/444）:
    python3 -m unittest helix.tests.test_sca_placement -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from helix.gateway.contract import ChatRequest  # noqa: E402
from helix.gateway.sca import pipeline as sca_pipeline  # noqa: E402
from helix.gateway.sca.adapters import (  # noqa: E402
    METAS,
    build_registry,
    request_to_ir,
)
from helix.gateway.sca.ir import ContextIR, Unit  # noqa: E402
from helix.gateway.sca.kinds import Cost, Placement, TileKind, TileMeta  # noqa: E402

#: 空字符串的 sha256 前缀——它出现在 `prefix_after` 里就说明 tools 被清空了
EMPTY_SHA = "e3b0c44298fc1c14"

TOOLS = [
    {"name": "read", "description": "读文件", "parameters": {"type": "object"}},
    {"name": "bash", "description": "跑命令", "parameters": {"type": "object"}},
]


def _messages() -> list[dict]:
    """一段够长的真实形状历史（`middle` 需要消息数 > keepRecent + 1 才动手）。"""
    filler = "接口字段命名要跟后端再对一次，文档结构下周补齐。" * 3
    msgs: list[dict] = [
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "看看这个文件"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "内容 A" * 40},
    ]
    for i in range(12):
        msgs.append({"role": "user", "content": f"第{i}轮：{filler}"})
        msgs.append({"role": "assistant", "content": f"收到第{i}轮。{filler}"})
    msgs.append({"role": "user", "content": "再看一遍"})
    msgs.append({"role": "assistant", "content": "",
                 "tool_calls": [{"id": "c2", "type": "function",
                                 "function": {"name": "read", "arguments": "{}"}}]})
    msgs.append({"role": "tool", "tool_call_id": "c2", "content": "内容 A" * 40})
    msgs.append({"role": "user", "content": "总结"})
    return msgs


def _ir_with_history() -> ContextIR:
    return ContextIR.from_messages(_messages(), tools=TOOLS)


def _req():
    return ChatRequest.from_dict({"messages": _messages(), "max_tokens": 64,
                                  "tools": TOOLS})


class PlacementDerivationTest(unittest.TestCase):
    """`breaks_prefix` 由 `placement` 推导（手写布尔只作兜底）。"""

    def test_none_and_append_are_prefix_safe(self):
        for placement in (Placement.NONE, Placement.APPEND):
            m = TileMeta("t", TileKind.FETCH, placement=placement)
            self.assertFalse(m.breaks_prefix, placement)
            self.assertTrue(m.prefix_safe, placement)

    def test_history_and_head_break_prefix(self):
        for placement in (Placement.HISTORY, Placement.HEAD, Placement.ALL):
            m = TileMeta("t", TileKind.FORM, placement=placement)
            self.assertTrue(m.breaks_prefix, placement)

    def test_legacy_flag_still_works_as_fallback(self):
        m = TileMeta("t", TileKind.FORM, breaks_prefix_cache=True)
        self.assertTrue(m.breaks_prefix)

    def test_every_builtin_tile_declares_placement(self):
        """不允许"没声明"的落地位混进注册表（那等于默认它不破缓存）。"""
        for name, meta in METAS.items():
            self.assertIsInstance(meta.placement, Placement, name)

    def test_declarations_match_measured_behaviour(self):
        """标定实测会破缓存的瓦片，声明上必须是 HISTORY/HEAD。"""
        measured_break = {"middle", "local", "cloudsum", "scp", "tools",
                          "tools_off", "shrink_tools", "shrink_sys", "tool_dedupe"}
        for name in measured_break:
            self.assertIn(METAS[name].placement,
                          (Placement.HISTORY, Placement.HEAD, Placement.ALL),
                          f"{name} 实测会破缓存，但声明成了 {METAS[name].placement}")
        # 追加型必须保持前缀安全
        for name in ("facts", "plan", "memory"):
            self.assertEqual(METAS[name].placement, Placement.APPEND, name)


class TwoLevelHashTest(unittest.TestCase):
    """头部哈希 vs 整段哈希：`middle` 的指纹是 (True, False)。"""

    def test_middle_keeps_head_but_kills_cache(self):
        reg = build_registry()
        ir = _ir_with_history()
        rr = sca_pipeline.run(ir, ["middle"], reg,
                              {"request": _req(), "tiles": ["middle"]})
        self.assertEqual(rr.errors, {}, f"middle 报错：{rr.errors}")
        self.assertLess(rr.tokens_after, rr.tokens_before, "fixture 没触发压缩")
        self.assertTrue(rr.prefix_preserved,
                        "middle 只改历史，头部哈希不该变")
        self.assertFalse(rr.cache_preserved,
                         "middle 改写了历史，整段缓存必须算作失效")

    def test_facts_append_preserves_both(self):
        reg = build_registry()
        ir = _ir_with_history()
        # facts 需要 request，这里用一个最小可用的
        req = ChatRequest.from_dict({"messages": [{"role": "user", "content": "x"}]})
        rr = sca_pipeline.run(ir, ["facts"], reg,
                              {"request": req, "tiles": ["facts"]})
        # 追加型瓦片不能改变已有前缀
        self.assertTrue(rr.prefix_preserved)
        # 若它确实没改内容（无事实可抽），整段也应保持
        if rr.executed and rr.tokens_after == rr.tokens_before:
            self.assertTrue(rr.cache_preserved)

    def test_full_hash_sensitive_to_mid_history_change(self):
        ir = _ir_with_history()
        before = ir.full_hash()
        changed = ir.replace_unit("u1", content="另一句话")
        self.assertNotEqual(before, changed.full_hash())
        # 头部（tools + pinned）没动
        self.assertEqual(ir.prefix_hash(), changed.prefix_hash())

    def test_prefix_hash_sensitive_to_tools(self):
        ir = _ir_with_history()
        after = ir.with_tools(TOOLS[:1])
        self.assertNotEqual(ir.prefix_hash(), after.prefix_hash(),
                            "tools 在线上排在消息之前，改它必须破头")


class ToolDedupeKeepsToolsTest(unittest.TestCase):
    """回归：`tool_dedupe` 重建 IR 时必须带上 tools。"""

    def test_dedupe_does_not_drop_tool_schemas(self):
        reg = build_registry()
        ir = _ir_with_history()
        rr = sca_pipeline.run(ir, ["tool_dedupe"], reg,
                              {"request": _req(), "tiles": ["tool_dedupe"]})
        self.assertNotEqual(rr.prefix_after, EMPTY_SHA,
                            "tool_dedupe 把 tools 清空了（prefix_after == 空串哈希）")
        self.assertEqual(len(rr.ir.tools), len(ir.tools),
                         f"tools 数量变了：{len(ir.tools)} → {len(rr.ir.tools)}")

    def test_dedupe_removes_duplicate_outputs(self):
        reg = build_registry()
        ir = _ir_with_history()
        rr = sca_pipeline.run(ir, ["tool_dedupe"], reg,
                              {"request": _req(), "tiles": ["tool_dedupe"]})
        self.assertLessEqual(rr.tokens_after, rr.tokens_before)


class PlacementAwareCostTest(unittest.TestCase):
    """罚分基数要区分"毁掉哪一段"：改历史 vs 只改头部。"""

    def test_history_placement_pays_more_than_head(self):
        base = dict(prefix_tokens=10_000.0, cache_weight=10.0, horizon=1.0,
                    history_tokens=90_000.0)
        head = TileMeta("h", TileKind.FORM, placement=Placement.HEAD)
        hist = TileMeta("t", TileKind.FORM, placement=Placement.HISTORY)
        self.assertGreater(hist.effective_cost(**base).tokens,
                           head.effective_cost(**base).tokens)

    def test_no_cache_discount_means_no_penalty(self):
        m = TileMeta("t", TileKind.FORM, placement=Placement.HISTORY)
        c = m.effective_cost(prefix_tokens=10_000.0, cache_weight=1.0,
                             history_tokens=90_000.0)
        self.assertEqual(c.tokens, 0.0,
                         "cache_weight=1 表示没有前缀折扣，破前缀不该有任何罚分")

    def test_append_placement_never_pays_prefix_penalty(self):
        m = TileMeta("t", TileKind.FETCH, placement=Placement.APPEND,
                     cost=Cost(tokens=20.0))
        c = m.effective_cost(prefix_tokens=10_000.0, history_tokens=90_000.0)
        self.assertEqual(c.tokens, 20.0)


if __name__ == "__main__":
    unittest.main()
