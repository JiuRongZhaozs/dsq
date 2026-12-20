"""helix.gateway.sca.attribution 单元测试（纯 stdlib unittest，无 pytest）。

跑法（从 /root/444）:
    python3 -m unittest helix.tests.test_sca_attribution -v

覆盖重点（按"归因数字会不会自相矛盾"的优先级）:

* **位集代数**：并/交/差 = `|`/`&`/`& ~`，基数 = `bit_count()`，越界下标静默丢弃。
* **覆盖与边际增益**：并集去重、边际增益随集合变大而**不增**（子模性）。
* **贪心**：与暴力最优对齐（`≥(1−1/e)·OPT`），并列时确定性，0 增益提前停。
* **Shapley 效率性（本模块的定义性性质）**：
  `Σφ_i == v(N) − v(∅)`，对**任意**采样量都精确；并与独立实现的
  子集权重公式结果对齐（两条不同的计算路径互相验证）。
* **ROI**：留一法边际 / 代价，降序，代价缺失/为零/组合为空都不崩。
* **空输入安全**：所有函数在 `{}` / 0 / 负预算下都不抛异常。
"""

from __future__ import annotations

import itertools
import math
import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from helix.gateway.sca import attribution as attr  # noqa: E402
from helix.gateway.sca.attribution import (  # noqa: E402
    coverage,
    efficiency_gap,
    greedy_coverage,
    jaccard,
    marginal_gain,
    popcount,
    roi,
    shapley,
    to_bitset,
    total_attributed,
    union,
)

N = 16  # 测试用的轨迹数（位宽）


def _brute_shapley(bitmasks: dict[str, int]) -> dict[str, float]:
    """独立实现：用**子集权重公式**算精确 Shapley（与模块的排列法不同路径）。

        φ_i = Σ_{S ⊆ N\\{i}} |S|!(n-|S|-1)!/n! · [v(S∪{i}) − v(S)]
    """
    names = sorted(bitmasks)
    n = len(names)
    out = {name: 0.0 for name in names}
    if n == 0:
        return out

    def v(subset) -> int:
        x = 0
        for nm in subset:
            x |= bitmasks[nm]
        return x.bit_count()

    for name in names:
        others = [o for o in names if o != name]
        for size in range(len(others) + 1):
            weight = (math.factorial(size) * math.factorial(n - size - 1)
                      / math.factorial(n))
            for sub in itertools.combinations(others, size):
                out[name] += weight * (v(sub + (name,)) - v(sub))
    return out


def _random_masks(seed: int, n_tiles: int, universe: int = N,
                  p: float = 0.3) -> dict[str, int]:
    rng = random.Random(seed)
    out = {}
    for i in range(n_tiles):
        idx = [j for j in range(universe) if rng.random() < p]
        out[f"t{i}"] = to_bitset(idx, universe)
    return out


class TestTheoryDocumented(unittest.TestCase):
    def test_docstring_states_efficiency(self):
        doc = attr.__doc__ or ""
        self.assertIn("效率性", doc)
        self.assertIn("Σ_i φ_i = v(N) − v(∅)", doc)
        self.assertIn("复杂度", doc)


