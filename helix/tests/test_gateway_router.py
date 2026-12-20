"""网关路由 / 预算 / 共享计划的测试（GATEWAY-B 自验收）。

重点覆盖四个"在 dsh-ago 上确实是 bug"的地方：

  * SPRT 遗忘：5 次成功后 3 次失败必须能翻回 escalate（dsh-ago 做不到）；
  * 单一路由 + 用预估输出长度而不是 `max_tokens` 当代理；
  * prompt cache 命中按 1/10 计价、整数微美元不漂移；
  * 共享计划的去重、衰减、容量与持久化。
"""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from helix.gateway.budget import Budget, BudgetState
from helix.gateway.config import GatewayConfig
from helix.gateway.contract import ChatRequest, Message
from helix.gateway.plan import (
    CAPACITY,
    DECAY_TAU_S,
    TOP_K,
    Item,
    SharedPlan,
    overlap,
)
from helix.gateway.router import (
    OUT_TOKENS_EXTRACT,
    OUT_TOKENS_LONG,
    OUT_TOKENS_QA,
    OUT_TOKENS_SHORT,
    OUT_TOKENS_TOOLS,
    Router,
    Sprt,
    RouteDecision,
    estimate_out_tokens,
)

INC_SUCCESS = math.log(1.8)
INC_FAILURE = math.log(0.2)
LOG_A = math.log(0.9 / 0.05)
LOG_B = math.log(0.1 / 0.95)


class Clock:
    """可手动推进的时钟（秒）。"""

    def __init__(self, t: float = 0.0) -> None:
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def req(text: str = "", **kw) -> ChatRequest:
    """单条 user 消息的请求；kw 覆盖 ChatRequest 字段。"""
    kw.setdefault("messages", [Message("user", text)])
    return ChatRequest(**kw)


class FakeResolution:
    def __init__(self, hit: bool, label: str = "", sources=None, skill: str = "") -> None:
        self.hit = hit
        self.label = label
        self.sources = list(sources or [])
        self.skill = skill


class FakeLayer:
    def __init__(self, result=None, *, raises: bool = False) -> None:
        self.result = result
        self.raises = raises
        self.calls = 0

    def resolve(self, text: str):
        self.calls += 1
        if self.raises:
            raise RuntimeError("工件层故障")
        return self.result


# ================================================================ SPRT


