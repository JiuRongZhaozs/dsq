"""SCA-B 单元测试：四维 Pareto 天际线 + 分阶段贪心组合器（纯 stdlib unittest）。

跑法（从 /root/444）:
    python3 -m unittest helix.tests.test_sca_compose -v

覆盖重点（按"会选出更贵方案"的优先级）:

  * 天际线：支配剔除（代价/收益两个方向）、不可比项保留、增量插入与 `prune` 等价、
    同名更新语义、`query` 四维过滤、`frontier` 阶梯曲线单调。
  * 等效成本：`breaks_prefix_cache` 必须被罚（construct 一个账面 0 成本、
    等效 900 token 的瓦片 → 预算不够时必须跳过，理由里要说清罚了多少）。
  * 分阶段：阶段序 OBSERVE→…→FORM；**不是全局贪心**（FETCH 先花预算，
    FORM 只能花剩下的）；阶段内密度贪心；FORM 硬约束顺序。
  * 划分拟阵：同组最多一个，取 gain/等效成本 最高的**可行**成员
    （最高的那个买不起时退到次优）。
  * 硬预算：预算 0 只选零/负成本；`max_local_ms=0` 永远选不到本地瓦片；
    risk 累计上限。
  * 可解释：每个声明过的瓦片都有一条理由，跳过的一律以"跳过:"开头。
  * `select_online`：价格判决、μ 罚本地、组内取最优、requires 闭包；
    大预算下与 `compose` 结论一致。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from helix.gateway.sca.compose import (  # noqa: E402
    REF_MASS,
    STAGES,
    TARGET_BUCKETS,
    Selection,
    compose,
    mass_of,
    rate_of,
    select_online,
    shadow_price,
)
from helix.gateway.sca.kinds import Cost, TileKind, TileMeta  # noqa: E402
from helix.gateway.sca.skyline import (  # noqa: E402
    Item,
    dominates,
    frontier,
    insert,
    prune,
    query,
)


def mk(name: str, kind: TileKind, *, gain: float = 0.0, tokens: float = 0.0,
       local_ms: float = 0.0, cloud_calls: float = 0.0, risk: float = 0.0,
       group: str = "", breaks: bool = False,
       requires: tuple[str, ...] = ()) -> TileMeta:
    """测试用瓦片声明（只给组合器看的那部分）。"""
    return TileMeta(name=name, kind=kind, gain=gain,
                    cost=Cost(tokens=tokens, local_ms=local_ms,
                              cloud_calls=cloud_calls, risk=risk),
                    exclusive_group=group, breaks_prefix_cache=breaks,
                    requires=requires)


# ====================================================================== 天际线


class SkylineTest(unittest.TestCase):
    def test_dominated_by_cheaper_same_gain_is_removed(self):
        a = Item("a", 10.0, Cost(tokens=100.0))
        b = Item("b", 10.0, Cost(tokens=150.0))
        self.assertEqual([i.name for i in insert([a], b)], ["a"])
        self.assertEqual([i.name for i in prune([a, b])], ["a"])
        self.assertTrue(dominates(a, b))
        self.assertFalse(dominates(b, a))

    def test_dominated_by_higher_gain_same_cost_is_removed(self):
        a = Item("a", 10.0, Cost(tokens=100.0))
        b = Item("b", 5.0, Cost(tokens=100.0))
        self.assertEqual([i.name for i in prune([a, b])], ["a"])

    def test_incomparable_points_both_survive(self):
        fast = Item("fast", 10.0, Cost(tokens=200.0, local_ms=0.0))
        cheap = Item("cheap", 10.0, Cost(tokens=100.0, local_ms=3000.0))
        kept = prune([fast, cheap])
        self.assertEqual({i.name for i in kept}, {"fast", "cheap"})
        self.assertEqual([i.name for i in query(
            kept, max_tokens=100, max_local_ms=3000, max_risk=0)], ["cheap"])

    def test_insert_matches_prune_and_is_idempotent(self):
        items = [Item("a", 8.0, Cost(tokens=100.0)),
                 Item("b", 5.0, Cost(tokens=50.0)),
                 Item("c", 12.0, Cost(tokens=300.0, local_ms=10.0)),
                 Item("d", 3.0, Cost(tokens=20.0, risk=0.2)),
                 Item("e", 9.0, Cost(tokens=120.0))]
        incremental: list[Item] = []
        for it in items:
            incremental = insert(incremental, it)
        self.assertEqual(incremental, prune(items))
        self.assertEqual(insert(incremental, incremental[0]), incremental)
        # 输入不被修改（返回新列表）
        original = list(incremental)
        insert(incremental, Item("z", 99.0, Cost()))
        self.assertEqual(incremental, original)

    def test_same_name_update_keeps_better_measurement(self):
        old = Item("tile", 10.0, Cost(tokens=100.0))
        better = Item("tile", 10.0, Cost(tokens=80.0))
        worse = Item("tile", 10.0, Cost(tokens=120.0))
        updated = insert([old], better)
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0].cost.tokens, 80.0)
        self.assertEqual(insert([old], worse), [old])

    def test_prune_empty(self):
        self.assertEqual(prune([]), [])
        single = Item("a", 1.0, Cost())
        self.assertEqual(prune([single]), [single])

    def test_query_filters_every_dimension(self):
        sky = prune([
            Item("ok", 10.0, Cost(tokens=10.0)),
            Item("too_many_tokens", 10.0, Cost(tokens=100.0)),
            Item("too_slow", 10.0, Cost(local_ms=500.0)),
            Item("too_risky", 10.0, Cost(risk=0.5)),
            Item("too_many_calls", 10.0, Cost(cloud_calls=3.0)),
            Item("low_gain", 1.0, Cost(tokens=1.0)),
        ])
        got = {i.name for i in query(sky, max_tokens=20, max_local_ms=0,
                                     max_risk=0.1, min_gain=5.0,
                                     max_cloud_calls=1.0)}
        self.assertEqual(got, {"ok"})

    def test_frontier_is_monotone_staircase(self):
        sky = prune([
            Item("a", 5.0, Cost(tokens=10.0)),
            Item("b", 7.0, Cost(tokens=20.0)),
            Item("c", 6.0, Cost(tokens=30.0)),      # 投影上被 b 支配
            Item("d", 9.0, Cost(tokens=40.0)),
        ])
        pts = frontier(sky)
        self.assertEqual(pts, [(10.0, 5.0), (20.0, 7.0), (40.0, 9.0)])
        self.assertEqual([p[0] for p in pts], sorted(p[0] for p in pts))
        self.assertEqual([p[1] for p in pts], sorted(p[1] for p in pts))
        self.assertEqual(frontier(sky, by="local_ms"), [(0.0, 9.0)])

    def test_frontier_rejects_unknown_dimension(self):
        with self.assertRaises(ValueError):
            frontier([], by="tokens_per_second")


# ====================================================================== 组合器


class ComposeBudgetTest(unittest.TestCase):
    def test_budget_zero_selects_only_free_tiles(self):
        metas = [
            mk("free_gain", TileKind.OBSERVE, gain=100.0),
            mk("free_infra", TileKind.DECIDE),            # gain=0 但完全免费
            mk("paid", TileKind.FORM, gain=100.0, tokens=50.0),
            mk("paid_zero_gain", TileKind.FETCH, gain=0.0, tokens=20.0),
        ]
        sel = compose(metas, budget_tokens=0)
        self.assertEqual(set(sel.names), {"free_gain", "free_infra"})
        for name in sel.names:
            self.assertLessEqual(sel.cost.tokens, 0.0)
        self.assertIn("跳过", sel.explain("paid"))
        self.assertIn("剩余预算 0", sel.explain("paid"))
        self.assertNotIn("paid_zero_gain", sel.names)

    def test_zero_gain_paid_tile_is_pure_loss_and_skipped(self):
        """gain=0 却有 20 token 成本 → 选了只花预算不改善目标。

        收益与等效成本同单位（等效 token），所以净收益 = gain − cost。
        """
        facts_like = mk("facts_like", TileKind.FETCH, gain=0.0, tokens=20.0)
        sel = compose([facts_like], budget_tokens=1000)
        self.assertEqual(sel.names, [])
        why = sel.explain("facts_like")
        self.assertIn("跳过:", why)
        self.assertTrue("净亏" in why or "只花预算" in why, why)

    def test_max_local_ms_zero_never_selects_local_tile(self):
        local = mk("local_compress", TileKind.FORM, gain=600.0, local_ms=30000.0)
        other = mk("cache", TileKind.DECIDE, gain=300.0)
        tight = compose([local, other], budget_tokens=1000)
        self.assertNotIn("local_compress", tight.names)
        self.assertIn("本地耗时 30000ms", tight.explain("local_compress"))

        loose = compose([local, other], budget_tokens=1000,
                        max_local_ms=30000)
        self.assertIn("local_compress", loose.names)

    def test_local_time_budget_is_cumulative(self):
        metas = [mk("l1", TileKind.FORM, gain=20.0, local_ms=600.0),
                 mk("l2", TileKind.FORM, gain=10.0, local_ms=600.0)]
        sel = compose(metas, budget_tokens=1000, max_local_ms=1000)
        self.assertEqual(sel.names, ["l1"])
        self.assertIn("剩余本地预算", sel.explain("l2"))

    def test_risk_budget_is_cumulative(self):
        metas = [mk("r1", TileKind.FORM, gain=10.0, risk=0.06),
                 mk("r2", TileKind.FORM, gain=20.0, risk=0.06)]
        sel = compose(metas, budget_tokens=1000, max_risk=0.1)
        self.assertEqual(sel.names, ["r1"])
        self.assertIn("剩余风险预算", sel.explain("r2"))

    def test_negative_cost_tile_frees_budget(self):
        net_saver = mk("net_saver", TileKind.FETCH, gain=50.0, tokens=-100.0)
        paid = mk("paid", TileKind.FORM, gain=100.0, tokens=100.0)
        sel = compose([net_saver, paid], budget_tokens=0)
        self.assertEqual(sel.names, ["net_saver", "paid"])
        self.assertEqual(sel.cost.tokens, 0.0)

    def test_gain_floor_filters_but_zero_gain_free_tile_survives(self):
        metas = [mk("big_win", TileKind.FORM, gain=500.0),
                 mk("small_win", TileKind.FORM, gain=10.0),
                 mk("infra", TileKind.DECIDE, gain=0.0)]
        sel = compose(metas, budget_tokens=1000, min_gain=100.0)
        self.assertEqual(sel.names, ["big_win"])
        self.assertIn("min_gain=100", sel.explain("small_win"))
        # min_gain 是收益下界，对免费基础设施同样生效
        self.assertIn("min_gain=100", sel.explain("infra"))
        # 不给 min_gain 时，零代价的"开关类"瓦片必须能选上
        self.assertIn("infra", compose(metas, budget_tokens=1000).names)


class ComposeEffectiveCostTest(unittest.TestCase):
    def test_prefix_break_penalty_uses_prefix_size(self):
        """罚分 = 被毁缓存质量 × 折扣损失，**纯比例**，没有魔法下限。

        旧实现有个 `max(731, …)` 的下限（来自某次大前缀实测的经验常数）。
        它对 400 token 的小请求会算出比整个提示还贵的罚分——罚分不该超过
        提示本身的价值。
        """
        off = mk("tools_off", TileKind.FORM, gain=371.0, breaks=True)
        # 前缀为 0（没有 tools/system）→ 没有缓存可毁 → 不罚
        self.assertEqual(off.effective_cost(prefix_tokens=0).tokens, 0.0)
        self.assertEqual(off.effective_cost(prefix_tokens=1000).tokens, 900.0)
        self.assertEqual(off.effective_cost(prefix_tokens=100).tokens, 90.0)
        # 账面 0 成本：不用 equivalent cost 就会误以为免费
        self.assertEqual(off.cost.tokens, 0.0)

    def test_book_free_but_effectively_expensive_tile_is_skipped(self):
        """账面 0 成本、等效 900 的 tools_off：预算 400 → 必须跳过。

        `cheap` 要**净正**（gain 50 > cost 10），否则它自己也会被"净亏"规则拦下。
        """
        off = mk("tools_off", TileKind.FORM, gain=371.0, breaks=True)
        cheap = mk("shrink_sys", TileKind.FORM, gain=50.0, tokens=10.0)
        sel = compose([off, cheap], budget_tokens=400, prefix_tokens=1000)
        self.assertEqual(sel.names, ["shrink_sys"])
        why = sel.explain("tools_off")
        self.assertIn("净亏", why)
        self.assertIn("破前缀缓存罚 +900", why)
        self.assertIn("账面 0 → 等效 900", why)
        # 若按账面 0 成本算，它会被选中 —— 这正是必须用等效成本的原因。
        self.assertNotIn("tools_off", sel.names)

    def test_big_prefix_makes_breaking_tile_unaffordable(self):
        """破前缀罚 1800 > 收益 371 → **净亏**，预算再宽也不该选。

        旧口径是"预算够就买"，但收益与成本都以等效 token 计，
        买一个净亏的东西严格劣于不买（它只消耗预算并减少净收益）。
        """
        off = mk("tools_off", TileKind.FORM, gain=371.0, breaks=True)
        sel = compose([off], budget_tokens=3000, prefix_tokens=2000)
        self.assertEqual(sel.names, [], "净亏的瓦片不该被选中")
        self.assertIn("净亏", sel.explain("tools_off"))
        # **预算只看账面消耗**：这个瓦片账面 0，所以再紧的预算也"买得起"；
        # 它被拒是因为净亏（机会成本 1800 > 收益 371），而不是因为买不起。
        # 这正是"机会成本不该去撞购买预算"的那条修正（量级差三个数量级）。
        tight = compose([off], budget_tokens=1, prefix_tokens=2000)
        self.assertEqual(tight.names, [])
        self.assertIn("净亏", tight.explain("tools_off"))
        self.assertIn("破前缀缓存罚 +1800", tight.explain("tools_off"))

    def test_selection_cost_sums_effective_not_book_cost(self):
        metas = [mk("a", TileKind.FORM, gain=10.0, tokens=100.0),
                 mk("b", TileKind.FORM, gain=10.0, tokens=50.0, local_ms=0.0),
                 mk("off", TileKind.DECIDE, gain=50.0, breaks=True)]
        sel = compose(metas, budget_tokens=1000, prefix_tokens=500)
        expected = sum(m.effective_cost(prefix_tokens=500).tokens
                       for m in metas if m.name in sel.names)
        self.assertAlmostEqual(sel.cost.tokens, expected)
        self.assertEqual(sel.gain, sum(m.gain for m in metas
                                       if m.name in sel.names))


class ComposeMatroidTest(unittest.TestCase):
    def test_exclusive_group_picks_highest_density(self):
        metas = [
            mk("a", TileKind.FORM, gain=500.0, tokens=100.0, group="g"),
            mk("b", TileKind.FORM, gain=300.0, tokens=100.0, group="g"),
            mk("c", TileKind.FORM, gain=900.0, tokens=1000.0, group="g"),
            mk("d", TileKind.FORM, gain=200.0, tokens=100.0, group="other"),
        ]
        sel = compose(metas, budget_tokens=1000)
        picked = [n for n in sel.names if n in {"a", "b", "c"}]
        self.assertEqual(picked, ["a"])
        self.assertIn("d", sel.names)
        self.assertIn("互斥组 g", sel.explain("b"))
        self.assertIn("互斥组 other", sel.explain("d"))

    def test_exclusive_group_falls_back_when_best_is_unaffordable(self):
        metas = [
            mk("best_but_pricey", TileKind.FORM, gain=1000.0, tokens=500.0,
               group="g"),
            mk("runner_up", TileKind.FORM, gain=300.0, tokens=300.0,
               group="g"),
        ]
        sel = compose(metas, budget_tokens=400)
        self.assertEqual(sel.names, ["runner_up"])
        why = sel.explain("best_but_pricey")
        self.assertIn("选 runner_up", why)
        self.assertIn("互斥组 g", why)

    def test_exclusive_group_reports_group_without_feasible_member(self):
        metas = [mk("x", TileKind.FORM, gain=100.0, tokens=900.0, group="g"),
                 mk("y", TileKind.FORM, gain=50.0, tokens=800.0, group="g")]
        sel = compose(metas, budget_tokens=100)
        self.assertEqual(sel.names, [])
        for name in ("x", "y"):
            self.assertIn("互斥组 g", sel.explain(name))

    def test_cross_stage_group_only_one_selected_globally(self):
        fetch = mk("fetch_ctx", TileKind.FETCH, gain=100.0, group="proto")
        form = mk("scp", TileKind.FORM, gain=800.0, group="proto")
        sel = compose([fetch, form], budget_tokens=1000, prefix_tokens=0)
        self.assertEqual(len([n for n in sel.names if n in {"fetch_ctx", "scp"}]),
                         1)
        # 密度相同（都是免费瓦片）→ **按绝对收益决胜**（scp 800 > fetch_ctx 100）。
        # 这条曾经按"代价字典序/名字"决胜，于是选了收益更小的 fetch_ctx ——
        # 标定实测暴露了这个错误（scp=1740 与 middle=1549 同组同为零成本时，
        # 按名字选了 middle，而 middle 在"少数消息 + 巨型日志"输入上什么都不做）。
        self.assertIn("scp", sel.names)
        self.assertNotIn("fetch_ctx", sel.names)
        self.assertIn("选 scp", sel.explain("fetch_ctx"))

    def test_cross_stage_group_prefers_global_best_density(self):
        """组内排序是全局的：FORM 的 scp(800, 免费) 必须击败 FETCH 的 memory(120/120)。"""
        memory = mk("memory", TileKind.FETCH, gain=120.0, tokens=120.0,
                    group="proto")
        scp = mk("scp", TileKind.FORM, gain=800.0, group="proto")
        sel = compose([memory, scp], budget_tokens=1000)
        self.assertEqual(sel.names, ["scp"])
        why = sel.explain("memory")
        self.assertIn("选 scp", why)
        self.assertIn("密度更高", why)


class ComposeStagingTest(unittest.TestCase):
    def test_kind_sequence_follows_stage_order(self):
        metas = [
            mk("f", TileKind.FORM, gain=100.0),
            mk("d", TileKind.DECIDE, gain=100.0),
            mk("o", TileKind.OBSERVE, gain=100.0),
            mk("c", TileKind.CONTROL, gain=100.0),
            mk("k", TileKind.FETCH, gain=100.0),
            mk("p", TileKind.PERSIST, gain=100.0),
        ]
        sel = compose(metas, budget_tokens=10_000)
        kinds = [next(m.kind for m in metas if m.name == n) for n in sel.names]
        order = {kind: i for i, kind in enumerate(STAGES)}
        self.assertEqual(kinds, sorted(kinds, key=lambda k: order[k]))
        self.assertEqual(sel.names[0], "o")
        self.assertEqual(sel.names[-1], "p")

    def test_request_budget_goes_to_earlier_stage_not_global_density(self):
        """全局按密度贪心会先选 FORM（密度 1.67）；分阶段必须先给 FETCH 预算。"""
        fetch = mk("fetch_y", TileKind.FETCH, gain=90.0, tokens=60.0)
        form = mk("form_x", TileKind.FORM, gain=100.0, tokens=60.0)
        self.assertGreater(form.gain / form.cost.tokens,
                           fetch.gain / fetch.cost.tokens)  # 全局会选 form_x
        sel = compose([fetch, form], budget_tokens=100)
        self.assertEqual(sel.names, ["fetch_y"])
        self.assertIn("剩余预算 40", sel.explain("form_x"))

    def test_density_ordering_inside_stage_starves_low_density(self):
        low = mk("a_low", TileKind.FORM, gain=100.0, tokens=200.0)
        high = mk("z_high", TileKind.FORM, gain=300.0, tokens=200.0)
        sel = compose([low, high], budget_tokens=200)
        self.assertEqual(sel.names, ["z_high"])

    def test_requires_unsatisfied_is_skipped(self):
        needs = mk("needs_ghost", TileKind.FORM, gain=100.0,
                   requires=("ghost",))
        sel = compose([needs], budget_tokens=1000)
        self.assertEqual(sel.names, [])
        self.assertIn("requires 未满足", sel.explain("needs_ghost"))

    def test_requires_orders_and_enables_dependent_tile(self):
        dep = mk("prefix", TileKind.DECIDE)
        user = mk("cache", TileKind.DECIDE, gain=300.0, requires=("prefix",))
        sel = compose([user, dep], budget_tokens=1000)
        self.assertEqual(sel.names, ["prefix", "cache"])

    def test_form_hard_constraints_respected_within_form_stage(self):
        metas = [
            mk("tools", TileKind.FORM, gain=300.0),
            mk("tools_off", TileKind.FORM, gain=371.0),
            mk("shrink_tools", TileKind.FORM, gain=11.0),
            mk("shrink_sys", TileKind.FORM, gain=5.0),
            mk("tool_dedupe", TileKind.FORM, gain=400.0),
            mk("middle", TileKind.FORM, gain=400.0),
        ]
        # tools_off 破前缀缓存：给足预算，避免被罚掉影响顺序断言
        sel = compose(metas, budget_tokens=100_000, prefix_tokens=0)
        idx = {n: i for i, n in enumerate(sel.names)}
        for before, after in (("tools_off", "tools"),
                              ("shrink_tools", "tools"),
                              ("shrink_sys", "middle"),
                              ("tools", "middle"),
                              ("tool_dedupe", "middle")):
            self.assertIn(before, idx)
            self.assertIn(after, idx)
            self.assertLess(idx[before], idx[after],
                            f"{before} 应在 {after} 之前")

    def test_persist_lands_in_phase_b(self):
        metas = [mk("cache", TileKind.DECIDE, gain=300.0),
                 mk("persist_cache", TileKind.PERSIST, gain=500.0)]
        sel = compose(metas, budget_tokens=1000)
        self.assertEqual(sel.phase_a, ["cache"])
        self.assertEqual(sel.phase_b, ["persist_cache"])
        self.assertEqual(sel.phase_a + sel.phase_b, sel.names)


class ComposeExplainTest(unittest.TestCase):
    def test_every_declared_tile_has_exactly_one_reason(self):
        metas = [
            mk("cache", TileKind.DECIDE, gain=300.0),
            mk("facts", TileKind.FETCH, gain=0.0, tokens=20.0),
            mk("tools", TileKind.FORM, gain=300.0, group="tools_mode"),
            mk("tools_off", TileKind.FORM, gain=371.0, group="tools_mode",
               breaks=True),
            mk("local", TileKind.FORM, gain=600.0, local_ms=30000.0,
               group="middle_compressor"),
            mk("middle", TileKind.FORM, gain=400.0,
               group="middle_compressor"),
        ]
        sel = compose(metas, budget_tokens=500, prefix_tokens=1000)
        names = [n for n, _why in sel.reasons]
        self.assertEqual(sorted(names), sorted(m.name for m in metas))
        self.assertEqual(len(names), len(set(names)))
        for name in sel.names:
            self.assertTrue(sel.explain(name).startswith("选中:"))
        for meta in metas:
            if meta.name not in sel.names:
                self.assertTrue(sel.explain(meta.name).startswith("跳过:"),
                                f"{meta.name} 的跳过理由格式不对")
        self.assertIsNone(sel.explain("not_declared"))

    def test_unknown_kind_is_skipped_not_crashing(self):
        weird = TileMeta(name="weird", kind="bogus", gain=100.0)  # type: ignore[arg-type]
        sel = compose([weird], budget_tokens=100)
        self.assertEqual(sel.names, [])
        self.assertIn("kind='bogus'", sel.explain("weird"))

    def test_empty_input(self):
        sel = compose([], budget_tokens=1000)
        self.assertIsInstance(sel, Selection)
        self.assertEqual((sel.names, sel.phase_a, sel.phase_b), ([], [], []))
        self.assertEqual(sel.gain, 0.0)
        self.assertEqual(sel.cost, Cost())
        self.assertEqual(sel.reasons, [])
        self.assertEqual(sel.shadow_price, 0.0)
        self.assertEqual(select_online([], theta=1.0, mu=0.0), [])


# ====================================================================== 影子价格


class ShadowPriceTest(unittest.TestCase):
    def test_shape_endpoints_and_monotonicity(self):
        self.assertEqual(shadow_price(0.0, 100.0), 0.0)
        self.assertAlmostEqual(shadow_price(25.0, 100.0), 1.0 / 3.0)
        self.assertAlmostEqual(shadow_price(50.0, 100.0), 1.0)
        self.assertAlmostEqual(shadow_price(90.0, 100.0), 9.0)
        values = [shadow_price(u * 100, 100) for u in (0, .1, .3, .5, .7, .9)]
        self.assertEqual(values, sorted(values))
        self.assertAlmostEqual(shadow_price(100.0, 100.0), 999.0)

    def test_degenerate_budgets(self):
        self.assertEqual(shadow_price(10.0, 0.0), 0.0)
        self.assertEqual(shadow_price(-5.0, 100.0), 0.0)
        capped = shadow_price(1000.0, 100.0)  # 用满预算 → 触到上界
        self.assertGreater(capped, 900.0)
        self.assertLess(capped, 1000.0)       # 有上限，不会 inf/除零

    def test_selection_reports_price_of_utilization(self):
        metas = [mk("a", TileKind.FORM, gain=300.0, tokens=200.0),
                 mk("b", TileKind.FORM, gain=100.0, tokens=100.0)]
        sel = compose(metas, budget_tokens=400)
        self.assertAlmostEqual(sel.cost.tokens, 300.0)
        self.assertAlmostEqual(sel.shadow_price, 3.0)  # u=0.75 → 0.75/0.25


# ====================================================================== 在线判决


class SelectOnlineTest(unittest.TestCase):
    def test_price_gate_rejects_thin_margin_tile(self):
        thin = mk("thin", TileKind.FORM, gain=10.0, tokens=1000.0)
        fat = mk("fat", TileKind.FORM, gain=900.0, tokens=1000.0)
        self.assertEqual(select_online([thin, fat], theta=0.5, mu=0.0),
                         ["fat"])
        self.assertEqual(select_online([thin, fat], theta=0.0, mu=0.0),
                         ["fat", "thin"])

    def test_mu_penalizes_local_time(self):
        local = mk("local", TileKind.FORM, gain=100.0, local_ms=1000.0)
        self.assertEqual(select_online([local], theta=0.0, mu=0.5), [])
        self.assertEqual(select_online([local], theta=0.0, mu=0.05), ["local"])
        self.assertEqual(select_online([local], theta=0.0, mu=0.0), ["local"])

    def test_optional_hard_caps_mirror_offline_budget(self):
        local = mk("local", TileKind.FORM, gain=600.0, local_ms=30000.0)
        risky = mk("risky", TileKind.FORM, gain=600.0, risk=0.2)
        self.assertEqual(select_online([local, risky], theta=0.0, mu=0.0,
                                       max_local_ms=0, max_risk=0.0), [])
        self.assertEqual(select_online([local, risky], theta=0.0, mu=0.0,
                                       max_local_ms=0), ["risky"])

    def test_free_tiles_always_admitted(self):
        free = mk("cache", TileKind.DECIDE, gain=300.0)
        self.assertEqual(select_online([free], theta=999.0, mu=999.0),
                         ["cache"])

    def test_group_and_requires_closure(self):
        g1 = mk("g1", TileKind.FORM, gain=500.0, tokens=100.0, group="g")
        g2 = mk("g2", TileKind.FORM, gain=300.0, tokens=100.0, group="g")
        dep_ok = mk("dep_ok", TileKind.FORM, gain=400.0, requires=("g1",))
        dep_lost = mk("dep_lost", TileKind.FORM, gain=400.0, requires=("g2",))
        got = select_online([g2, g1, dep_ok, dep_lost], theta=0.0, mu=0.0)
        self.assertEqual(got, ["dep_ok", "g1"])

    def test_agrees_with_compose_when_budget_is_abundant(self):
        metas = [
            mk("cache", TileKind.DECIDE, gain=300.0),
            mk("tools", TileKind.FORM, gain=300.0, group="tools_mode"),
            mk("tools_off", TileKind.FORM, gain=371.0, group="tools_mode",
               breaks=True),
            mk("middle", TileKind.FORM, gain=400.0),
            mk("shrink_sys", TileKind.FORM, gain=5.0),
            mk("dedupe", TileKind.FORM, gain=400.0),
            mk("fetch_a", TileKind.FETCH, gain=120.0, tokens=80.0),
            mk("fetch_b", TileKind.FETCH, gain=60.0, tokens=40.0),
            mk("persist", TileKind.PERSIST, gain=200.0),
        ]
        sel = compose(metas, budget_tokens=100_000, prefix_tokens=200)
        online = select_online(metas, theta=sel.shadow_price, mu=0.0,
                               prefix_tokens=200)
        self.assertEqual(set(online), set(sel.names))
        self.assertLess(sel.shadow_price, 0.05)  # 大预算 → θ≈0


# ============================================== 收益不可加（次模覆盖）


def mk2(name: str, kind: TileKind, *, gain: float = 0.0,
        targets: tuple[str, ...] = (), min_ctx: float = 0.0,
        tokens: float = 0.0, group: str = "", breaks: bool = False) -> TileMeta:
    """带 `targets`（质量通道）的测试用声明。"""
    return TileMeta(name=name, kind=kind, gain=gain,
                    cost=Cost(tokens=tokens), targets=targets,
                    min_context_tokens=min_ctx,
                    exclusive_group=group, breaks_prefix_cache=breaks)


#: 一条"真实形状"的请求：历史 6 万、工具结果 5 万、工具 schema 1.6 万
BIG_MASS = {"history_other": 60_000.0, "tool_results": 50_000.0,
            "system": 0.0, "tools_channel": 16_000.0}
BIG_CTX = 126_000.0


class SubmodularGainTest(unittest.TestCase):
    """收益**不可加**：同一段载荷不能被两个瓦片各"省"一次。

    实测依据（24 条真实请求）：加性预测对 `hybrid` 高估 132%，
    次模覆盖模型误差 3.1%。
    """

    def test_rate_is_gain_over_reference_mass(self):
        m = mk2("t", TileKind.FORM, gain=REF_MASS["tool_results"] / 2,
                targets=("tool_results",))
        self.assertAlmostEqual(rate_of(m), 0.5)

    def test_rate_is_clamped_to_one(self):
        m = mk2("t", TileKind.FORM, gain=REF_MASS["tool_results"] * 5,
                targets=("tool_results",))
        self.assertEqual(rate_of(m), 1.0)

    def test_rate_zero_without_targets(self):
        self.assertEqual(rate_of(mk2("t", TileKind.FORM, gain=100.0)), 0.0)

    def test_history_channel_expands_to_two_buckets(self):
        self.assertEqual(set(TARGET_BUCKETS["history"]),
                         {"history_other", "tool_results"})

    def test_middle_saturates_tools(self):
        """`middle` 先把历史几乎清空 → `tools` 的边际收益大幅缩水。"""
        # 要真正"吃掉历史"，收益得按 history 的**两个桶之和**给
        middle = mk2("middle", TileKind.FORM,
                     gain=(REF_MASS["history_other"]
                           + REF_MASS["tool_results"]) * 0.99,
                     targets=("history",))
        tools = mk2("tools", TileKind.FORM, gain=REF_MASS["tool_results"] * 0.5,
                    targets=("tool_results",), group="tools_mode")
        alone = compose([tools], budget_tokens=10 ** 9, context_tokens=BIG_CTX,
                        mass=BIG_MASS)
        self.assertGreater(alone.gain, 20_000)          # 单挑：0.5×5 万 ≈ 2.5 万
        both = compose([middle, tools], budget_tokens=10 ** 9,
                       context_tokens=BIG_CTX, mass=BIG_MASS)
        # 加性记账会把同一条内容算两次：
        #   middle 覆盖 (history_other + tool_results)，tools 又覆盖 tool_results
        additive = (rate_of(middle)
                    * (BIG_MASS["history_other"] + BIG_MASS["tool_results"])
                    + rate_of(tools) * BIG_MASS["tool_results"])
        self.assertLess(both.gain, additive * 0.95, "次模模型没有折掉重叠部分")
        # middle 吃掉 99% 的历史 ⇒ tools 对 tool_results 的边际几乎为 0
        self.assertAlmostEqual(
            both.gain,
            rate_of(middle) * (BIG_MASS["history_other"] + BIG_MASS["tool_results"]),
            delta=1.0)

    def test_prediction_is_order_independent(self):
        """次模覆盖与执行顺序无关（加性记账顺序无关，但会重复计数）。"""
        middle = mk2("middle", TileKind.FORM, gain=REF_MASS["history_other"],
                     targets=("history",))
        tools = mk2("tools", TileKind.FORM, gain=REF_MASS["tool_results"] * 0.5,
                    targets=("tool_results",))
        a = compose([middle, tools], budget_tokens=10 ** 9,
                    context_tokens=BIG_CTX, mass=BIG_MASS).gain
        b = compose([tools, middle], budget_tokens=10 ** 9,
                    context_tokens=BIG_CTX, mass=BIG_MASS).gain
        self.assertAlmostEqual(a, b, delta=1.0)

    def test_mass_buckets_are_a_partition(self):
        """`mass_of` 出来的桶互不重叠：三桶之和 == 消息总量。"""
        from helix.gateway.sca.ir import ContextIR, Unit  # noqa: F401
        from helix.gateway.sca.ir import ContextIR as IR
        ir = IR(units=(
            Unit(id="u0", kind="system", role="system", content="sys", tokens=10),
            Unit(id="u1", kind="user", role="user", content="hi", tokens=20),
            Unit(id="u2", kind="tool_result", role="tool", content="out", tokens=70),
        ), tools=({"name": "t", "description": "x"},))
        m = mass_of(ir)
        self.assertEqual(m["system"], 10.0)
        self.assertEqual(m["tool_results"], 70.0)
        self.assertEqual(m["history_other"], 20.0)
        self.assertGreater(m["tools_channel"], 0.0)

    def test_min_context_tokens_blocks_submodular_claim(self):
        """短请求上 `middle` 报 0 收益（不能靠 0.99 的率凭空报收益）。"""
        middle = mk2("middle", TileKind.FORM, gain=REF_MASS["history_other"],
                     targets=("history",), min_ctx=4_000.0)
        sel = compose([middle], budget_tokens=10 ** 9, context_tokens=1_500.0,
                      mass={"history_other": 1_500.0, "tool_results": 0.0,
                            "system": 0.0, "tools_channel": 0.0})
        self.assertNotIn("middle", sel.names)

    def test_gain_scales_with_request_size(self):
        """规模缩放在次模口径下是自动的：桶质量就是本次请求的质量。"""
        middle = mk2("middle", TileKind.FORM, gain=REF_MASS["history_other"],
                     targets=("history",))
        small = compose([middle], budget_tokens=10 ** 9, context_tokens=30_000.0,
                        mass={"history_other": 15_000.0, "tool_results": 15_000.0,
                              "system": 0.0, "tools_channel": 0.0})
        big = compose([middle], budget_tokens=10 ** 9, context_tokens=200_000.0,
                      mass={"history_other": 100_000.0, "tool_results": 100_000.0,
                            "system": 0.0, "tools_channel": 0.0})
        self.assertLess(small.gain, big.gain)


class FormOrderDecisionFirstTest(unittest.TestCase):
    """判定类瓦片必须看到**原始**请求：`tools_off` 要排在 `middle` 之前。"""

    def test_tools_off_runs_before_middle(self):
        """实际执行序（`pipeline.normalize` 的拓扑纠正）里 tools_off 在前。

        注意不能用 `split_phases`：它只按 `(KIND_ORDER, 名字)` 粗排，
        FORM 内部的硬约束由 `normalize` 应用。
        """
        from helix.gateway.sca import pipeline as pl
        metas = [mk2("middle", TileKind.FORM, gain=100.0, targets=("history",)),
                 mk2("tools_off", TileKind.FORM, gain=50.0,
                     targets=("tools_channel",), breaks=True)]
        phase_a, _phase_b, warnings = pl.normalize(metas)
        names = [m.name for m in phase_a]
        self.assertLess(names.index("tools_off"), names.index("middle"),
                        f"执行序 {names} 把 middle 排在了 tools_off 前面")
        # 顺序被纠正过就应当有告警，而不是静默改序
        self.assertTrue(any("tools_off" in w for w in warnings), warnings)



class FactLossGateTest(unittest.TestCase):
    """质量门禁：实测会丢中段事实的压缩不该被选中。

    实测（长任务 needle 埋上下文 40% 位置，n=6）：
      `scp` 6/6 答对、76 token；`middle` 0/6 答对、21,122 token。
    组合器原本只按 token 选，于是选了 `middle`——**省得不够多，而且全错**。
    """

    def test_tile_above_max_fact_loss_is_skipped(self):
        lossy = mk2("middle_like", TileKind.FORM, gain=100_000.0,
                    targets=("history",))
        lossy = TileMeta(name="middle_like", kind=TileKind.FORM, gain=100_000.0,
                         cost=Cost(), targets=("history",), fact_loss=1.0)
        keep = TileMeta(name="scp_like", kind=TileKind.FORM, gain=90_000.0,
                        cost=Cost(), targets=("history",), fact_loss=0.0)
        sel = compose([lossy, keep], budget_tokens=10 ** 9,
                      context_tokens=BIG_CTX, mass=BIG_MASS, max_fact_loss=0.3)
        self.assertIn("scp_like", sel.names)
        self.assertNotIn("middle_like", sel.names)
        self.assertIn("事实丢失率", sel.explain("middle_like"))

    def test_lossy_tile_allowed_when_gate_open(self):
        """门禁放开时，**部分**丢失率的瓦片仍可被选（期望收益打折后仍为正）。"""
        lossy = TileMeta(name="mostly_ok", kind=TileKind.FORM, gain=100_000.0,
                         cost=Cost(), targets=("history",), fact_loss=0.2)
        sel = compose([lossy], budget_tokens=10 ** 9, context_tokens=BIG_CTX,
                      mass=BIG_MASS, max_fact_loss=1.0)
        self.assertIn("mostly_ok", sel.names)

    def test_total_fact_loss_is_never_worth_selecting(self):
        """`fact_loss=1.0` 意味着"必定丢事实"→ 期望收益恒为 0 → 任何门禁下都不选。

        这不是门禁的副作用，是定义：全部丢失的压缩没有任何价值。
        """
        doomed = TileMeta(name="doomed", kind=TileKind.FORM, gain=100_000.0,
                          cost=Cost(), targets=("history",), fact_loss=1.0)
        sel = compose([doomed], budget_tokens=10 ** 9, context_tokens=BIG_CTX,
                      mass=BIG_MASS, max_fact_loss=1.0)
        self.assertNotIn("doomed", sel.names)

    def test_fact_loss_scales_expected_gain(self):
        """期望收益 = 收益 × (1 − 丢失率)：同样的 gain，丢失率高者密度更低。"""
        safe = TileMeta(name="safe", kind=TileKind.FORM, gain=10_000.0,
                        cost=Cost(tokens=1000.0), targets=("history",),
                        fact_loss=0.0)
        lossy = TileMeta(name="lossy", kind=TileKind.FORM, gain=10_000.0,
                         cost=Cost(tokens=1000.0), targets=("history",),
                         fact_loss=0.5)
        sel_safe = compose([safe], budget_tokens=10 ** 9, context_tokens=BIG_CTX,
                           mass=BIG_MASS, max_fact_loss=1.0)
        sel_lossy = compose([lossy], budget_tokens=10 ** 9, context_tokens=BIG_CTX,
                            mass=BIG_MASS, max_fact_loss=1.0)
        self.assertAlmostEqual(sel_lossy.gain, sel_safe.gain * 0.5, delta=1.0)

    def test_builtin_middle_is_gated_but_scp_is_not(self):
        from helix.gateway.sca.adapters import METAS
        self.assertGreater(METAS["middle"].fact_loss, 0.3,
                           "middle 实测会丢中段事实，必须被质量门禁挡住")
        self.assertLessEqual(METAS["scp"].fact_loss, 0.3,
                             "scp 实测保住事实，不该被挡")


class BudgetAndOpportunityCostTest(unittest.TestCase):
    """预算只看**账面消耗**；破前缀是机会成本，进的是净收益比较。

    混在一个口袋里的后果：一笔 10 万 token 的机会成本去撞 512 token 的购买预算，
    量级差三个数量级 → 组合器在默认配置下**什么都选不了**（实测长任务上
    SCA 一个瓦片都没跑，看着像"没生效"）。
    """

    def test_book_free_tile_passes_any_budget(self):
        off = mk("tools_off", TileKind.FORM, gain=10_000.0, breaks=True)
        sel = compose([off], budget_tokens=1, prefix_tokens=0)
        self.assertIn("tools_off", sel.names)

    def test_selection_exposes_book_tokens(self):
        paid = mk("paid", TileKind.FORM, gain=500.0, tokens=120.0)
        sel = compose([paid], budget_tokens=1000)
        self.assertAlmostEqual(sel.book_tokens, 120.0)
        # `cost.tokens` 是"等效成本"（含机会成本），账面扣减用它就会算错剩余预算
        self.assertGreaterEqual(sel.cost.tokens, sel.book_tokens)

    def test_budget_accumulation_uses_book_cost(self):
        a = mk("a", TileKind.FORM, gain=900.0, tokens=100.0)
        b = mk("b", TileKind.FORM, gain=900.0, tokens=100.0)
        sel = compose([a, b], budget_tokens=150)
        self.assertEqual(sel.names, ["a"], "第二块买不起（账面 100+100 > 150）")
        self.assertAlmostEqual(sel.book_tokens, 100.0)


if __name__ == "__main__":
    unittest.main()
