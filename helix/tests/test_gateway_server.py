"""网关主脊测试：契约序列化、降级决策、退化检测、HTTP 端点、工件短路。

只测 `server.py` / `contract.py` / `engine.py` 里我们自己写的逻辑；
tiles / router / budget / plan / cache 各有自己的测试文件，这里不重复。

原则：**不启动 llama-server、不联网**。需要上游时用假的 `CloudClient`。
"""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from helix.gateway.config import GatewayConfig
from helix.gateway.contract import ChatRequest, ChatResponse, Message, RouteDecision
from helix.gateway.server import Gateway, _looks_degenerate, make_handler, serve
from helix.gateway.upstream import UpstreamResult


# ---------------------------------------------------------------- 契约

class TestContract(unittest.TestCase):
    def test_message_roundtrip(self):
        m = Message(role="tool", content="ok", tool_call_id="c1", name="bash")
        d = m.to_dict()
        self.assertEqual(d["tool_call_id"], "c1")
        self.assertEqual(Message.from_dict(d), m)

    def test_request_roundtrip_keeps_gateway_fields(self):
        raw = {
            "messages": [{"role": "user", "content": "你好"}],
            "max_tokens": 32, "temperature": 0.2, "stream": False,
            "force": "local", "session": "s1", "cache": True, "offload": "summarize",
        }
        req = ChatRequest.from_dict(raw)
        self.assertEqual(req.force, "local")
        self.assertTrue(req.cache)
        self.assertEqual(req.session, "s1")
        back = req.to_dict()
        self.assertEqual(back["force"], "local")
        self.assertTrue(back["cache"])
        self.assertEqual(back["session"], "s1")

    def test_request_defaults_are_safe(self):
        req = ChatRequest.from_dict({})
        self.assertEqual(req.max_tokens, 256)
        self.assertEqual(req.session, "default")
        self.assertFalse(req.cache)
        self.assertEqual(req.prompt_text, "")   # 空消息不能崩

    def test_response_error_shape(self):
        r = ChatResponse(ok=False, routed="local", error="boom")
        d = r.to_dict()
        self.assertFalse(d["ok"])
        self.assertEqual(d["error"], "boom")
        self.assertNotIn("choices", d)

    def test_response_success_marks_routed_and_cache(self):
        r = ChatResponse(ok=True, body={"choices": []}, routed="artifact", cached=True)
        d = r.to_dict()
        self.assertEqual(d["_routed"], "artifact")
        self.assertTrue(d["_cached"])

    def test_route_decision_meta(self):
        d = RouteDecision("local", "x", meta={"needs_sprt_probe": True})
        self.assertTrue(d.to_dict()["meta"]["needs_sprt_probe"])


# ---------------------------------------------------------------- 退化检测

class TestDegenerate(unittest.TestCase):
    def test_empty_and_tiny(self):
        for s in ("", " ", "a", "  b "):
            self.assertTrue(_looks_degenerate(s), s)

    def test_repeat_detected(self):
        self.assertTrue(_looks_degenerate("abcdabcdabcdabcd"))

    def test_normal_text_passes(self):
        for s in ("北京", "缓存是临时存储", "这是一段正常的回答内容，不重复。"):
            self.assertFalse(_looks_degenerate(s), s)


# ---------------------------------------------------------------- 决策降级