class TestSprt(unittest.TestCase):
    def test_thresholds_and_increments(self):
        s = Sprt()
        self.assertAlmostEqual(s.inc_success, INC_SUCCESS, places=12)
        self.assertAlmostEqual(s.inc_failure, INC_FAILURE, places=12)
        self.assertAlmostEqual(s.log_a, LOG_A, places=12)
        self.assertAlmostEqual(s.log_b, LOG_B, places=12)
        self.assertEqual(s.decision, "continue")

    def test_no_decay_accepts_after_five_successes(self):
        """dsh-ago 的行为：不遗忘时 5 次成功恰好越过 A。"""
        s = Sprt(decay=1.0)
        decisions = [s.update(True) for _ in range(5)]
        self.assertEqual(decisions, ["continue"] * 4 + ["accept"])
        self.assertAlmostEqual(s.llr, 5 * INC_SUCCESS, places=12)
        self.assertGreaterEqual(s.llr, LOG_A)

    def test_no_decay_cannot_flip_back_in_three_failures(self):
        """dsh-ago 的真实缺陷：接受之后再 3 次失败仍在 CONTINUE 区间。"""
        s = Sprt(decay=1.0)
        for _ in range(5):
            s.update(True)
        decisions = [s.update(False) for _ in range(3)]
        self.assertEqual(decisions, ["continue"] * 3)
        self.assertAlmostEqual(s.llr, -1.889380, places=5)
        self.assertGreater(s.llr, LOG_B)   # 没翻回 escalate

    def test_decay_flips_back_to_escalate_after_three_failures(self):
        """验收场景：5 次成功后 3 次失败 → escalate（decay=0.95）。"""
        s = Sprt()
        self.assertEqual(s.decay, 0.95)
        for _ in range(5):
            s.update(True)
        self.assertAlmostEqual(s.llr, 2.659371, places=5)
        self.assertEqual(s.decision, "continue")   # 带遗忘后不会在第 5 次就永久 accept

        first = s.update(False)
        second = s.update(False)
        third = s.update(False)
        self.assertEqual((first, second, third), ("continue", "continue", "escalate"))
        self.assertAlmostEqual(s.llr, -2.310843, places=5)
        self.assertLessEqual(s.llr, LOG_B)

    def test_098_does_not_flip_back_in_three_failures(self):
        """为什么默认不是 0.98：同一序列 decay=0.98 仍差 0.18 翻不回来。

        这个测试把差距钉死，避免以后有人把默认值改回 0.98 却以为验收还成立。
        """
        s = Sprt(decay=0.98)
        for _ in range(5):
            s.update(True)
        self.assertAlmostEqual(s.llr, 2.823704, places=5)
        decisions = [s.update(False) for _ in range(3)]
        self.assertEqual(decisions, ["continue"] * 3)
        self.assertAlmostEqual(s.llr, -2.074744, places=5)
        self.assertGreater(s.llr, LOG_B)

    def test_long_success_run_still_reacts(self):
        """50 次成功后，带遗忘只需 8 次失败就翻回；不遗忘要 20 次。"""
        def failures_to_escalate(decay: float) -> int:
            s = Sprt(decay=decay)
            for _ in range(50):
                s.update(True)
            n = 0
            while n < 100:
                n += 1
                if s.update(False) == "escalate":
                    return n
            return n

        self.assertEqual(failures_to_escalate(0.95), 8)
        self.assertEqual(failures_to_escalate(1.0), 20)

    def test_reset(self):
        s = Sprt()
        for _ in range(5):
            s.update(True)
        s.reset()
        self.assertEqual(s.llr, 0.0)
        self.assertEqual(s.n, 0)
        self.assertEqual(s.decision, "continue")

    def test_half_life(self):
        self.assertAlmostEqual(Sprt().half_life, math.log(0.5) / math.log(0.95), places=12)
        self.assertEqual(Sprt(decay=1.0).half_life, math.inf)

    def test_validation(self):
        with self.assertRaises(ValueError):
            Sprt(p0=0.9, p1=0.5)
        with self.assertRaises(ValueError):
            Sprt(decay=0.0)
        with self.assertRaises(ValueError):
            Sprt(decay=1.5)
        with self.assertRaises(ValueError):
            Sprt(alpha=0.0)
        with self.assertRaises(ValueError):
            Sprt(p0=1.2)

    def test_update_returns_only_known_decisions(self):
        s = Sprt(decay=0.3)
        for success in (True, False, True, False, True, True):
            self.assertIn(s.update(success), ("accept", "escalate", "continue"))


# ======================================================== 输出长度预估


class TestEstimateOutTokens(unittest.TestCase):
    def test_short_classify(self):
        self.assertEqual(estimate_out_tokens(req("请把这条消息分类：投诉还是表扬")),
                         OUT_TOKENS_SHORT)

    def test_yes_no(self):
        self.assertEqual(estimate_out_tokens(req("这个做法是否可行？")), OUT_TOKENS_SHORT)

    def test_extract(self):
        self.assertEqual(estimate_out_tokens(req("从这段文本里提取姓名和金额")),
                         OUT_TOKENS_EXTRACT)

    def test_qa_default(self):
        self.assertEqual(estimate_out_tokens(req("什么是序贯概率比检验？")), OUT_TOKENS_QA)

    def test_tools(self):
        r = req("查一下明天的天气", tools=[{"type": "function", "function": {"name": "weather"}}])
        self.assertEqual(estimate_out_tokens(r), OUT_TOKENS_TOOLS)

    def test_tool_call_history(self):
        r = ChatRequest(messages=[
            Message("user", "查一下明天的天气"),
            Message("assistant", "", tool_calls=[{"id": "c1", "type": "function",
                                                  "function": {"name": "weather", "arguments": "{}"}}]),
            Message("tool", "{\"temp\": 12}", tool_call_id="c1"),
        ])
        self.assertEqual(estimate_out_tokens(r), OUT_TOKENS_TOOLS)

    def test_long_form(self):
        self.assertEqual(estimate_out_tokens(req("请详细解释一下 SPRT 的原理")), OUT_TOKENS_LONG)
        self.assertEqual(estimate_out_tokens(req("总结一下这份文档")), OUT_TOKENS_LONG)

    def test_max_tokens_is_only_an_upper_bound(self):
        # 短问答 + max_tokens=4096：仍然是 8，不会因为 4096 > 256 被推给云端。
        self.assertEqual(estimate_out_tokens(req("这条属于哪一类？", max_tokens=4096)),
                         OUT_TOKENS_SHORT)
        # 明确的长文 + max_tokens=8：输出不可能超过 8，按上界 clamp。
        self.assertEqual(estimate_out_tokens(req("详细解释一下这个算法", max_tokens=8)), 8)

    def test_max_tokens_does_not_change_long_estimate(self):
        self.assertEqual(estimate_out_tokens(req("总结这份文档", max_tokens=256)),
                         estimate_out_tokens(req("总结这份文档", max_tokens=4096)))

    def test_continuation_after_long_answer(self):
        r = ChatRequest(messages=[
            Message("user", "写一段说明"),
            Message("assistant", "x" * 500),
            Message("user", "继续"),
        ])
        self.assertEqual(estimate_out_tokens(r), OUT_TOKENS_TOOLS)

    def test_empty_request(self):
        self.assertEqual(estimate_out_tokens(ChatRequest(messages=[])), OUT_TOKENS_QA)


