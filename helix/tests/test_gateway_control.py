"""监督者协议测试：云端对本地模型的深度控制。

对应规范：dsh-ago `docs/SUPERVISOR.md` + `LlmGateway.kt` 的 LocalControl/runSupervisor/ControlAudit。

验收点：
  1. 17 个动作齐全，未知动作不执行（返回 error）；
  2. `set_model` 只接受 `^[A-Za-z0-9_.-]+\\.gguf$`（防路径穿越）；
  3. 限流 60 次/分；
  4. 写动作自动快照、`rollback` 能回退；
  5. 本地工具白名单（time_now/calc/echo/memory_dump），calc 不接受任意代码；
  6. 监督者循环：云端调 local_model_control → 本地执行 → 回填 → 再请求，≤4 轮；
  7. 控制面绝不把异常抛给云端。
"""

from __future__ import annotations

import json
import unittest

from helix.gateway.control import (
    ACTIONS,
    CONTROL_TOOL_SPEC,
    LOCAL_TOOL_NAMES,
    ControlAudit,
    LocalControl,
    LocalState,
    SupervisorResult,
    run_local_tool,
    run_supervisor,
)
from helix.gateway.upstream import UpstreamResult


class _FakeEngine:
    def __init__(self, running=True):
        self._running = running
        self.started = None
        self.stopped = 0

    def status(self):
        class S:
            pass
        s = S()
        s.running = self._running
        s.model = "fake.gguf"
        s.error = ""
        return s

    def start(self, model=None):
        self.started = model
        self._running = True
        return True

    def stop(self):
        self.stopped += 1
        self._running = False

    def complete_text(self, prompt, *, max_tokens=256, system="", **_kw):
        return f"[local] {prompt}"


class TestActions(unittest.TestCase):
    def test_seventeen_actions(self):
        self.assertEqual(len(ACTIONS), 17)
        for a in ("status", "set_system", "add_memory", "set_memory",
                  "set_temperature", "set_max_tokens", "set_model",
                  "start_model", "stop_model", "invoke", "set_tools",
                  "tool_exec", "plan_add", "plan_get", "plan_clear",
                  "rollback", "reset"):
            self.assertIn(a, ACTIONS)

    def test_tool_spec_is_openai_shape(self):
        fn = CONTROL_TOOL_SPEC["function"]
        self.assertEqual(fn["name"], "local_model_control")
        self.assertEqual(fn["parameters"]["required"], ["action"])
        self.assertEqual(sorted(fn["parameters"]["properties"]["action"]["enum"]),
                         sorted(ACTIONS))

    def test_local_tools_whitelist(self):
        self.assertEqual(set(LOCAL_TOOL_NAMES),
                         {"time_now", "calc", "echo", "memory_dump"})


class TestLocalTools(unittest.TestCase):
    def test_time_now(self):
        r = run_local_tool("time_now", {})
        self.assertTrue(r["ok"])
        self.assertRegex(r["output"], r"\d{4}-\d{2}-\d{2}")

    def test_echo(self):
        self.assertEqual(run_local_tool("echo", {"text": "hi"})["output"], "hi")

    def test_memory_dump(self):
        r = run_local_tool("memory_dump", {}, memory=["a", "b"])
        self.assertEqual(r["output"], ["a", "b"])

    def test_calc_ok(self):
        self.assertEqual(run_local_tool("calc", {"expr": "2+3*4"})["output"], 14.0)
        self.assertEqual(run_local_tool("calc", {"expr": "-(2+3)*4"})["output"], -20.0)

    def test_calc_div_zero(self):
        r = run_local_tool("calc", {"expr": "1/0"})
        self.assertFalse(r["ok"])

    def test_calc_rejects_code(self):
        for expr in ("__import__('os')", "open('/etc/passwd')", "2**999", "a+b"):
            r = run_local_tool("calc", {"expr": expr})
            self.assertFalse(r["ok"], expr)

    def test_unknown_tool(self):
        self.assertFalse(run_local_tool("rm_rf", {})["ok"])


class TestControlAudit(unittest.TestCase):
    def test_rate_limit(self):
        a = ControlAudit()
        ok = sum(1 for _ in range(65) if a.allow())
        self.assertEqual(ok, 60)
        self.assertFalse(a.allow())

    def test_snapshot_rollback(self):
        a = ControlAudit()
        a.snapshot({"v": 1})
        a.snapshot({"v": 2})
        prev = a.previous()
        self.assertEqual(json.loads(prev)["v"], 1, "回滚应回到上一份")

    def test_snapshot_capacity(self):
        a = ControlAudit()
        for i in range(10):
            a.snapshot({"v": i})
        self.assertLessEqual(len(a._snapshots), ControlAudit.SNAPSHOTS)

    def test_ring_capacity(self):
        a = ControlAudit()
        for i in range(60):
            a.record("status", True)
        self.assertLessEqual(len(a.recent()), ControlAudit.RING)


