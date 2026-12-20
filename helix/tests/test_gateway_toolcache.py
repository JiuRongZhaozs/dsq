"""工具结果缓存测试。

两个机制，两种信任级别：
  * 请求内去重（默认开）：同请求里第 2 次相同输出 → 省略标记。**语义无损**，
    因为第一次的完整内容仍在上下文里。
  * 跨请求缓存（只提供 lookup，不自动替换）：因为云端当前上下文里可能已经
    没有那份输出（被瓦片裁剪或中间压缩删掉了），静默替换会丢信息。
"""

from __future__ import annotations

import unittest

from helix.gateway.toolcache import (
    MIN_DEDUPE_CHARS,
    OMIT_MARKER,
    ToolResultCache,
    dedupe,
    fingerprint,
)


def _tool_call(cid: str, name: str, args: dict) -> dict:
    import json
    return {"role": "assistant", "content": "",
            "tool_calls": [{"id": cid, "type": "function",
                            "function": {"name": name,
                                         "arguments": json.dumps(args)}}]}


class TestFingerprint(unittest.TestCase):
    def test_key_order_irrelevant(self):
        self.assertEqual(fingerprint("f", {"a": 1, "b": 2}),
                         fingerprint("f", {"b": 2, "a": 1}))

    def test_different_args_differ(self):
        self.assertNotEqual(fingerprint("f", {"a": 1}), fingerprint("f", {"a": 2}))

    def test_different_tool_differs(self):
        self.assertNotEqual(fingerprint("f", {"a": 1}), fingerprint("g", {"a": 1}))

    def test_string_args_equivalent(self):
        self.assertEqual(fingerprint("f", '{"a":1}'), fingerprint("f", {"a": 1}))


class TestCache(unittest.TestCase):
    def test_remember_lookup(self):
        c = ToolResultCache()
        c.remember("read", {"p": "/x"}, "内容" * 100)
        self.assertEqual(c.lookup("read", {"p": "/x"}), "内容" * 100)
        self.assertIsNone(c.lookup("read", {"p": "/y"}))

    def test_ttl_expiry(self):
        c = ToolResultCache(ttl_s=0.01)
        c.remember("t", {}, "x")
        import time
        time.sleep(0.02)
        self.assertIsNone(c.lookup("t", {}))

    def test_lru_capacity(self):
        c = ToolResultCache(max_entries=3)
        for i in range(6):
            c.remember("t", {"i": i}, f"v{i}")
        self.assertLessEqual(len(c._data), 3)

    def test_stats(self):
        c = ToolResultCache()
        c.remember("t", {}, "x")
        c.lookup("t", {})
        c.lookup("t", {"z": 1})
        s = c.stats()
        self.assertEqual(s["hits"], 1)
        self.assertEqual(s["misses"], 1)