# ================================================================ 路由


class TestRouterPriorities(unittest.TestCase):
    def setUp(self):
        self.cfg = GatewayConfig()
        self.cfg.route_policy = "off"
        self.cfg.local_max_out_tokens = 64

    def decide(self, request=None, router=None, local_ready=True, has_cloud=True, **kw):
        request = request if request is not None else req("什么是 SPRT？")
        router = router or Router()
        return router.decide(request, self.cfg, local_ready=local_ready,
                             has_cloud=has_cloud, **kw)

    # 1. 工件层
    def test_artifact_hit_is_first(self):
        layer = FakeLayer(FakeResolution(True, "投诉", ["classify"], "classify"))
        d = self.decide(req("我要退款", force="cloud"), Router(layer))
        self.assertEqual(d.target, "artifact")
        self.assertEqual(d.label, "投诉")
        self.assertEqual(d.estimated_out_tokens, 0)
        self.assertEqual(d.meta["sources"], ["classify"])
        self.assertEqual(layer.calls, 1)

    def test_artifact_miss_falls_through(self):
        layer = FakeLayer(FakeResolution(False))
        d = self.decide(req("什么是 SPRT？"), Router(layer))
        self.assertEqual(d.target, "local")

    def test_artifact_failure_never_breaks_routing(self):
        d = self.decide(req("什么是 SPRT？"), Router(FakeLayer(raises=True)))
        self.assertEqual(d.target, "local")

    # 2. 强制
    def test_force_local_wins_over_budget(self):
        d = self.decide(req("详细解释一下", force="local"), local_ready=False,
                        budget_exhausted=True, session_over=True)
        self.assertEqual(d.target, "local")
        self.assertIn("force=local", d.reason)

    def test_force_cloud_wins_over_budget(self):
        d = self.decide(req("这是什么", force="cloud"), budget_exhausted=True)
        self.assertEqual(d.target, "cloud")
        self.assertIn("force=cloud", d.reason)

    def test_force_cloud_without_cloud_is_local(self):
        d = self.decide(req("这是什么", force="cloud"), has_cloud=False)
        self.assertEqual(d.target, "local")
        self.assertIn("无云端", d.reason)

    # 3. 无云端
    def test_no_cloud(self):
        d = self.decide(req("详细解释一下"), has_cloud=False)
        self.assertEqual(d.target, "local")
        self.assertIn("无云端", d.reason)

    # 4. 预算
    def test_budget_exhausted(self):
        d = self.decide(req("详细解释一下这个算法"), budget_exhausted=True)
        self.assertEqual(d.target, "local")
        self.assertIn("预算耗尽", d.reason)

    def test_session_over(self):
        d = self.decide(req("详细解释一下这个算法"), session_over=True)
        self.assertEqual(d.target, "local")
        self.assertIn("会话预算耗尽", d.reason)

    def test_budget_outranks_saving(self):
        d = self.decide(req("详细解释一下"), budget_exhausted=True, budget_saving=True)
        self.assertEqual(d.target, "local")
        self.assertIn("预算耗尽", d.reason)

    # 5. 省钱模式
    def test_saving_mode_prefers_local(self):
        d = self.decide(req("详细解释一下这个算法"), budget_saving=True, local_ready=True)
        self.assertEqual(d.target, "local")
        self.assertIn("省钱模式", d.reason)

    def test_saving_mode_needs_local_ready(self):
        d = self.decide(req("详细解释一下这个算法"), budget_saving=True, local_ready=False)
        self.assertEqual(d.target, "cloud")

    # 6. SPRT
    def test_sprt_marks_probe(self):
        self.cfg.route_policy = "sprt"
        d = self.decide(req("详细解释一下这个算法"))
        self.assertEqual(d.target, "local")
        self.assertTrue(d.meta.get("needs_sprt_probe"))
        self.assertEqual(d.estimated_out_tokens, OUT_TOKENS_LONG)

    def test_sprt_requires_cloud_and_local(self):
        self.cfg.route_policy = "sprt"
        d = self.decide(req("详细解释一下这个算法"), has_cloud=False)
        self.assertEqual(d.target, "local")
        self.assertFalse(d.meta.get("needs_sprt_probe"))
        d = self.decide(req("详细解释一下这个算法"), local_ready=False)
        self.assertEqual(d.target, "cloud")
        self.assertFalse(d.meta.get("needs_sprt_probe"))

    def test_sprt_outranks_length_rule(self):
        """SPRT 在长度规则之前：长输出也先本地探测。"""
        self.cfg.route_policy = "sprt"
        d = self.decide(req("详细解释一下这个算法"))
        self.assertTrue(d.meta.get("needs_sprt_probe"))
        self.cfg.route_policy = "off"
        d = self.decide(req("详细解释一下这个算法"))
        self.assertFalse(d.meta.get("needs_sprt_probe"))
        self.assertEqual(d.target, "cloud")

    # 7. 长度
    def test_length_rule(self):
        self.assertEqual(self.decide(req("这条属于哪一类？")).target, "local")       # 8
        self.assertEqual(self.decide(req("提取姓名和金额")).target, "local")         # 48
        self.assertEqual(self.decide(req("什么是 SPRT？")).target, "local")          # 64 = 阈值
        self.assertEqual(self.decide(req("查天气", tools=[{"type": "function"}])).target,
                         "cloud")                                                   # 96 > 64
        self.assertEqual(self.decide(req("详细总结这份文档")).target, "cloud")       # 160 > 64

    def test_length_rule_needs_local_ready(self):
        self.assertEqual(self.decide(req("这条属于哪一类？"), local_ready=False).target, "cloud")

    # 8. 其余
    def test_default_cloud(self):
        d = self.decide(req("详细解释一下这个算法"))
        self.assertEqual(d.target, "cloud")
        self.assertEqual(d.estimated_out_tokens, OUT_TOKENS_LONG)
        self.assertIn("云", d.reason)

    # 单一路由：流式与非流式走同一个 decide
    def test_stream_and_non_stream_share_one_route(self):
        for text in ("这条属于哪一类？", "详细解释一下这个算法"):
            a = self.decide(req(text, stream=False))
            b = self.decide(req(text, stream=True))
            self.assertEqual((a.target, a.reason), (b.target, b.reason))

    def test_decision_serializes_meta(self):
        self.cfg.route_policy = "sprt"
        d = self.decide(req("详细解释一下"))
        payload = d.to_dict()
        self.assertEqual(payload["target"], "local")
        self.assertTrue(payload["meta"]["needs_sprt_probe"])
        self.assertEqual(payload["estimated_out_tokens"], OUT_TOKENS_LONG)

    def test_router_exposes_sprt_for_probe(self):
        """server 在本地探测后用 router.sprt.update() 决定是否升级。"""
        router = Router()
        self.assertIsInstance(router.sprt, Sprt)
        self.assertEqual(router.sprt.decay, 0.95)
        for _ in range(5):
            router.sprt.update(True)
        self.assertEqual([router.sprt.update(False) for _ in range(3)],
                         ["continue", "continue", "escalate"])
        injected = Sprt(decay=0.5)
        self.assertIs(Router(sprt=injected).sprt, injected)

    def test_route_decision_is_contract_compatible(self):
        from helix.gateway.contract import RouteDecision as ContractDecision
        self.assertIsInstance(RouteDecision("local", "x"), ContractDecision)
        self.assertEqual(RouteDecision("local", "x").to_dict()["target"], "local")


