"""覆盖率未达标时的升级决策：`unmet` 必须变成**行动**，不是只报警。

背景：`assurance` 会算出"必需上下文覆盖没达标"，但早期只把它写进 stats，
请求照样发云端——一个明知上下文不够的回答比慢一点更糟，模型会自信地编。

四个动作：`ignore` / `widen` / `local` / `refuse`。默认 `widen`（先补救、
再降级留痕），`local`/`refuse` 才是严格模式。

跑法（从 /root/444）:
    python3 -m unittest helix.tests.test_sca_escalation -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from helix.gateway.config import GatewayConfig  # noqa: E402
from helix.gateway.contract import ChatRequest  # noqa: E402
from helix.gateway.sca.assurance import AssurancePlan  # noqa: E402
from helix.gateway.sca.escalation import (  # noqa: E402
    EscalationPolicy,
    UnmetAction,
    decide,
    parse_action,
)
from helix.gateway.sca.adapters import METAS  # noqa: E402
from helix.gateway.sca.assurance import select_assurance  # noqa: E402
from helix.gateway.server import Gateway  # noqa: E402


def plan(*, coverage: dict[str, float], unmet: tuple[str, ...]) -> AssurancePlan:
    return AssurancePlan(names=[], coverage=dict(coverage), unmet=list(unmet))


class DecideTest(unittest.TestCase):
    def test_met_coverage_does_nothing(self):
        esc = decide(plan(coverage={"recall": 0.8}, unmet=()),
                     policy=EscalationPolicy(), budget=100)
        self.assertIs(esc.action, UnmetAction.IGNORE)
        self.assertFalse(esc.blocked)
        self.assertFalse(esc.degraded)      # 达标 → 不算降级
        self.assertIn("达标", esc.reason)

    def test_unmet_widens_budget_on_first_round(self):
        esc = decide(plan(coverage={"recall": 0.0}, unmet=("recall",)),
                     policy=EscalationPolicy(widen_factor=2.5), budget=100,
                     widen_round=0)
        self.assertIs(esc.action, UnmetAction.WIDEN)
        self.assertAlmostEqual(esc.widened_budget, 250.0)
        self.assertFalse(esc.blocked)

    def test_widen_gives_up_after_max_rounds_but_marks_degraded(self):
        esc = decide(plan(coverage={"recall": 0.0}, unmet=("recall",)),
                     policy=EscalationPolicy(max_widen_rounds=1), budget=100,
                     widen_round=1)
        self.assertIs(esc.action, UnmetAction.IGNORE)
        self.assertTrue(esc.degraded)       # 补不上了，但必须留痕
        self.assertFalse(esc.blocked)
        self.assertIn("degraded", esc.reason)

    def test_local_blocks_cloud(self):
        esc = decide(plan(coverage={"recall": 0.2}, unmet=("recall",)),
                     policy=EscalationPolicy(action=UnmetAction.LOCAL), budget=100)
        self.assertIs(esc.action, UnmetAction.LOCAL)
        self.assertTrue(esc.blocked)

    def test_refuse_blocks_and_names_missing_capability(self):
        esc = decide(plan(coverage={"recall": 0.1, "facts_present": 0.0},
                          unmet=("recall", "facts_present")),
                     policy=EscalationPolicy(action=UnmetAction.REFUSE), budget=100)
        self.assertIs(esc.action, UnmetAction.REFUSE)
        self.assertTrue(esc.blocked)
        self.assertIn("recall", esc.reason)
        self.assertIn("facts_present", esc.reason)

    def test_ignore_is_explicit_not_silent(self):
        esc = decide(plan(coverage={"recall": 0.1}, unmet=("recall",)),
                     policy=EscalationPolicy(action=UnmetAction.IGNORE), budget=100)
        self.assertIs(esc.action, UnmetAction.IGNORE)
        self.assertTrue(esc.degraded)
        self.assertIn("忽略", esc.reason)


class ParseActionTest(unittest.TestCase):
    def test_aliases(self):
        self.assertIs(parse_action("reject"), UnmetAction.REFUSE)
        self.assertIs(parse_action("retry"), UnmetAction.WIDEN)
        self.assertIs(parse_action("none"), UnmetAction.IGNORE)
        self.assertIs(parse_action(UnmetAction.LOCAL), UnmetAction.LOCAL)

    def test_unknown_falls_back_to_widen_not_ignore(self):
        """拼错时不能静默忽略——退回"先补救"是更安全的默认。"""
        self.assertIs(parse_action("bogus"), UnmetAction.WIDEN)
        self.assertIs(parse_action(None), UnmetAction.WIDEN)

    def test_policy_from_config(self):
        cfg = GatewayConfig(sca_unmet_action="refuse",
                            sca_assurance_widen_factor=3.0,
                            sca_assurance_max_widen_rounds=2)
        pol = EscalationPolicy.from_config(cfg)
        self.assertIs(pol.action, UnmetAction.REFUSE)
        self.assertAlmostEqual(pol.widen_factor, 3.0)
        self.assertEqual(pol.max_widen_rounds, 2)


def _gateway(**kw) -> Gateway:
    base = dict(cloud_url="https://x/v1", cache_enabled=False,
                context_mode="direct", route_policy="off", memory_enabled=False,
                sca_enabled=True, sca_mode="auto", mode="frugal")
    base.update(kw)
    cfg = GatewayConfig(**base)
    gw = Gateway(cfg, artifact_layer=None)
    gw.cfg = cfg
    return gw


def _req() -> ChatRequest:
    return ChatRequest.from_dict({"messages": [
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "[log] ok\n" * 200},
        {"role": "user", "content": "总结"}], "max_tokens": 64})


class GatewayEscalationTest(unittest.TestCase):
    def test_refuse_prevents_cloud_call(self):
        """`refuse` 必须在**发上游之前**就拦下（不能先花钱再拒）。"""
        gw = _gateway(sca_token_budget=10.0, sca_unmet_action="refuse",
                      sca_assurance_min_coverage=0.9, sca_assurance_budget=10.0)
        gw._build_body(_req(), None)         # 触发 SCA + 保证层 + 升级
        self.assertIsNotNone(gw.sca_escalation)
        self.assertTrue(gw.sca_escalation.blocked)
        r = gw._run_cloud(_req())
        self.assertIsNotNone(r)
        self.assertFalse(r.ok)
        self.assertIn("覆盖不足", r.error or "")

    def test_local_returns_none_so_cascade_falls_back(self):
        gw = _gateway(sca_token_budget=10.0, sca_unmet_action="local",
                      sca_assurance_min_coverage=0.9, sca_assurance_budget=10.0)
        gw._build_body(_req(), None)
        self.assertIsNotNone(gw.sca_escalation)
        self.assertTrue(gw.sca_escalation.blocked)
        self.assertIsNone(gw._run_cloud(_req()))

    def test_widen_applies_both_remedies_in_order(self):
        """补救链：先 `retrieval`（便宜）再 `budget`；两者都要被真的执行。

        早期只按"轮数"计，便宜的 retrieval 一旦应用就吃掉了唯一一轮，
        budget 永远轮不到。
        """
        # 必须开记忆：否则"扩大检索"无事可做，只会走 budget（那是正确降级）
        gw = _gateway(sca_token_budget=400.0, sca_unmet_action="widen",
                      sca_assurance_min_coverage=0.9, sca_assurance_budget=50.0,
                      sca_assurance_widen_factor=4.0, memory_enabled=True)
        gw._build_body(_req(), None)
        block = gw.sca_stats["assurance"]
        self.assertEqual(block["remedies"], ["retrieval", "budget"])
        self.assertIn("escalation", gw.sca_stats)

    def test_memory_needs_retrieval_evidence(self):
        """没开记忆（无检索证据）时，`memory` 不该声称能保证 recall。

        覆盖率必须是**证据驱动**的：这一轮什么都没检索到却声称 0.7 是自欺。
        """
        gw = _gateway(sca_token_budget=200.0, sca_unmet_action="widen",
                      sca_assurance_min_coverage=0.5, sca_assurance_budget=200.0,
                      memory_enabled=False)
        gw._build_body(_req(), None)
        block = gw.sca_stats["assurance"]
        self.assertEqual(block["evidence"]["recall"], 0.0)
        self.assertNotIn("memory", block["selected"])

    def test_memory_selected_when_retrieval_has_evidence(self):
        gw = _gateway(sca_token_budget=400.0, sca_unmet_action="widen",
                      sca_assurance_min_coverage=0.5, sca_assurance_budget=200.0,
                      memory_enabled=True)
        gw._build_body(_req(), None)
        block = gw.sca_stats["assurance"]
        self.assertEqual(block["evidence"]["recall"], 1.0)
        self.assertIn("memory", block["selected"])
        self.assertGreaterEqual(block["coverage"]["recall"], 0.5)

    def test_unachievable_floor_is_reported_as_warning(self):
        """下限高于任何瓦片能保证的上限 → 必须报"不可达"，而不是永久降级。"""
        from helix.gateway.sca.adapters import METAS
        p = select_assurance(METAS.values(), required=("recall",),
                             budget_tokens=500, min_coverage=0.99,
                             evidence={"recall": 1.0})
        self.assertTrue(p.warnings)
        self.assertIn("不可达", p.warnings[0])
        self.assertAlmostEqual(p.achievable["recall"], 0.7)

    def test_escalation_block_is_observable_in_stats(self):
        gw = _gateway(sca_token_budget=10.0, sca_unmet_action="refuse",
                      sca_assurance_min_coverage=0.9, sca_assurance_budget=10.0)
        gw._build_body(_req(), None)
        esc = gw.sca_stats["escalation"]
        self.assertEqual(esc["action"], "refuse")
        self.assertTrue(esc["blocked"])
        self.assertIn("reason", esc)

    def test_builtin_assurance_meets_floor_when_budget_allows(self):
        """预算充足时不该误报未达标（否则升级逻辑会误伤正常请求）。"""
        p = select_assurance(METAS.values(), required=("recall",),
                             budget_tokens=500.0, min_coverage=0.6)
        self.assertEqual(p.unmet, [])
        esc = decide(p, policy=EscalationPolicy(), budget=500.0)
        self.assertFalse(esc.blocked)
        self.assertFalse(esc.degraded)


class DegradedExportTest(unittest.TestCase):
    """`degraded` 必须能被调用方看见——只写进 stats 等于没告诉任何人。"""

    def test_headers_map_from_assurance(self):
        from helix.gateway.server import _headers_from
        h = _headers_from({"degraded": True, "unmet": ["recall", "facts_present"],
                           "coverage": {"recall": 0.0, "facts_present": 0.5}})
        self.assertEqual(h["X-Helix-Degraded"], "1")
        self.assertEqual(h["X-Helix-Unmet"], "recall,facts_present")
        self.assertEqual(h["X-Helix-Coverage"], "facts_present=0.50,recall=0.00")

    def test_no_headers_when_healthy(self):
        from helix.gateway.server import _headers_from
        self.assertEqual(_headers_from({"coverage": {"recall": 0.9}}), {})
        self.assertEqual(_headers_from({}), {})

    def test_assurance_meta_reports_degraded(self):
        gw = _gateway(sca_token_budget=10.0, sca_unmet_action="ignore",
                      sca_assurance_min_coverage=0.9, sca_assurance_budget=10.0)
        gw._build_body(_req(), None)
        meta = gw.assurance_meta()
        self.assertTrue(meta["degraded"])
        self.assertEqual(meta["unmet"], ["recall"])
        self.assertEqual(meta["action"], "ignore")
        self.assertIn("reason", meta)

    def test_failure_response_keeps_meta(self):
        """失败响应也要带 `_meta`（否则"缺哪项能力"在错误里看不到）。"""
        from helix.gateway.contract import ChatResponse
        d = ChatResponse(ok=False, routed="cloud",
                         error="覆盖不足", meta={"assurance": {"degraded": True}}
                         ).to_dict()
        self.assertFalse(d["ok"])
        self.assertEqual(d["_meta"]["assurance"]["degraded"], True)

    def test_success_meta_includes_assurance(self):
        from helix.gateway.contract import ChatResponse
        d = ChatResponse(ok=True, body={"choices": []}, routed="cloud",
                         meta={"assurance": {"degraded": True,
                                             "unmet": ["recall"]}}).to_dict()
        self.assertTrue(d["_meta"]["assurance"]["degraded"])


class RetrievalRemedyTest(unittest.TestCase):
    """补救里的"放宽检索"到底能松到什么程度——以及哪里是硬边界。"""

    def test_thresholds_are_real_knobs(self):
        """阈值确实是可调的：严格到 0.99 会拦住，放宽后能取到。"""
        from helix.gateway.memory import MemoryOS
        m = MemoryOS()
        m.add_turn("s", [{"role": "user",
                          "content": "接口字段命名要跟后端再对一次。"}])
        self.assertEqual(m.retrieve_text("接口字段", min_relevance=0.99), "")
        self.assertIn("接口字段", m.retrieve_text("接口字段", min_score=0.0,
                                                  min_relevance=0.0))

    def test_zero_overlap_is_a_hard_floor(self):
        """完全没有字面重叠时，**任何阈值放宽都救不回来**。

        `overlap_chars >= 2` 是防噪底闸，不该被补救链松掉：松掉它就不是补救，
        而是往上下文里塞无关内容。这意味着一类"记忆明明有、就是检索不到"的
        情况**不是阈值问题**，需要的是语义检索而不是更松的门槛。
        """
        from helix.gateway.memory import MemoryOS
        m = MemoryOS()
        m.add_turn("s", [{"role": "user",
                          "content": "接口字段命名要跟后端再对一次。"}])
        self.assertEqual(m.retrieve_text("Zephyr-9917", min_score=0.0,
                                         min_relevance=0.0), "")


class ConfigConsistencyTest(unittest.TestCase):
    """保证层配置的一致性必须在**启动期**就查出来。

    这是"capability 与 assurance 各写一份必需能力声明"问题的实际解法：
    两条轴不可比（操作面 vs 上下文覆盖），所以不合并结构，而是让不一致
    无法悄悄存在——声明了没人能保证的能力，会让系统永久降级而没人知道为什么。
    """

    def test_default_config_is_valid(self):
        self.assertEqual(GatewayConfig().validate(), [])

    def test_required_capability_must_have_a_declaring_tile(self):
        problems = GatewayConfig(
            sca_assurance_required=("nonexistent_cap",)).validate()
        self.assertTrue(problems)
        self.assertIn("nonexistent_cap", problems[0])
        self.assertIn("永久降级", problems[0])

    def test_builtin_capabilities_are_accepted(self):
        for cap in ("recall", "facts_present", "plan_visible"):
            self.assertEqual(
                GatewayConfig(sca_assurance_required=(cap,)).validate(), [], cap)

    def test_unmet_action_must_be_known(self):
        problems = GatewayConfig(sca_unmet_action="bogus").validate()
        self.assertTrue(any("sca_unmet_action" in p for p in problems))

    def test_min_coverage_range(self):
        self.assertTrue(GatewayConfig(sca_assurance_min_coverage=1.5).validate())
        self.assertTrue(GatewayConfig(sca_assurance_min_coverage=-0.1).validate())

    def test_cache_hit_rate_range(self):
        self.assertTrue(GatewayConfig(sca_cache_hit_rate=1.2).validate())
        self.assertTrue(GatewayConfig(sca_cache_hit_rate=-0.1).validate())


if __name__ == "__main__":
    unittest.main()