class TestLocalControl(unittest.TestCase):
    def _ctl(self, **kw):
        return LocalControl(**kw)

    def test_status_initial(self):
        st = self._ctl().status()
        self.assertIn("model", st)
        self.assertEqual(st["temperature"], 0.0)
        self.assertEqual(st["memory"], [])

    def test_set_system(self):
        c = self._ctl()
        r = c.apply("set_system", {"text": "新提示词"})
        self.assertTrue(r["ok"])
        self.assertEqual(c.status()["systemPrompt"], "新提示词")

    def test_memory_add_and_cap(self):
        c = self._ctl()
        for i in range(60):
            c.apply("add_memory", {"text": f"记忆{i}"})
        self.assertEqual(len(c.status()["memory"]), 50, "上限 50")

    def test_set_memory_and_reset(self):
        c = self._ctl()
        c.apply("set_memory", {"items": ["a", "b"]})
        self.assertEqual(c.status()["memory"], ["a", "b"])
        c.apply("reset", {})
        self.assertEqual(c.status()["memory"], [])
        self.assertEqual(c.status()["temperature"], 0.0)

    def test_temperature_and_maxtokens_clamped(self):
        c = self._ctl()
        self.assertAlmostEqual(c.apply("set_temperature", {"value": 9.9})["temperature"], 2.0)
        self.assertAlmostEqual(c.apply("set_temperature", {"value": -1})["temperature"], 0.0)
        self.assertEqual(c.apply("set_max_tokens", {"value": 99999})["maxTokens"], 2048)
        self.assertEqual(c.apply("set_max_tokens", {"value": 1})["maxTokens"], 8)

    def test_set_model_regex(self):
        c = self._ctl()
        self.assertFalse(c.apply("set_model", {"name": "../../etc/passwd"})["ok"])
        self.assertFalse(c.apply("set_model", {"name": "noext"})["ok"])
        self.assertTrue(c.apply("set_model", {"name": "qwen2.5-1.5b.gguf"})["ok"])

    def test_unknown_action_not_executed(self):
        c = self._ctl()
        r = c.apply("rm_rf", {})
        self.assertFalse(r["ok"])
        self.assertIn("unknown action", r["error"])

    def test_start_stop_without_engine(self):
        c = self._ctl()
        self.assertFalse(c.apply("start_model", {})["ok"])
        self.assertFalse(c.apply("stop_model", {})["ok"])

    def test_invoke_requires_running(self):
        c = self._ctl(engine=_FakeEngine(running=False))
        self.assertFalse(c.apply("invoke", {"prompt": "2+2"})["ok"])
        c2 = self._ctl(engine=_FakeEngine(running=True))
        r = c2.apply("invoke", {"prompt": "2+2"})
        self.assertTrue(r["ok"])
        self.assertIn("[local]", r["output"])

    def test_invoke_injects_plan_and_memory(self):
        class Plan:
            def text(self):
                return "[goal] 跑通"
            def list(self):
                return []
        c = self._ctl(engine=_FakeEngine(), plan=Plan())
        c.apply("add_memory", {"text": "预算 5000"})
        r = c.apply("invoke", {"prompt": "x"})
        self.assertTrue(r["ok"])

    def test_set_tools_filters_whitelist(self):
        c = self._ctl()
        r = c.apply("set_tools", {"names": ["calc", "rm_rf", "echo"]})
        self.assertEqual(r["tools"], ["calc", "echo"])

    def test_tool_exec_requires_enabled(self):
        c = self._ctl()
        self.assertFalse(c.apply("tool_exec", {"name": "calc",
                                               "args": {"expr": "1+1"}})["ok"])
        c.apply("set_tools", {"names": ["calc"]})
        r = c.apply("tool_exec", {"name": "calc", "args": {"expr": "1+1"}})
        self.assertTrue(r["ok"])
        self.assertEqual(r["output"], 2.0)

    def test_plan_actions_without_plan(self):
        c = self._ctl()
        self.assertFalse(c.apply("plan_add", {"kind": "goal", "text": "x"})["ok"])
        self.assertEqual(c.apply("plan_get", {})["plan"], [])

    def test_rollback_restores(self):
        c = self._ctl()
        c.apply("set_temperature", {"value": 0.9})
        c.apply("set_max_tokens", {"value": 512})
        r = c.apply("rollback", {})
        self.assertTrue(r["ok"])
        self.assertEqual(r["state"]["temperature"], 0.0)

    def test_rollback_without_snapshot(self):
        c = self._ctl()
        self.assertFalse(c.apply("rollback", {})["ok"])

    def test_readonly_does_not_snapshot(self):
        c = self._ctl()
        c.apply("status", {})
        c.apply("status", {})
        self.assertEqual(len(c.audit._snapshots), 0)

    def test_exception_never_escapes(self):
        """控制面绝不能把异常抛给云端。"""
        c = self._ctl()
        r = c.apply("set_temperature", {"value": "不是数字"})
        self.assertFalse(r["ok"])
        self.assertIn("error", r)

    def test_persist_roundtrip(self):
        import tempfile
        from pathlib import Path
        c = self._ctl()
        c.apply("set_system", {"text": "持久化测试"})
        c.apply("add_memory", {"text": "记住我"})
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "local.json"
            c.save(p)
            c2 = self._ctl()
            self.assertTrue(c2.load(p))
        self.assertEqual(c2.status()["systemPrompt"], "持久化测试")
        self.assertEqual(c2.status()["memory"], ["记住我"])