class TestFallbackDecision(unittest.TestCase):
    """router 模块缺失时的最小可用决策（server._decide 的降级分支）。"""

    def _gw(self, *, cloud_url: str = "") -> Gateway:
        cfg = GatewayConfig(cloud_url=cloud_url, local_max_out_tokens=256)
        return Gateway(cfg, artifact_layer=None)

    def test_force_local_wins(self):
        gw = self._gw(cloud_url="https://x/v1")
        gw.router = None
        d = gw._decide(ChatRequest.from_dict({"messages": [], "force": "local"}),
                       local_ready=True, bstate=None)
        self.assertEqual(d.target, "local")

    def test_no_cloud_goes_local(self):
        gw = self._gw()
        gw.router = None
        d = gw._decide(ChatRequest.from_dict({"messages": []}),
                       local_ready=False, bstate=None)
        self.assertEqual(d.target, "local")
        self.assertIn("未配置云端", d.reason)

    def test_budget_exhausted_goes_local(self):
        gw = self._gw(cloud_url="https://x/v1")
        gw.router = None

        class B:
            exhausted = True
            saving = False
            session_over = False

        d = gw._decide(ChatRequest.from_dict({"messages": []}),
                       local_ready=True, bstate=B())
        self.assertEqual(d.target, "local")
        self.assertIn("预算", d.reason)

    def test_short_request_goes_local_when_ready(self):
        gw = self._gw(cloud_url="https://x/v1")
        gw.router = None
        d = gw._decide(ChatRequest.from_dict({"messages": [], "max_tokens": 32}),
                       local_ready=True, bstate=None)
        self.assertEqual(d.target, "local")

    def test_big_request_goes_cloud(self):
        gw = self._gw(cloud_url="https://x/v1")
        gw.router = None
        d = gw._decide(ChatRequest.from_dict({"messages": [], "max_tokens": 2048}),
                       local_ready=True, bstate=None)
        self.assertEqual(d.target, "cloud")


# ---------------------------------------------------------------- 假上游