# ================================================================ 预算


class TestBudgetPricing(unittest.TestCase):
    def cfg(self, **kw) -> GatewayConfig:
        c = GatewayConfig()
        c.price_in_per_m = 1.0
        c.price_out_per_m = 2.0
        for k, v in kw.items():
            setattr(c, k, v)
        return c

    def test_plain_pricing(self):
        b = Budget(self.cfg())
        usd = b.account(prompt_tokens=1_000_000, completion_tokens=0, wall_ms=10)
        self.assertAlmostEqual(usd, 1.0, places=12)
        self.assertAlmostEqual(b.used_usd, 1.0, places=12)
        self.assertEqual(b.used_tokens, 1_000_000)

    def test_cache_hit_is_one_tenth(self):
        b = Budget(self.cfg())
        usd = b.account(prompt_tokens=1_000_000, cache_hit_tokens=1_000_000)
        self.assertAlmostEqual(usd, 0.1, places=12)      # 1/10 输入价
        self.assertEqual(b.cached_prompt_tokens, 1_000_000)
        self.assertAlmostEqual(b.cache_discount_usd, 0.9, places=12)

    def test_mixed_cache_and_completion(self):
        b = Budget(self.cfg(price_in_per_m=0.27, price_out_per_m=1.10))
        usd = b.account(prompt_tokens=1000, cache_hit_tokens=400, completion_tokens=500)
        # 600*0.27 + 400*0.027 + 500*1.10 = 162 + 10.8 + 550 = 722.8 µ$ → 723 µ$
        self.assertEqual(b.used_micro_usd, 723)
        self.assertAlmostEqual(usd, 723 / 1_000_000, places=15)

    def test_cache_hit_clamped_to_prompt(self):
        b = Budget(self.cfg())
        b.account(prompt_tokens=100, cache_hit_tokens=500)
        self.assertEqual(b.used_micro_usd, 10)   # 全部按命中算，不出现负的 miss

    def test_integer_micro_usd_no_drift(self):
        """逐笔累加整数微美元：1000 笔后仍是精确值（浮点会漂）。"""
        b = Budget(self.cfg(price_in_per_m=0.27, price_out_per_m=1.10))
        for _ in range(1000):
            b.account(prompt_tokens=10, completion_tokens=5)
        self.assertEqual(b.used_micro_usd, 8 * 1000)      # round(2.7+5.5)=8 µ$/笔
        self.assertEqual(b.used_usd, 0.008)               # 精确相等，不是 almost
        self.assertEqual(b.state().used_usd, 0.008)

    def test_session_accounting_is_integer_too(self):
        b = Budget(self.cfg(price_in_per_m=0.27, price_out_per_m=1.10))
        for _ in range(100):
            b.account(prompt_tokens=10, completion_tokens=5, session="s1")
        tokens, usd, wall = b.session_usage("s1")
        self.assertEqual(tokens, 1500)
        self.assertEqual(usd, 0.0008)
        self.assertEqual(b.state("s1").session_tokens, 1500)
        self.assertEqual(b.state("s1").session_usd, 0.0008)
        self.assertEqual(b.state("other").session_tokens, 0)