class TestBitset(unittest.TestCase):
    def test_to_bitset_basic(self):
        self.assertEqual(to_bitset([0, 2, 3], 4), 0b1101)
        self.assertEqual(to_bitset([], 4), 0)
        self.assertEqual(popcount(to_bitset([0, 2, 3], 4)), 3)

    def test_out_of_range_ignored(self):
        self.assertEqual(to_bitset([-1, 4, 5, 2], 4), 1 << 2)
        self.assertEqual(to_bitset([0], 0), 0)
        self.assertEqual(to_bitset([0], -3), 0)

    def test_duplicates_idempotent(self):
        self.assertEqual(to_bitset([1, 1, 1], 4), to_bitset([1], 4))

    def test_non_int_items_skipped(self):
        self.assertEqual(to_bitset([1, "x", None, 3], 4), to_bitset([1, 3], 4))

    def test_intersection_union_difference(self):
        a = to_bitset([0, 1, 2], N)
        b = to_bitset([2, 3], N)
        self.assertEqual(popcount(a & b), 1)                 # 交 = {2}
        self.assertEqual(popcount(a | b), 4)                 # 并 = {0,1,2,3}
        self.assertEqual(popcount(a & ~b), 2)                # 差 = {0,1}
        self.assertEqual(popcount((a | b) & ~a), 1)          # b\a = {3}
        # 大整数位向量：第 1000 位也能放
        big = to_bitset([1000], 1001)
        self.assertEqual(popcount(big), 1)
        self.assertEqual(big.bit_length(), 1001)

    def test_popcount_edges(self):
        self.assertEqual(popcount(0), 0)
        self.assertEqual(popcount((1 << 200) - 1), 200)
        self.assertEqual(popcount("bad"), 0)  # type: ignore[arg-type]

    def test_jaccard(self):
        a = to_bitset([0, 1, 2], N)
        b = to_bitset([2, 3], N)
        self.assertAlmostEqual(jaccard(a, b), 1 / 4, places=12)
        self.assertEqual(jaccard(0, 0), 0.0)
        self.assertEqual(jaccard(a, a), 1.0)
        self.assertEqual(jaccard(a, 0), 0.0)


class TestCoverage(unittest.TestCase):
    def setUp(self):
        self.bm = {
            "a": to_bitset([0, 1, 2], N),
            "b": to_bitset([2, 3], N),
            "c": to_bitset([5, 6, 7, 8], N),
        }

    def test_union_counts_overlap_once(self):
        self.assertEqual(coverage(self.bm, ["a"]), 3)
        self.assertEqual(coverage(self.bm, ["a", "b"]), 4)      # 2 重复只算一次
        self.assertEqual(coverage(self.bm, ["a", "c"]), 7)
        self.assertEqual(coverage(self.bm, ["a", "b", "c"]), 8)

    def test_coverage_not_additive(self):
        """这正是"组合的收益不能相加"的位集版本：1+1 < 2。"""
        self.assertLess(coverage(self.bm, ["a", "b"]),
                        coverage(self.bm, ["a"]) + coverage(self.bm, ["b"]))

    def test_empty_and_unknown(self):
        self.assertEqual(coverage(self.bm, []), 0)
        self.assertEqual(coverage({}, ["a"]), 0)
        self.assertEqual(coverage(self.bm, ["nope"]), 0)
        self.assertEqual(coverage(self.bm, ["a", "a"]), 3)       # 重复名字无害

    def test_union_helper(self):
        self.assertEqual(popcount(union(self.bm)), 8)
        self.assertEqual(popcount(union(self.bm, ["a"])), 3)
        self.assertEqual(union(self.bm, ["nope"]), 0)


class TestMarginalGain(unittest.TestCase):
    def setUp(self):
        self.bm = {
            "a": to_bitset([0, 1, 2], N),
            "b": to_bitset([2, 3], N),
            "dup": to_bitset([0, 1, 2], N),
            "zero": 0,
        }

    def test_basic(self):
        self.assertEqual(marginal_gain(self.bm, [], "a"), 3)
        self.assertEqual(marginal_gain(self.bm, ["a"], "b"), 1)   # 只剩 3 是新的
        self.assertEqual(marginal_gain(self.bm, ["b"], "a"), 2)   # 只剩 0,1

    def test_already_selected_is_zero(self):
        self.assertEqual(marginal_gain(self.bm, ["a"], "a"), 0)

    def test_unknown_and_zero_mask(self):
        self.assertEqual(marginal_gain(self.bm, [], "nope"), 0)
        self.assertEqual(marginal_gain(self.bm, [], "zero"), 0)
        self.assertEqual(marginal_gain(self.bm, ["zero"], "a"), 3)

    def test_submodularity(self):
        """边际增益随集合扩张而**不增** —— 子模性，贪心近似保证的来源。"""
        prev = None
        for selected in ([], ["a"], ["a", "b"]):
            g = marginal_gain(self.bm, selected, "dup")
            if prev is not None:
                self.assertLessEqual(g, prev)
            prev = g
        self.assertEqual(marginal_gain(self.bm, [], "dup"), 3)
        self.assertEqual(marginal_gain(self.bm, ["a"], "dup"), 0)