class TestDedupe(unittest.TestCase):
    def _big(self, tag=""):
        return ("[log] step=%s ok=true detail=noop\n" % tag) * 40

    def test_second_same_output_omitted(self):
        big = self._big()
        msgs = [
            _tool_call("c1", "read_log", {"path": "/a"}),
            {"role": "tool", "tool_call_id": "c1", "content": big},
            _tool_call("c2", "read_log", {"path": "/a"}),      # 同样的调用
            {"role": "tool", "tool_call_id": "c2", "content": big},
        ]
        out, st = dedupe(msgs)
        self.assertEqual(st.deduped, 1)
        self.assertGreater(st.saved_chars, 0)
        self.assertIn("已省略", out[3]["content"])
        self.assertEqual(out[1]["content"], big, "第一次必须保留完整内容")

    def test_different_args_not_deduped(self):
        big = self._big()
        msgs = [
            _tool_call("c1", "read_log", {"path": "/a"}),
            {"role": "tool", "tool_call_id": "c1", "content": big},
            _tool_call("c2", "read_log", {"path": "/b"}),
            {"role": "tool", "tool_call_id": "c2", "content": big},
        ]
        out, st = dedupe(msgs)
        self.assertEqual(st.deduped, 0)

    def test_short_output_not_deduped(self):
        small = "ok"
        msgs = [
            _tool_call("c1", "echo", {"t": 1}),
            {"role": "tool", "tool_call_id": "c1", "content": small},
            _tool_call("c2", "echo", {"t": 1}),
            {"role": "tool", "tool_call_id": "c2", "content": small},
        ]
        out, st = dedupe(msgs, min_chars=MIN_DEDUPE_CHARS)
        self.assertEqual(st.deduped, 0, "太短的重复不值得改")

    def test_non_tool_messages_untouched(self):
        msgs = [{"role": "user", "content": "hi"},
                {"role": "assistant", "content": "yo"},
                {"role": "system", "content": "s"}]
        out, st = dedupe(msgs)
        self.assertEqual(out, msgs)
        self.assertEqual(st.deduped, 0)

    def test_orphan_tool_message_safe(self):
        """没有对应 assistant tool_call 的 tool 消息不能被误判。"""
        msgs = [{"role": "tool", "tool_call_id": "ghost", "content": "x" * 500}]
        out, st = dedupe(msgs)
        self.assertEqual(out[0]["content"], "x" * 500)
        self.assertEqual(st.deduped, 0)

    def test_does_not_mutate_input(self):
        big = self._big()
        msgs = [
            _tool_call("c1", "read_log", {"path": "/a"}),
            {"role": "tool", "tool_call_id": "c1", "content": big},
            _tool_call("c2", "read_log", {"path": "/a"}),
            {"role": "tool", "tool_call_id": "c2", "content": big},
        ]
        import copy
        before = copy.deepcopy(msgs)
        dedupe(msgs)
        self.assertEqual(msgs, before, "不能改动入参")

    def test_three_duplicates_all_omitted(self):
        big = self._big()
        msgs = []
        for i in range(3):
            msgs += [_tool_call(f"c{i}", "read_log", {"path": "/a"}),
                     {"role": "tool", "tool_call_id": f"c{i}", "content": big}]
        out, st = dedupe(msgs)
        self.assertEqual(st.deduped, 2, "第 2、3 次都省略")
        self.assertEqual(out[1]["content"], big)

    def test_ratio_reported(self):
        big = self._big()
        msgs = [
            _tool_call("c1", "read_log", {"path": "/a"}),
            {"role": "tool", "tool_call_id": "c1", "content": big},
            _tool_call("c2", "read_log", {"path": "/a"}),
            {"role": "tool", "tool_call_id": "c2", "content": big},
        ]
        _, st = dedupe(msgs)
        self.assertGreater(st.ratio, 0.3)
        self.assertIn("ratio", st.to_dict())

    def test_marker_format(self):
        self.assertIn("{ref}", OMIT_MARKER)
        self.assertIn("{saved}", OMIT_MARKER)


class DedupeContentEqualityTest(unittest.TestCase):
    """回归：判重必须比**内容**，不能只比 (tool_name, args)。

    旧实现按 `(name, args)` 判重，等于假设"同名同参 = 同结果"。这个假设是错的：
    `read_log` 读不同时间段、`bash ls` 在文件变化后重跑，参数一样而内容完全不同。
    按 (name,args) 判重会把**不同的输出当成重复删掉**，静默丢掉上下文里的事实。
    实测代价：6 段不同日志被压成 1 段，needle 正好在被吞掉的那段里，
    长任务基准上质量从 100% 掉到 0%。
    """

    @staticmethod
    def _pair(cid: str, content: str) -> list[dict]:
        return [{"role": "assistant", "content": "",
                 "tool_calls": [{"id": cid, "type": "function",
                                 "function": {"name": "read_log",
                                              "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": cid, "content": content}]

    def test_same_args_different_content_is_not_deduped(self):
        msgs: list[dict] = []
        payloads = ["A" * 300, "B" * 300, "C" * 300]
        for i, c in enumerate(payloads):
            msgs += self._pair(f"c{i}", c)
        out, stats = dedupe(msgs)
        self.assertEqual(stats.deduped, 0, "不同内容被误判成重复")
        for i, content in enumerate(payloads):
            self.assertEqual(out[i * 2 + 1]["content"], content)

    def test_identical_content_is_still_deduped(self):
        same = "X" * 400
        msgs: list[dict] = []
        for i in range(2):
            msgs += self._pair(f"d{i}", same)
        out, stats = dedupe(msgs)
        self.assertEqual(stats.deduped, 1)
        self.assertNotEqual(out[3]["content"], same)      # 第二次换成省略标记
        self.assertGreater(stats.saved_chars, 0)

    def test_short_outputs_below_min_chars_are_kept(self):
        msgs = self._pair("e0", "ok") + self._pair("e1", "ok")
        out, stats = dedupe(msgs)
        self.assertEqual(stats.deduped, 0)
        self.assertEqual(out[1]["content"], "ok")
        self.assertEqual(out[3]["content"], "ok")


if __name__ == "__main__":
    unittest.main()