class TestBudgetThresholds(unittest.TestCase):
    def cfg(self, **kw) -> GatewayConfig:
        c = GatewayConfig()
        c.price_in_per_m = 1.0
        c.price_out_per_m = 1.0
        c.budget_usd = 1.0
        for k, v in kw.items():
            setattr(c, k, v)
        return c

    def test_saving_at_ninety_percent(self):
        b = Budget(self.cfg())
        b.account(prompt_tokens=0, completion_tokens=900_000)
        st = b.state()
        self.assertAlmostEqual(st.used_usd, 0.9, places=12)
        self.assertTrue(st.saving)
        self.assertFalse(st.exhausted)

    def test_exhausted_at_hundred_percent(self):
        b = Budget(self.cfg())
        b.account(prompt_tokens=0, completion_tokens=900_000)
        b.account(prompt_tokens=0, completion_tokens=100_000)
        st = b.state()
        self.assertAlmostEqual(st.used_usd, 1.0, places=12)
        self.assertTrue(st.exhausted)
        self.assertFalse(st.saving)

    def test_below_ninety_does_not_throttle(self):
        b = Budget(self.cfg())
        b.account(prompt_tokens=0, completion_tokens=899_000)
        st = b.state()
        self.assertFalse(st.saving)
        self.assertFalse(st.exhausted)

    def test_token_budget_thresholds(self):
        b = Budget(self.cfg(budget_usd=0.0, budget_tokens=100))
        b.account(prompt_tokens=90, completion_tokens=0)
        self.assertTrue(b.state().saving)
        b.account(prompt_tokens=10, completion_tokens=0)
        self.assertTrue(b.state().exhausted)

    def test_wall_budget(self):
        b = Budget(self.cfg(budget_usd=0.0, budget_wall_ms=1000))
        b.account(prompt_tokens=0, completion_tokens=0, wall_ms=900)
        self.assertTrue(b.state().saving)
        b.account(wall_ms=100)
        self.assertTrue(b.state().exhausted)

    def test_no_budget_never_exhausted(self):
        b = Budget(self.cfg(budget_usd=0.0))
        b.account(prompt_tokens=0, completion_tokens=10**9)
        st = b.state()
        self.assertFalse(st.exhausted)
        self.assertFalse(st.saving)

    def test_state_fields(self):
        b = Budget(self.cfg())
        b.account(prompt_tokens=10, completion_tokens=5, wall_ms=7, session="s")
        st = b.state("s")
        self.assertIsInstance(st, BudgetState)
        self.assertEqual(st.used_tokens, 15)
        self.assertEqual(st.used_wall_ms, 7)
        self.assertEqual(st.session_tokens, 15)
        self.assertEqual(st.session_usd, st.used_usd)
        for name in ("exhausted", "saving", "used_tokens", "used_usd",
                     "used_wall_ms", "session_tokens", "session_usd"):
            self.assertTrue(hasattr(st, name))

    def test_session_over(self):
        b = Budget(self.cfg(budget_usd=0.0, budget_tokens=100))
        b.account(prompt_tokens=100, completion_tokens=0, session="s1")
        self.assertTrue(b.session_over("s1"))
        self.assertFalse(b.session_over("s2"))
        self.assertTrue(b.state("s2").exhausted)   # 全局已耗尽

    def test_state_exposes_session_over(self):
        b = Budget(self.cfg(budget_usd=0.0, budget_tokens=100))
        b.account(prompt_tokens=50, completion_tokens=0, session="s1")
        self.assertFalse(b.state("s1").session_over)
        b.account(prompt_tokens=50, completion_tokens=0, session="s1")
        self.assertTrue(b.state("s1").session_over)
        self.assertFalse(b.state("s2").session_over)

    def test_reset(self):
        b = Budget(self.cfg())
        b.account(prompt_tokens=100, completion_tokens=100, session="s")
        b.reset()
        st = b.state("s")
        self.assertEqual((st.used_tokens, st.session_tokens), (0, 0))
        self.assertEqual((st.used_usd, st.session_usd), (0.0, 0.0))
        self.assertEqual(b.cached_prompt_tokens, 0)