class TestGreedyCoverage(unittest.TestCase):
    def test_picks_largest_first(self):
        bm = {"a": to_bitset([0], N), "b": to_bitset([1, 2, 3], N),
              "c": to_bitset([4], N)}
        chosen, covered = greedy_coverage(bm, 2)
        self.assertEqual(chosen[0], "b")
        self.assertEqual(covered, 4)
        self.assertEqual(chosen, greedy_coverage(bm, 2)[0])  # 确定性

    def test_zero_gain_stops_early(self):
        m = to_bitset([0, 1], N)
        chosen, covered = greedy_coverage({"a": m, "b": m}, 5)
        self.assertEqual(chosen, ["a"])       # b 的增益为 0 → 提前停
        self.assertEqual(covered, 2)

    def test_budget_edges(self):
        bm = {"a": to_bitset([0, 1], N)}
        self.assertEqual(greedy_coverage(bm, 0), ([], 0))
        self.assertEqual(greedy_coverage(bm, -3), ([], 0))
        self.assertEqual(greedy_coverage({}, 3), ([], 0))
        self.assertEqual(greedy_coverage(bm, 99), (["a"], 2))  # k > n 无害

    def test_tie_break_is_lexicographic(self):
        m = to_bitset([0, 1], N)
        chosen, _ = greedy_coverage({"b": m, "a": m}, 1)
        self.assertEqual(chosen, ["a"])

    def test_approximation_ratio_vs_bruteforce(self):
        """覆盖函数单调子模 ⇒ 贪心 ≥ (1−1/e)·OPT。"""
        rng = random.Random(21)
        for trial in range(20):
            bm = _random_masks(seed=trial, n_tiles=6, universe=20, p=0.25)
            names = sorted(bm)
            k = rng.randint(1, 3)
            chosen, got = greedy_coverage(bm, k)
            self.assertLessEqual(len(chosen), k)
            best = 0
            for size in range(1, k + 1):
                for combo in itertools.combinations(names, size):
                    best = max(best, coverage(bm, list(combo)))
            opt = max(best, 0)
            with self.subTest(trial=trial, k=k, got=got, opt=opt):
                self.assertGreaterEqual(got, (1 - 1 / math.e) * opt - 1e-9)
                self.assertLessEqual(got, opt)

    def test_optimal_on_partition_instance(self):
        """互不重叠时贪心就是最优。"""
        bm = {f"t{i}": to_bitset([2 * i, 2 * i + 1], N) for i in range(4)}
        chosen, covered = greedy_coverage(bm, 2)
        self.assertEqual(covered, 4)
        self.assertEqual(len(chosen), 2)