class _ToolCallCloud:
    """假云端：第一轮返回 local_model_control 调用，第二轮给最终答案。"""

    def __init__(self, calls):
        self.calls = list(calls)
        self.seen = []

    def chat(self, body, **_kw):
        self.seen.append(json.dumps(body, ensure_ascii=False))
        if self.calls:
            tc = self.calls.pop(0)
            return UpstreamResult(ok=True, body={"choices": [{"message": {
                "role": "assistant", "content": "",
                "tool_calls": [{"id": "c1", "type": "function", "function": {
                    "name": "local_model_control", "arguments": json.dumps(tc)}}],
            }}]}, code=200)
        return UpstreamResult(ok=True, body={"choices": [{"message": {
            "role": "assistant", "content": "最终答案"}}]}, code=200)


class TestSupervisor(unittest.TestCase):
    def test_executes_control_then_returns(self):
        cloud = _ToolCallCloud([{"action": "set_temperature", "value": 0.7}])
        ctl = LocalControl()
        res = run_supervisor(cloud, {"messages": []}, ctl)
        self.assertTrue(res.ok)
        self.assertEqual(res.rounds, 2)
        self.assertEqual(res.control_calls, 1)
        self.assertAlmostEqual(ctl.status()["temperature"], 0.7)
        self.assertIn("最终答案", json.dumps(res.body, ensure_ascii=False))

    def test_tool_spec_injected(self):
        cloud = _ToolCallCloud([])
        run_supervisor(cloud, {"messages": []}, LocalControl())
        self.assertIn("local_model_control", cloud.seen[0])

    def test_multiple_control_calls_same_round(self):
        cloud = _ToolCallCloud([
            {"action": "set_temperature", "value": 0.3},
            {"action": "add_memory", "text": "记住 A"},
        ])
        # 让第一轮同时返回两个调用
        class TwoCallCloud(_ToolCallCloud):
            def chat(self, body, **kw):
                self.seen.append(json.dumps(body, ensure_ascii=False))
                if len(self.seen) == 1:
                    tcs = [
                        {"id": "c1", "type": "function", "function": {
                            "name": "local_model_control",
                            "arguments": json.dumps({"action": "set_temperature", "value": 0.3})}},
                        {"id": "c2", "type": "function", "function": {
                            "name": "local_model_control",
                            "arguments": json.dumps({"action": "add_memory", "text": "记住 A"})}},
                    ]
                    return UpstreamResult(ok=True, body={"choices": [{"message": {
                        "role": "assistant", "content": "", "tool_calls": tcs}}]}, code=200)
                return UpstreamResult(ok=True, body={"choices": [{"message": {
                    "role": "assistant", "content": "done"}}]}, code=200)

        ctl = LocalControl()
        res = run_supervisor(TwoCallCloud([]), {"messages": []}, ctl)
        self.assertEqual(res.control_calls, 2)
        self.assertAlmostEqual(ctl.status()["temperature"], 0.3)
        self.assertEqual(ctl.status()["memory"], ["记住 A"])

    def test_round_cap(self):
        """云端一直要调控制 → 到 max_rounds 必须停，不能无限循环。"""
        class LoopCloud:
            def chat(self, body, **_kw):
                return UpstreamResult(ok=True, body={"choices": [{"message": {
                    "role": "assistant", "content": "",
                    "tool_calls": [{"id": "c1", "type": "function", "function": {
                        "name": "local_model_control",
                        "arguments": json.dumps({"action": "status"})}}]}}]}, code=200)

        res = run_supervisor(LoopCloud(), {"messages": []}, LocalControl(), max_rounds=3)
        self.assertFalse(res.ok)
        self.assertEqual(res.rounds, 3)
        self.assertIn("超过", res.error)

    def test_non_control_tool_calls_not_swallowed(self):
        class OtherToolCloud:
            def chat(self, body, **_kw):
                return UpstreamResult(ok=True, body={"choices": [{"message": {
                    "role": "assistant", "content": "",
                    "tool_calls": [{"id": "c1", "type": "function", "function": {
                        "name": "bash", "arguments": "{}"}}]}}]}, code=200)

        res = run_supervisor(OtherToolCloud(), {"messages": []}, LocalControl())
        self.assertTrue(res.ok, "非控制类 tool_call 应原样返回给调用方")
        self.assertEqual(res.control_calls, 0)
        self.assertIn("bash", json.dumps(res.body, ensure_ascii=False))

    def test_cloud_failure_propagates(self):
        class DeadCloud:
            def chat(self, body, **_kw):
                return UpstreamResult(ok=False, error="cloud down")

        res = run_supervisor(DeadCloud(), {"messages": []}, LocalControl())
        self.assertFalse(res.ok)
        self.assertIn("cloud down", res.error)


if __name__ == "__main__":
    unittest.main()