class TestBudgetBucket(unittest.TestCase):
    def test_bucket_refills(self):
        clock = Clock(0.0)
        cfg = GatewayConfig()
        cfg.tokens_per_min = 60        # 容量 120，速率 1 tok/s
        b = Budget(cfg, clock=clock)
        self.assertTrue(b.bucket_allow(100))          # 满桶 120
        self.assertFalse(b.bucket_allow(50))          # 剩 20
        self.assertTrue(b.bucket_allow(20))           # 正好 20
        clock.advance(30)                             # 30 秒 → 补 30
        self.assertTrue(b.bucket_allow(30))
        self.assertFalse(b.bucket_allow(1))

    def test_bucket_denial_does_not_consume(self):
        clock = Clock(0.0)
        cfg = GatewayConfig()
        cfg.tokens_per_min = 60
        b = Budget(cfg, clock=clock)
        self.assertFalse(b.bucket_allow(10_000))      # 超过容量，永远不可能
        self.assertTrue(b.bucket_allow(120))          # 桶没被扣

    def test_bucket_unlimited(self):
        b = Budget(GatewayConfig())
        self.assertTrue(b.bucket_allow(10**9))

    def test_bucket_now_ms_override(self):
        cfg = GatewayConfig()
        cfg.tokens_per_min = 60
        b = Budget(cfg, clock=Clock(0.0))
        self.assertTrue(b.bucket_allow(120))
        self.assertFalse(b.bucket_allow(1))
        self.assertTrue(b.bucket_allow(10, now_ms=10_000.0))   # 10 秒补 10

    def test_reset_refills_bucket(self):
        cfg = GatewayConfig()
        cfg.tokens_per_min = 60
        b = Budget(cfg, clock=Clock(0.0))
        b.bucket_allow(120)
        self.assertFalse(b.bucket_allow(1))
        b.reset()
        self.assertTrue(b.bucket_allow(120))