class TestShapley(unittest.TestCase):
    def test_efficiency_exact_2_to_4(self):
        """**效率性**：Σφ = v(N) − v(∅)，n ≤ 4 走精确枚举。"""
        for trial in range(15):
            bm = _random_masks(seed=100 + trial, n_tiles=random.Random(trial).randint(2, 4))
            phi = shapley(bm)
            total = coverage(bm, list(bm))
            with self.subTest(trial=trial, n=len(bm)):
                self.assertAlmostEqual(total_attributed(phi), total, places=9)
                self.assertAlmostEqual(efficiency_gap(phi, bm), 0.0, places=9)
                self.assertEqual(set(phi), set(bm))

    def test_efficiency_sampled_any_n_samples(self):
        """采样量 1 / 7 / 200 都要精确满足效率性（望远镜求和的性质）。"""
        bm = _random_masks(seed=7, n_tiles=9, universe=32, p=0.2)
        total = coverage(bm, list(bm))
        for n_samples in (1, 2, 7, 200, 5000):
            with self.subTest(n_samples=n_samples):
                phi = shapley(bm, n_samples=n_samples, seed=3)
                self.assertAlmostEqual(total_attributed(phi), total, places=9)
                self.assertAlmostEqual(efficiency_gap(phi, bm), 0.0, places=9)

    def test_matches_subset_formula(self):
        """排列平均 == 子集权重公式（两条独立计算路径互证）。"""
        for trial in range(10):
            bm = _random_masks(seed=200 + trial, n_tiles=3, universe=12, p=0.35)
            got = shapley(bm)
            want = _brute_shapley(bm)
            for name in bm:
                with self.subTest(trial=trial, name=name):
                    self.assertAlmostEqual(got[name], want[name], places=9)

    def test_hand_computed_two_players(self):
        # A 覆盖 {0,1}，B 覆盖 {1}；v(A)=2, v(B)=1, v(AB)=2
        bm = {"A": to_bitset([0, 1], N), "B": to_bitset([1], N)}
        phi = shapley(bm)
        self.assertAlmostEqual(phi["A"], 1.5, places=9)
        self.assertAlmostEqual(phi["B"], 0.5, places=9)
        self.assertAlmostEqual(total_attributed(phi), 2.0, places=9)  # = v(N)-v(∅)

    def test_disjoint_tiles_get_own_masks(self):
        bm = {"a": to_bitset([0, 1], N), "b": to_bitset([5, 6, 7], N)}
        phi = shapley(bm)
        self.assertAlmostEqual(phi["a"], 2.0, places=9)
        self.assertAlmostEqual(phi["b"], 3.0, places=9)

    def test_identical_tiles_split_evenly(self):
        m = to_bitset([0, 1, 2, 3], N)
        bm = {"a": m, "b": m, "c": m}
        phi = shapley(bm)
        for name in bm:
            self.assertAlmostEqual(phi[name], 4 / 3, places=9)
        self.assertAlmostEqual(total_attributed(phi), 4.0, places=9)

    def test_dummy_player_gets_zero(self):
        bm = {"a": to_bitset([0, 1, 2], N), "z": 0}
        phi = shapley(bm)
        self.assertAlmostEqual(phi["z"], 0.0, places=12)
        self.assertAlmostEqual(phi["a"], 3.0, places=9)
        self.assertAlmostEqual(total_attributed(phi), 3.0, places=9)

    def test_symmetry(self):
        """对称的两个瓦片必须得到相等的 φ。"""
        bm = {"a": to_bitset([0, 1], N), "b": to_bitset([1, 2], N),
              "c": to_bitset([2, 0], N)}
        phi = shapley(bm)
        vals = list(phi.values())
        for v in vals[1:]:
            self.assertAlmostEqual(v, vals[0], places=12)

    def test_empty_and_single(self):
        self.assertEqual(shapley({}), {})
        only = {"a": to_bitset([0, 3], N)}
        self.assertEqual(shapley(only), {"a": 2.0})

    def test_deterministic_seed(self):
        bm = _random_masks(seed=5, n_tiles=8, universe=24, p=0.25)
        first = shapley(bm, n_samples=50, seed=42)
        second = shapley(bm, n_samples=50, seed=42)
        self.assertEqual(first, second)
        # 效率性不受随机性影响
        self.assertAlmostEqual(total_attributed(first), coverage(bm, list(bm)), places=9)

    def test_bad_n_samples_falls_back(self):
        bm = _random_masks(seed=9, n_tiles=6, universe=16, p=0.3)
        phi = shapley(bm, n_samples=0)          # 至少 1 个排列
        self.assertAlmostEqual(total_attributed(phi), coverage(bm, list(bm)), places=9)


