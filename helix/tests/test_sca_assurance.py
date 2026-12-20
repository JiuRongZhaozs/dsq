"""保证层（`sca.assurance`）：覆盖率是**第一目标**，token 是第二目标。

背景：`facts`/`plan`/`memory` 花 token 换的是质量（事实在场、计划可见、记忆召回），
在 token 口径下永远是净亏，会被 `compose` 的净亏规则永久判死。做法是词法序：

    第一目标：满足 `required` 覆盖率下限（保证层）
    第二目标：在剩余预算下最大化 token 净收益（compose）

这样不需要给"一次召回值多少 token"编汇率——那笔账谁答都是拍。

跑法（从 /root/444）:
    python3 -m unittest helix.tests.test_sca_assurance -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from helix.gateway.sca.assurance import select_assurance  # noqa: E402
from helix.gateway.sca.kinds import Cost, TileKind, TileMeta  # noqa: E402


def quality(name: str, *, assures: tuple[str, ...], coverage: float,
            tokens: float, group: str = "") -> TileMeta:
    """一个"花 token 换覆盖率"的瓦片（gain 记 0 或负，反正 token 口径下它不赚）。"""
    return TileMeta(name=name, kind=TileKind.FETCH, gain=0.0,
                    cost=Cost(tokens=tokens), assures=assures,
                    coverage_gain=coverage, exclusive_group=group)


class AssuranceBasicTest(unittest.TestCase):
    def test_no_requirement_selects_nothing(self):
        """没有保证需求 → 不乱选（保证层默认不动任何东西）。"""
        mem = quality("memory", assures=("recall",), coverage=0.7, tokens=120)
        plan = select_assurance([mem], required=(), budget_tokens=10_000)
        self.assertEqual(plan.names, [])
        self.assertEqual(plan.cost_tokens, 0.0)

    def test_picks_tile_that_assures_required_capability(self):
        mem = quality("memory", assures=("recall",), coverage=0.7, tokens=120)
        other = quality("noise", assures=("unrelated",), coverage=0.9, tokens=1)
        plan = select_assurance([mem, other], required=("recall",),
                                budget_tokens=1000)
        self.assertEqual(plan.names, ["memory"])
        self.assertAlmostEqual(plan.coverage["recall"], 0.7)
        self.assertNotIn("noise", plan.names)

    def test_tile_without_assures_is_never_selected(self):
        plain = TileMeta(name="plain", kind=TileKind.FORM, gain=100.0)
        plan = select_assurance([plain], required=("recall",), budget_tokens=9e9)
        self.assertEqual(plan.names, [])

    def test_budget_exhaustion_is_explained(self):
        mem = quality("memory", assures=("recall",), coverage=0.7, tokens=120)
        plan = select_assurance([mem], required=("recall",), budget_tokens=50)
        self.assertEqual(plan.names, [])
        self.assertEqual(plan.cost_tokens, 0.0)   # 一个都没买成，不该记账
        why = plan.explain("memory")
        self.assertIn("跳过", why)
        self.assertIn("剩余预算", why)


class AssuranceGreedyTest(unittest.TestCase):
    def test_cheaper_per_coverage_wins_first(self):
        """密度 = 覆盖率 / token：便宜的先上。"""
        cheap = quality("cheap", assures=("recall",), coverage=0.5, tokens=10)
        pricey = quality("pricey", assures=("facts_present",), coverage=0.9, tokens=900)
        plan = select_assurance([pricey, cheap],
                                required=("recall", "facts_present"),
                                budget_tokens=20)
        self.assertIn("cheap", plan.names)
        self.assertNotIn("pricey", plan.names)

    def test_zero_cost_tile_is_free_and_taken_first(self):
        free = quality("free", assures=("recall",), coverage=0.5, tokens=0.0)
        paid = quality("paid", assures=("recall",), coverage=0.7, tokens=50)
        plan = select_assurance([paid, free], required=("recall",),
                                budget_tokens=0)
        self.assertEqual(plan.names, ["free"])

    def test_coverage_is_max_not_sum(self):
        """两个瓦片保证同一项能力 → 覆盖率取 max，不能相加成 1.2。"""
        a = quality("a", assures=("recall",), coverage=0.6, tokens=10)
        b = quality("b", assures=("recall",), coverage=0.5, tokens=10)
        plan = select_assurance([a, b], required=("recall",), budget_tokens=100)
        self.assertLessEqual(plan.coverage["recall"], 1.0)
        self.assertAlmostEqual(plan.coverage["recall"], 0.6)
        # b 的边际增量 <= 0（0.5 < 0.6）→ 不该为它再花 token
        self.assertEqual(plan.names, ["a"])

    def test_stops_once_target_reached(self):
        """有下限且已达标 → 不再为同一能力多花 token。"""
        a = quality("a", assures=("recall",), coverage=0.8, tokens=10)
        b = quality("b", assures=("recall",), coverage=0.8, tokens=10)
        plan = select_assurance([a, b], required=("recall",),
                                budget_tokens=100, min_coverage=0.8)
        self.assertEqual(plan.names, ["a"])
        self.assertEqual(plan.unmet, [])

    def test_unmet_reported_when_floor_not_achievable(self):
        a = quality("a", assures=("recall",), coverage=0.4, tokens=10)
        plan = select_assurance([a], required=("recall",),
                                budget_tokens=100, min_coverage=0.9)
        self.assertEqual(plan.names, ["a"])
        self.assertEqual(plan.unmet, ["recall"])
        self.assertTrue(any("未达标" in w for _n, w in plan.reasons))

    def test_two_capabilities_picked_in_density_order(self):
        facts = quality("facts", assures=("facts_present",), coverage=0.6, tokens=20)
        mem = quality("memory", assures=("recall",), coverage=0.7, tokens=120)
        plan = select_assurance([facts, mem],
                                required=("recall", "facts_present"),
                                budget_tokens=150)
        self.assertEqual(plan.names, ["facts", "memory"])   # 0.03 vs 0.0058
        self.assertAlmostEqual(plan.coverage["recall"], 0.7)
        self.assertAlmostEqual(plan.cost_tokens, 140.0)


class BuiltinAssuranceTest(unittest.TestCase):
    """内置声明：`facts`/`plan`/`memory` 各自保证一项能力。"""

    def test_builtin_tiles_declare_assures(self):
        from helix.gateway.sca.adapters import METAS
        for name, cap in (("facts", "facts_present"), ("plan", "plan_visible"),
                          ("memory", "recall")):
            self.assertIn(cap, METAS[name].assures, name)
            self.assertGreater(METAS[name].coverage_gain, 0.0, name)

    def test_builtin_selection_under_real_budget(self):
        from helix.gateway.sca.adapters import METAS
        plan = select_assurance(METAS.values(), required=("recall",),
                                budget_tokens=256)
        self.assertEqual(plan.names, ["memory"])
        self.assertAlmostEqual(plan.coverage["recall"], 0.7)

    def test_gateway_reports_assurance_in_stats(self):
        """网关必须把保证层的结论写进 `sca_stats`（可观测，不静默）。"""
        from helix.gateway.config import GatewayConfig
        from helix.gateway.contract import ChatRequest
        from helix.gateway.router import RouteDecision
        from helix.gateway.server import Gateway

        cfg = GatewayConfig(cloud_url="https://x/v1", cache_enabled=False,
                            context_mode="direct", route_policy="off",
                            memory_enabled=False, sca_enabled=True,
                            sca_mode="auto", mode="frugal",
                            sca_token_budget=2000.0)
        gw = Gateway(cfg, artifact_layer=None)
        gw.cfg = cfg
        req = ChatRequest.from_dict({"messages": [
            {"role": "system", "content": "你是助手"},
            {"role": "user", "content": "[log] ok\n" * 200},
            {"role": "user", "content": "总结"}], "max_tokens": 64})
        gw._build_body(req, RouteDecision("cloud", "cloud"))
        self.assertIn("assurance", gw.sca_stats)
        block = gw.sca_stats["assurance"]
        self.assertEqual(block["required"], ["recall"])
        self.assertIn("coverage", block)
        self.assertIn("cost_tokens", block)


if __name__ == "__main__":
    unittest.main()