class _FakeCloud:
    configured = True

    def __init__(self, *, ok: bool = True, text: str = "云端答案"):
        self.ok = ok
        self.text = text
        self.calls = 0

    def chat(self, body, *, timeout_s=None):
        self.calls += 1
        if not self.ok:
            return UpstreamResult(ok=False, error="cloud down", code=503)
        return UpstreamResult(ok=True, body={
            "choices": [{"message": {"role": "assistant", "content": self.text}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }, code=200)


# ---------------------------------------------------------------- HTTP 端点

class TestHTTPEndpoints(unittest.TestCase):
    def setUp(self):
        cfg = GatewayConfig(cloud_url="", cache_enabled=False, mode="cache")
        self.gw = Gateway(cfg, artifact_layer=None)
        self.srv = serve(self.gw, port=0)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def _get(self, path: str) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def _post(self, path: str, body: dict) -> tuple[int, dict]:
        data = json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data,
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_health(self):
        code, body = self._get("/health")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertIn("engine", body)

    def test_models_lists_gguf(self):
        code, body = self._get("/v1/models")
        self.assertEqual(code, 200)
        self.assertEqual(body["object"], "list")
        self.assertIsInstance(body["data"], list)

    def test_stats_reports_modules(self):
        code, body = self._get("/stats")
        self.assertEqual(code, 200)
        self.assertIn("modules", body)
        self.assertIn("artifact", body["modules"])

    def test_unknown_path_404(self):
        code, body = self._get("/nope")
        self.assertEqual(code, 404)
        self.assertFalse(body["ok"])

    def test_empty_messages_400(self):
        code, body = self._post("/v1/chat/completions", {"messages": []})
        self.assertEqual(code, 400)
        self.assertIn("messages", body["error"])

    def test_chat_without_backend_fails_gracefully(self):
        """无云端、本地未跑 → 502 + 明确错误，不是抛异常。"""
        code, body = self._post("/v1/chat/completions",
                                {"messages": [{"role": "user", "content": "你好"}]})
        self.assertEqual(code, 502)
        self.assertFalse(body["ok"])
        self.assertIn("_routed", body)

    def test_config_get_and_bad_patch(self):
        code, body = self._get("/llm/config")
        self.assertEqual(code, 200)
        self.assertIn("mode", body)
        code, body = self._post("/llm/config", {"mode": "不存在的模式"})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertTrue(body["problems"])


# ---------------------------------------------------------------- SCA 接线

class TestScaWiring(unittest.TestCase):
    """SCA（共享上下文代数）必须真的接在 `_build_body` 上，而不是只存在于模块里。"""

    def _gw(self, *, sca: bool):
        cfg = GatewayConfig(cloud_url="https://x/v1", cache_enabled=False,
                            context_mode="direct", route_policy="off",
                            memory_enabled=False, sca_enabled=sca,
                            sca_mode="auto", mode="frugal")
        gw = Gateway(cfg, artifact_layer=None)
        gw.cfg = cfg
        return gw

    def _long_req(self):
        msgs = [{"role": "system", "content": "你是助手"},
                {"role": "user", "content": "[log] ok\n" * 200},
                {"role": "user", "content": "总结"}]
        return ChatRequest.from_dict({"messages": msgs, "max_tokens": 64})

    def test_registry_loaded(self):
        gw = self._gw(sca=True)
        self.assertIsNotNone(gw.sca_registry, f"SCA 注册表加载失败: {gw.sca_error}")
        self.assertGreater(len(gw.sca_registry.names()), 10)

    def test_sca_actually_compresses(self):
        """SCA 开 → 送出去的字符数必须显著少于关。"""
        gw_on = self._gw(sca=True)
        body_on = gw_on._build_body(self._long_req(), RouteDecision("cloud", "cloud"))
        chars_on = sum(len(m.get("content") or "") for m in body_on["messages"])

        gw_off = self._gw(sca=False)
        body_off = gw_off._build_body(self._long_req(), RouteDecision("cloud", "cloud"))
        chars_off = sum(len(m.get("content") or "") for m in body_off["messages"])

        self.assertTrue(gw_on.sca_applied, "SCA 没跑起来")
        self.assertLess(chars_on, chars_off * 0.5,
                        f"SCA 没压缩：{chars_on} vs {chars_off}")

    def test_sca_records_prefix_invariant(self):
        gw = self._gw(sca=True)
        gw._build_body(self._long_req(), RouteDecision("cloud", "cloud"))
        self.assertIn("prefix_broken_by", gw.sca_stats)
        self.assertIn("prefix_preserved", gw.sca_stats)

    def test_sca_failure_falls_back(self):
        """注册表不可用时必须回退遗留瓦片，不能崩。"""
        gw = self._gw(sca=True)
        gw.sca_registry = None
        body = gw._build_body(self._long_req(), RouteDecision("cloud", "cloud"))
        self.assertFalse(gw.sca_applied)
        self.assertTrue(body["messages"])


# ---------------------------------------------------------------- 工件短路

class _FakeArtifact:
    def __init__(self, label: str = "投诉"):
        self.label = label

    def resolve(self, text: str):
        class R:
            hit = True
            label = self.label
            sources = ["fake:r1"]
        return R()


class TestArtifactShortCircuit(unittest.TestCase):
    def test_artifact_not_applied_to_plain_chat(self):
        """普通对话不能被工件层劫持（实测踩过：含"延迟"就被判投诉）。"""
        cfg = GatewayConfig(cloud_url="https://x/v1", cache_enabled=False)
        gw = Gateway(cfg, artifact_layer=_FakeArtifact("投诉"))
        cloud = _FakeCloud(text="正常回答")
        gw.cloud = cloud
        resp = gw.chat(ChatRequest.from_dict(
            {"messages": [{"role": "system", "content": "你是助手"},
                          {"role": "user", "content": "延迟上限 300ms 是什么意思"}]}))
        self.assertNotEqual(resp.routed, "artifact")
        self.assertEqual(cloud.calls, 1)

    def test_artifact_hit_skips_upstream(self):
        cfg = GatewayConfig(cloud_url="https://x/v1", cache_enabled=False)
        gw = Gateway(cfg, artifact_layer=_FakeArtifact("投诉"))
        cloud = _FakeCloud()
        gw.cloud = cloud
        # 工件层只对分类任务生效，所以这里要显式声明 skill=classify
        resp = gw.chat(ChatRequest.from_dict(
            {"messages": [{"role": "user", "content": "东西坏了"}], "skill": "classify"}))
        self.assertTrue(resp.ok)
        self.assertEqual(resp.routed, "artifact")
        self.assertEqual(resp.body["choices"][0]["message"]["content"], "投诉")
        self.assertEqual(cloud.calls, 0, "工件命中绝不能调云端")
        self.assertEqual(gw.stats.artifact_count, 1)

    def test_cloud_failure_falls_back_to_local_when_ready(self):
        cfg = GatewayConfig(cloud_url="https://x/v1", cache_enabled=False)
        gw = Gateway(cfg, artifact_layer=None)
        gw.cloud = _FakeCloud(ok=False)

        class _Engine:
            def status(self):
                class S:
                    running = True
                    ready = True
                    port = 1234
                return S()

            def chat(self, messages, **kw):
                return {"choices": [{"message": {"role": "assistant", "content": "本地兜底"}}]}

        gw.engine = _Engine()
        from helix.gateway.upstream import LocalClient
        gw.local_client = LocalClient(gw.engine)
        gw.cfg.local_max_out_tokens = 8   # 让 force 失效，走云端
        resp = gw.chat(ChatRequest.from_dict(
            {"messages": [{"role": "user", "content": "hi"}], "force": "cloud"}))
        self.assertTrue(resp.ok)
        self.assertEqual(resp.routed, "fallback:local")
        self.assertEqual(gw.stats.fallback_count, 1)


class ScaShortContextSkipTest(unittest.TestCase):
    """短上下文可选跳过 SCA —— 有实测依据的取舍开关。

    n=12 实测（`docs/BENCH-RESULTS.md` 3b）：短任务上 SCA 省 91.5% 计费 token，
    但 p50 从 1741ms 涨到 2251ms（区间不重叠）。原因是直传命中缓存、预填几乎免费，
    而压缩后的 103 token 没有可复用前缀，仍要付固定请求开销。
    长任务则两头都赢（省 99.4% 且快 1.8×）。
    """

    def _gw(self, **kw):
        cfg = GatewayConfig(cloud_url="https://x/v1", cache_enabled=False,
                            context_mode="direct", route_policy="off",
                            memory_enabled=False, sca_enabled=True,
                            sca_mode="auto", mode="frugal")
        for k, v in kw.items():
            setattr(cfg, k, v)
        gw = Gateway(cfg, artifact_layer=None)
        gw.cfg = cfg
        return gw

    @staticmethod
    def _req(n_logs: int) -> ChatRequest:
        return ChatRequest.from_dict({"messages": [
            {"role": "user", "content": "[log] ok\n" * n_logs},
            {"role": "user", "content": "总结"}], "max_tokens": 64})

    def test_short_request_is_skipped_when_floor_set(self):
        gw = self._gw(sca_min_context_tokens=8000.0)
        gw._build_body(self._req(100), RouteDecision("cloud", "cloud"))
        self.assertFalse(gw.sca_applied)
        self.assertEqual(gw.sca_stats.get("skipped"), "short-context")
        self.assertIn("context_tokens", gw.sca_stats)

    def test_long_request_is_not_skipped(self):
        gw = self._gw(sca_min_context_tokens=100.0)
        gw._build_body(self._req(100), RouteDecision("cloud", "cloud"))
        self.assertTrue(gw.sca_applied)

    def test_floor_zero_means_never_skip(self):
        gw = self._gw(sca_min_context_tokens=0.0)
        gw._build_body(self._req(100), RouteDecision("cloud", "cloud"))
        self.assertTrue(gw.sca_applied)

    def test_negative_floor_is_invalid(self):
        self.assertTrue(GatewayConfig(sca_min_context_tokens=-1).validate())


if __name__ == "__main__":
    unittest.main()