class TestROI(unittest.TestCase):
    def setUp(self):
        self.bm = {
            "a": to_bitset([0, 1, 2], N),    # 独有 {0,1}，与 b 共享 2
            "b": to_bitset([2, 3], N),       # 独有 {3}
            "c": to_bitset([8], N),          # 独有 {8}
        }
        self.costs = {"a": 2.0, "b": 1.0, "c": 0.5}

    def test_leave_one_out_values(self):
        got = roi(self.bm, self.costs)
        # a: |{0,1,2} \ {2,3,8}| = 2, /2.0 = 1.0
        # b: |{2,3} \ {0,1,2,8}| = 1, /1.0 = 1.0
        # c: |{8} \ ...| = 1, /0.5 = 2.0
        self.assertAlmostEqual(got["a"], 1.0, places=12)
        self.assertAlmostEqual(got["b"], 1.0, places=12)
        self.assertAlmostEqual(got["c"], 2.0, places=12)

    def test_sorted_descending(self):
        got = roi(self.bm, self.costs)
        vals = list(got.values())
        self.assertEqual(vals, sorted(vals, reverse=True))
        self.assertEqual(list(got)[0], "c")
        self.assertEqual(list(got)[:2], ["c", "a"])   # 并列按名字
        self.assertEqual(list(got), ["c", "a", "b"])

    def test_roi_depends_on_reference_set(self):
        """留一法的参照集不同 → ROI 不同（重叠只在参照集里才算重叠）。"""
        alone = roi(self.bm, self.costs, selected=["a"])
        self.assertAlmostEqual(alone["a"], 3 / 2.0, places=12)
        with_b = roi(self.bm, self.costs, selected=["a", "b"])
        self.assertAlmostEqual(with_b["a"], 2 / 2.0, places=12)

    def test_zero_and_missing_cost(self):
        got = roi(self.bm, {"a": 0.0})
        self.assertEqual(got["a"], math.inf)          # 白送且有增益
        self.assertEqual(roi({"a": 0, "b": self.bm["b"]}, {"a": 0.0})["a"], 0.0)
        # 缺失 cost 默认 1.0
        self.assertAlmostEqual(roi(self.bm, {})["b"], 1.0, places=12)

    def test_empty_and_junk(self):
        self.assertEqual(roi({}, {}), {})
        self.assertEqual(roi(self.bm, self.costs, selected=[]), {})
        self.assertEqual(roi(self.bm, self.costs, selected=["nope"]), {})
        # 不在 bitmasks 里的名字被忽略
        self.assertEqual(set(roi(self.bm, self.costs, selected=["a", "zz"])), {"a"})
        # 重复名字去重
        self.assertEqual(list(roi(self.bm, self.costs, selected=["a", "a"])), ["a"])


class TestEmptyInputSafety(unittest.TestCase):
    def test_all_functions_on_empty(self):
        self.assertEqual(to_bitset([], 0), 0)
        self.assertEqual(popcount(0), 0)
        self.assertEqual(union({}), 0)
        self.assertEqual(coverage({}, []), 0)
        self.assertEqual(marginal_gain({}, [], "x"), 0)
        self.assertEqual(greedy_coverage({}, 3), ([], 0))
        self.assertEqual(shapley({}), {})
        self.assertEqual(roi({}, {}), {})
        self.assertEqual(total_attributed({}), 0.0)
        self.assertEqual(efficiency_gap({}, {}), 0.0)

    def test_weird_inputs_do_not_raise(self):
        self.assertEqual(greedy_coverage({}, "x"), ([], 0))  # type: ignore[arg-type]
        self.assertEqual(shapley({}, n_samples="x"), {})     # type: ignore[arg-type]
        self.assertEqual(roi({}, {}, selected=None), {})


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