# ================================================================ 共享计划


class TestSharedPlan(unittest.TestCase):
    def setUp(self):
        self.clock = Clock(1000.0)
        self.plan = SharedPlan(clock=self.clock)

    def test_constants(self):
        self.assertEqual(SharedPlan.DECAY_TAU_S, 6 * 3600)
        self.assertEqual(CAPACITY, 32)
        self.assertEqual(TOP_K, 8)
        self.assertEqual(DECAY_TAU_S, 6 * 3600)

    def test_add_and_text(self):
        self.plan.add("goal", "实现单一路由")
        self.plan.add("todo", "写测试")
        lines = self.plan.list()
        self.assertEqual(len(lines), 2)
        self.assertIn("[goal] 实现单一路由", lines)
        self.assertIn("[todo] 写测试", lines)
        self.assertEqual(self.plan.text(), "\n".join(lines))
        self.assertEqual(len(self.plan), 2)

    def test_empty_text_ignored(self):
        self.plan.add("goal", "   ")
        self.plan.add("goal", "")
        self.assertEqual(len(self.plan), 0)

    def test_empty_kind_falls_back(self):
        self.plan.add("", "无类型条目")
        self.assertEqual(self.plan.top()[0].kind, "note")

    def test_dedupe_by_charset_overlap(self):
        self.plan.add("goal", "实现单一路由")
        self.assertGreater(overlap("实现单一路由", "实现单一路由！"), 0.82)
        self.plan.add("goal", "实现单一路由！")
        self.assertEqual(len(self.plan), 1)
        self.assertAlmostEqual(self.plan.top()[0].score, 2.0, places=9)   # 1 + 命中加分

    def test_dedupe_updates_timestamp(self):
        self.plan.add("goal", "实现单一路由")
        self.clock.advance(3600)
        self.plan.add("goal", "实现单一路由！")
        self.assertAlmostEqual(self.plan.top()[0].ts, self.clock.t, places=6)
        # 时间被刷新 + 分数加分：old 先衰减 1 小时再加 1.0，新 ts 使生效分数等于它
        self.assertAlmostEqual(self.plan.top()[0].score,
                               1.0 + math.exp(-3600 / SharedPlan.DECAY_TAU_S),
                               places=9)

    def test_distinct_items_not_merged(self):
        self.plan.add("goal", "实现单一路由")
        self.plan.add("goal", "写预算账本")
        self.assertEqual(len(self.plan), 2)

    def test_decay_is_lazy(self):
        self.plan.add("goal", "实现单一路由")
        self.assertAlmostEqual(self.plan.top()[0].score, 1.0, places=9)
        self.clock.advance(SharedPlan.DECAY_TAU_S)
        self.assertAlmostEqual(self.plan.top()[0].score, math.exp(-1.0), places=9)

    def test_decay_changes_order(self):
        self.plan.add("old", "旧计划")
        self.clock.advance(SharedPlan.DECAY_TAU_S * 3)
        self.plan.add("new", "新计划")
        self.assertEqual(self.plan.top()[0].text, "新计划")
        self.assertAlmostEqual(self.plan.top()[1].score, math.exp(-3.0), places=9)

    def test_top_k(self):
        for i in range(10):
            self.plan.add("todo", f"条目{i}")
        self.assertEqual(len(self.plan.top(3)), 3)
        self.assertEqual(len(self.plan.list()), TOP_K)
        self.assertEqual(self.plan.top(0), [])
        self.assertEqual(len(self.plan.top(100)), 10)

    def test_capacity_evicts_lowest(self):
        alphabet = "abcdefghijklmnopqrstuvwxyz0123456789!@#$%^&*()-_=+[]{}"
        texts = [alphabet[i:i + 4] for i in range(CAPACITY + 8)]
        # 相邻条目字符集重叠 3/5 = 0.6 < 0.82，不会被当成重复
        self.assertLess(overlap(texts[0], texts[1]), 0.82)
        for i, text in enumerate(texts):
            self.clock.advance(1)
            self.plan.add("todo", text)
        self.assertEqual(len(self.plan), CAPACITY)
        kept = {it.text for it in self.plan.top(CAPACITY)}
        self.assertIn(texts[-1], kept)
        self.assertNotIn(texts[0], kept)

    def test_clear(self):
        self.plan.add("goal", "实现单一路由")
        self.plan.clear()
        self.assertEqual(len(self.plan), 0)
        self.assertEqual(self.plan.text(), "")

    def test_save_and_load(self):
        self.plan.add("goal", "实现单一路由")
        self.clock.advance(60)
        self.plan.add("todo", "写测试")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.json"
            self.plan.save(path)
            self.assertTrue(path.exists())
            loaded = SharedPlan(clock=self.clock)
            n = loaded.load(path)
            self.assertEqual(n, 2)
            self.assertEqual(loaded.list(), self.plan.list())
            self.assertAlmostEqual(loaded.top()[0].score, self.plan.top()[0].score, places=9)

    def test_load_missing_or_broken(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nope.json"
            self.assertEqual(self.plan.load(path), 0)
            self.assertEqual(len(self.plan), 0)
            bad = Path(tmp) / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            self.assertEqual(self.plan.load(bad), 0)

    def test_load_replaces_content(self):
        self.plan.add("goal", "实现单一路由")
        with tempfile.TemporaryDirectory() as tmp:
            other = SharedPlan(clock=self.clock)
            other.add("todo", "完全不同的计划")
            path = other.save(Path(tmp) / "p.json")
            self.plan.load(path)
            self.assertEqual(len(self.plan), 1)
            self.assertEqual(self.plan.top()[0].text, "完全不同的计划")

    def test_item_roundtrip(self):
        it = Item("goal", "实现单一路由", 2.5, 1234.5)
        back = Item.from_dict(it.to_dict())
        self.assertEqual(back, it)


# ====================================================== 路由 + 预算 联动


class TestRouterBudgetIntegration(unittest.TestCase):
    def test_saving_then_exhausted_route(self):
        cfg = GatewayConfig()
        cfg.route_policy = "off"
        cfg.price_in_per_m = 1.0
        cfg.price_out_per_m = 1.0
        cfg.budget_usd = 1.0
        cfg.local_max_out_tokens = 64
        budget = Budget(cfg)
        router = Router()
        long_req = req("详细解释一下这个算法")

        st = budget.state()
        d = router.decide(long_req, cfg, local_ready=True, has_cloud=True,
                          budget_exhausted=st.exhausted, budget_saving=st.saving)
        self.assertEqual(d.target, "cloud")

        budget.account(prompt_tokens=0, completion_tokens=900_000)
        st = budget.state()
        self.assertTrue(st.saving)
        d = router.decide(long_req, cfg, local_ready=True, has_cloud=True,
                          budget_exhausted=st.exhausted, budget_saving=st.saving)
        self.assertEqual(d.target, "local")
        self.assertIn("省钱模式", d.reason)

        budget.account(prompt_tokens=0, completion_tokens=100_000)
        st = budget.state()
        self.assertTrue(st.exhausted)
        d = router.decide(long_req, cfg, local_ready=False, has_cloud=True,
                          budget_exhausted=st.exhausted, budget_saving=st.saving,
                          session_over=budget.session_over())
        self.assertEqual(d.target, "local")
        self.assertIn("预算耗尽", d.reason)


if __name__ == "__main__":
    unittest.main()
