"""helix.gateway.sca.conformal 单元测试（纯 stdlib unittest，无 pytest）。

跑法（从 /root/444）:
    python3 -m unittest helix.tests.test_sca_conformal -v

覆盖重点（按"会真的给出错误保证"的优先级）:

* **分位数索引**：λ 必须取第 ⌈(n+1)(1−α)⌉ 个（1-based）分数，
  含浮点在整数边界上错一位的反例（α=0.3、n=9 → 第 7 个，不是第 8 个）。
* **边际覆盖**：经验覆盖率 ≥ 1−α（只对**边缘**成立，测试不许把它当条件覆盖）。
* **alpha 边界**：0 / 1 / 越界 / NaN / n=0 / 全同分 —— 全部不抛异常且方向正确。
* **calibrate_risk**：与暴力扫描对齐；风险随 λ **单调不减**（任务书方向写反了，
  这里明确断言正确的方向，并给出另一个口径下"不增"的量是什么）。
* **ACI**：只保证**长期均值**。用望远镜恒等式
  `mean_err == α − (α_{T+1} − α_1)/(γT)` 直接断言；并构造"错误率持续偏高"的
  序列验证 α_t 下降；裁剪到 [0,1]。
"""

from __future__ import annotations

import math
import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from helix.gateway.sca import conformal as conf  # noqa: E402
from helix.gateway.sca.conformal import (  # noqa: E402
    ACI,
    Calibration,
    calibrate,
    calibrate_risk,
    largest_feasible_lambda,
    empirical_risk,
    naive_sum_risk,
    risk_curve,
    verify_monotone,
)

INF = float("inf")
NEG_INF = float("-inf")


class TestTheoryDocumented(unittest.TestCase):
    """三个理论点必须写在 docstring 里（防止文档腐烂）。"""

    def test_conformal_docstring_states_marginal_and_exchangeability(self):
        doc = conf.__doc__ or ""
        self.assertIn("边际", doc)
        self.assertIn("可交换", doc)
        # 必须说清"不是条件覆盖"
        self.assertIn("条件覆盖", doc)

    def test_conformal_docstring_states_aci_long_run_only(self):
        doc = conf.__doc__ or ""
        self.assertIn("长期均值", doc)
        self.assertIn("O(1/(γT))", doc)
        self.assertIn("不保证", doc)

    def test_cannot_sum_per_tile_risk(self):
        """Σ per-tile risk 可以 >1，这种"保证"是真空话。"""
        summed = naive_sum_risk([0.09] * 12)
        self.assertAlmostEqual(summed, 1.08, places=12)
        self.assertGreater(summed, 1.0)
        # 同一个组合做整体校准，才能得到一个真正可用的阈值
        losses = [0.002] * 190 + [0.9] * 10
        lam = calibrate_risk(losses, 0.05)
        self.assertNotEqual(lam, NEG_INF)
        self.assertLessEqual(empirical_risk(losses, lam), 0.05)


class TestCalibrateQuantile(unittest.TestCase):
    def test_k_th_smallest_hand_computed(self):
        # (n, alpha) -> 期望的 1-based 序位 k = ceil((n+1)(1-alpha))
        cases = [
            (20, 0.10, 19),   # ceil(21*0.9)  = ceil(18.9)  = 19
            (19, 0.05, 19),   # ceil(20*0.95) = 19
            (100, 0.05, 96),  # ceil(101*0.95)= ceil(95.95)= 96
            (10, 0.50, 6),    # ceil(11*0.5)  = ceil(5.5)   = 6
            (9, 0.30, 7),     # ceil(10*0.7)  = 7（浮点会算成 7.000000000000001）
            (3, 0.25, 3),     # ceil(4*0.75)  = 3
        ]
        for n, alpha, k in cases:
            with self.subTest(n=n, alpha=alpha):
                scores = [float(i) for i in range(1, n + 1)]
                cal = calibrate(scores, alpha)
                self.assertEqual(cal.n, n)
                self.assertEqual(cal.lambda_, float(k), f"应为第 {k} 小")
                self.assertEqual(cal.alpha, alpha)
                # 经验覆盖率 ≥ 1-alpha（边际，不是条件）
                self.assertGreaterEqual(cal.coverage, 1.0 - alpha - 1e-12)

    def test_quantile_index_helper_directly(self):
        self.assertEqual(conf._quantile_index(20, 0.10), 19)
        self.assertEqual(conf._quantile_index(9, 0.30), 7)
        self.assertEqual(conf._quantile_index(0, 0.10), 0)
        self.assertEqual(conf._quantile_index(5, 1.0), 0)

    def test_lambda_monotone_in_alpha(self):
        """α 变大（目标更松"更好达到"= 覆盖要求更低）→ λ **不增大**。

        方向别搞反：k = ⌈(n+1)(1−α)⌉ 随 α 增大而减小，所以 λ 随 α 递减。
        "α 大 = 要求更严"是常见的直觉错误 —— α 是**风险**目标，越大越松。
        """
        scores = [float(i) for i in range(1, 51)]
        prev = INF
        for alpha in (0.02, 0.05, 0.1, 0.2, 0.4, 0.5, 0.9):
            cal = calibrate(scores, alpha)
            self.assertLessEqual(cal.lambda_, prev)
            prev = cal.lambda_
        # 端点定标：α→0 时 k=n+1 → +inf；α→1 时 k=0 → -inf
        self.assertEqual(calibrate(scores, 0.0).lambda_, INF)
        self.assertEqual(calibrate(scores, 1.0).lambda_, NEG_INF)

    def test_accept_boundary(self):
        cal = calibrate([1.0, 2.0, 3.0, 4.0], 0.25)  # k = ceil(5*0.75)=4 -> 4.0
        self.assertEqual(cal.lambda_, 4.0)
        self.assertTrue(cal.accept(4.0))          # 边界含
        self.assertTrue(cal.accept(-1.0))
        self.assertFalse(cal.accept(4.0000001))   # 略超即拒
        self.assertFalse(cal.accept(float("nan")))

    def test_all_ties(self):
        cal = calibrate([0.5] * 10, 0.1)
        self.assertEqual(cal.lambda_, 0.5)
        self.assertEqual(cal.coverage, 1.0)
        self.assertFalse(cal.vacuous)
        self.assertTrue(cal.accept(0.5))

    def test_infinite_score_kept_nan_dropped(self):
        cal = calibrate([0.1, float("nan"), float("inf")], 0.1)
        self.assertEqual(cal.n, 2)          # NaN 被丢，inf 保留
        self.assertEqual(cal.lambda_, INF)  # k=ceil(3*0.9)=3 -> 第 3 小 = inf

    def test_non_numeric_scores_dropped(self):
        cal = calibrate([1.0, "x", None, 2.0], 0.1)  # type: ignore[list-item]
        self.assertEqual(cal.n, 2)
        self.assertIsInstance(cal, Calibration)


class TestCalibrateEdgeCases(unittest.TestCase):
    def test_empty(self):
        for empty in ([], (), None):
            cal = calibrate(empty, 0.05)  # type: ignore[arg-type]
            self.assertEqual(cal.n, 0)
            self.assertEqual(cal.lambda_, INF)
            self.assertEqual(cal.coverage, 0.0)
            self.assertTrue(cal.vacuous)
            self.assertTrue(cal.accept(1e9))  # 无信息 → 接受一切

    def test_alpha_bounds(self):
        scores = [1.0, 2.0, 3.0, 4.0]
        # α <= 0：要求 100% 覆盖 → +inf
        for alpha in (0.0, -0.5, NEG_INF):
            cal = calibrate(scores, alpha)
            self.assertEqual(cal.lambda_, INF)
            self.assertEqual(cal.alpha, 0.0)
        # α >= 1：不需要覆盖 → -inf
        for alpha in (1.0, 1.5, INF):
            cal = calibrate(scores, alpha)
            self.assertEqual(cal.lambda_, NEG_INF)
            self.assertTrue(cal.rejects_all)
            self.assertFalse(cal.accept(-1e9))
        # NaN / 非数值 → 退化为 0.5，不抛异常
        for alpha in (float("nan"), "abc", None):  # type: ignore[arg-type]
            cal = calibrate(scores, alpha)
            self.assertEqual(cal.alpha, 0.5)

    def test_k_greater_than_n_gives_inf(self):
        """样本太少，给不出 1-α 的有限阈值 → 只能 +inf（并标记 vacuous）。"""
        cal = calibrate([float(i) for i in range(9)], 0.01)  # k=ceil(10*0.99)=10>9
        self.assertEqual(cal.lambda_, INF)
        self.assertTrue(cal.vacuous)

    def test_to_dict_is_json_safe(self):
        import json
        for alpha in (0.05, 1.0):
            d = calibrate([1.0, 2.0], alpha).to_dict()
            json.dumps(d)  # 不能有 Infinity/NaN
        self.assertIsNone(calibrate([1.0], 1.0).to_dict()["lambda"])

    def test_input_not_mutated(self):
        scores = [3.0, 1.0, 2.0]
        calibrate(scores, 0.1)
        self.assertEqual(scores, [3.0, 1.0, 2.0])


class TestEmpiricalRisk(unittest.TestCase):
    def test_formula_matches_definition(self):
        losses = [0.1, 0.2, 0.3, 0.4]
        n = len(losses)
        lam = 0.2
        expect = (n / (n + 1)) * (sum(x for x in losses if x <= lam) / n) + 1 / (n + 1)
        self.assertAlmostEqual(empirical_risk(losses, lam), expect, places=12)
        # 等价闭式：(Σ_{x<=λ} x + 1) / (n+1)
        self.assertAlmostEqual(empirical_risk(losses, lam),
                               (0.1 + 0.2 + 1.0) / (n + 1), places=12)

    def test_no_acceptance_still_has_plus_one_correction(self):
        losses = [0.5, 0.6, 0.7]
        self.assertAlmostEqual(empirical_risk(losses, -1.0), 1 / 4, places=12)

    def test_empty(self):
        self.assertEqual(empirical_risk([], 0.5), 1.0)

    def test_monotone_non_decreasing_in_lambda(self):
        """**方向纠正**：λ 增大 → 接受的样本变多 → R̂ 单调**不减**。

        任务书写的是"λ 增大时风险不增"，那是把 `1[s≤λ]` 看成了 `1[s>λ]`。
        本函数按任务给的定义式实现，所以方向是不减；测试同时断言另一边：
        "被拒绝集合的损失" Σ loss_i·1[s_i>λ] 才是随 λ **不增**的量。
        """
        losses = [0.02, 0.05, 0.05, 0.11, 0.4, 0.9]
        prev_risk = NEG_INF
        prev_rejected = INF
        for lam in [-1.0] + sorted(losses) + [1e9]:
            r = empirical_risk(losses, lam)
            rejected = sum(x for x in losses if x > lam)
            self.assertGreaterEqual(r, prev_risk - 1e-12)
            self.assertLessEqual(rejected, prev_rejected + 1e-12)
            prev_risk, prev_rejected = r, rejected

    def test_verify_monotone(self):
        self.assertTrue(verify_monotone([0.1, 0.2, 0.3]))
        self.assertTrue(verify_monotone([0.0] * 5 + [1.0]))
        self.assertTrue(verify_monotone([]))
        self.assertTrue(verify_monotone([0.7, 0.1, 0.3, 0.1]))

    def test_risk_curve(self):
        curve = risk_curve([0.2, 0.2, 0.5])
        self.assertEqual([lam for lam, _ in curve], [0.2, 0.5])
        n = 3
        self.assertAlmostEqual(curve[0][1], (0.4 + 1) / (n + 1), places=12)
        self.assertAlmostEqual(curve[1][1], (0.9 + 1) / (n + 1), places=12)


class TestCalibrateRisk(unittest.TestCase):
    def _brute_force(self, losses, alpha):
        """独立实现：在候选阈值上暴力扫最小可行 λ。"""
        cands = sorted(set(losses))
        for lam in cands:
            if empirical_risk(losses, lam) <= alpha:
                return lam
        return NEG_INF

    def test_matches_brute_force_on_random_data(self):
        rng = random.Random(7)
        for trial in range(30):
            n = rng.randint(1, 60)
            losses = [round(rng.random() * rng.choice([0.01, 0.1, 1.0]), 6)
                      for _ in range(n)]
            for alpha in (0.01, 0.05, 0.1, 0.2, 0.5):
                with self.subTest(trial=trial, alpha=alpha):
                    got = calibrate_risk(losses, alpha)
                    self.assertEqual(got, self._brute_force(losses, alpha))

    def test_minimal_lambda_is_feasible_and_minimal(self):
        losses = [0.002] * 190 + [0.9] * 10
        lam = calibrate_risk(losses, 0.05)
        self.assertAlmostEqual(lam, 0.002, places=12)
        self.assertLessEqual(empirical_risk(losses, lam), 0.05)
        # 更小的候选阈值（= 不接受的平凡解之外没有更小的候选）应不可行
        smaller = [x for x in sorted(set(losses)) if x < lam]
        for s in smaller:
            self.assertGreater(empirical_risk(losses, s), 0.05)

    def test_risk_non_increasing_in_alpha(self):
        """α 变松（更大）→ 最小可行 λ 不会变大（接受集只会扩张）。"""
        losses = [round(0.01 * i, 4) for i in range(1, 101)]
        prev = INF
        for alpha in (0.90, 0.50, 0.30, 0.15, 0.10):
            lam = calibrate_risk(losses, alpha)
            if lam == NEG_INF:
                continue
            self.assertLessEqual(lam, prev)
            prev = lam

    def test_infeasible_returns_neg_inf(self):
        # 全部 loss 都很大且 α 很小：+1/(n+1) 修正吃光预算
        self.assertEqual(calibrate_risk([1e6] * 5, 0.05), NEG_INF)
        # 零样本
        self.assertEqual(calibrate_risk([], 0.05), NEG_INF)

    def test_trivial_solution_excluded(self):
        """α 恰好等于 1/(n+1) 时，平凡解（一个都不接受）风险=0 可行，
        但它毫无用处 —— 本实现排除它，返回 -inf 而不是 -∞ 之外的花招。"""
        n = 19
        losses = [0.1] * n
        self.assertAlmostEqual(1 / (n + 1), 0.05, places=12)
        self.assertEqual(calibrate_risk(losses, 0.05), NEG_INF)
        # n 再大一点就有正解了：1/(n+1) < α
        losses_big = [0.01] * 100
        lam = calibrate_risk(losses_big, 0.05)
        self.assertAlmostEqual(lam, 0.01, places=12)

    def test_all_zero_loss_accept_all(self):
        # n=100 时 +1/(n+1)=0.0099 < α=0.05 → 全接受可行，λ=0
        losses = [0.0] * 100
        lam = calibrate_risk(losses, 0.05)
        self.assertEqual(lam, 0.0)
        self.assertAlmostEqual(empirical_risk(losses, lam), 1 / 101, places=12)
        # 同样的 loss，但 n 太小（n=10 → 1/11=0.0909 > 0.05）→ 不可行
        self.assertEqual(calibrate_risk([0.0] * 10, 0.05), NEG_INF)

    def test_alpha_at_least_one(self):
        losses = [0.3, 0.1, 0.2]
        self.assertAlmostEqual(calibrate_risk(losses, 1.0), 0.1, places=12)

    def test_alpha_zero(self):
        # α=0 要求风险恰好 0，而 +1/(n+1) 恒正 → 不可行
        self.assertEqual(calibrate_risk([0.0, 0.0], 0.0), NEG_INF)

    def test_ties_and_dirty_input(self):
        losses = [float("nan"), 0.5, 0.5, "x", 0.9]  # type: ignore[list-item]
        lam = calibrate_risk(losses, 0.2)
        # 清洗后 n=3: [0.5,0.5,0.9]；λ=0.5 时 R̂=(1.0+1)/4=0.5>0.2；λ=0.9 → (1.9+1)/4=0.725
        self.assertEqual(lam, NEG_INF)

    def test_input_not_mutated(self):
        losses = [0.3, 0.1, 0.2]
        calibrate_risk(losses, 0.2)
        self.assertEqual(losses, [0.3, 0.1, 0.2])


class TestLargestFeasibleLambda(unittest.TestCase):
    """实用端：风险随 λ 递增 ⇒ "最小可行 λ"在平凡端（几乎全拒），
    真正想要的是"最多接受多少还安全" —— 最大可行 λ。"""

    def test_both_ends_feasible_and_bracketed(self):
        losses = [round(0.001 * i, 4) for i in range(1, 101)]  # 0.001..0.100
        for alpha in (0.1, 0.2, 0.5):
            lo = calibrate_risk(losses, alpha)
            hi = largest_feasible_lambda(losses, alpha)
            with self.subTest(alpha=alpha):
                self.assertLessEqual(lo, hi)
                self.assertLessEqual(empirical_risk(losses, lo), alpha)
                self.assertLessEqual(empirical_risk(losses, hi), alpha)
                # 比 hi 更大的候选阈值必须已经越界
                bigger = [x for x in sorted(set(losses)) if x > hi]
                for x in bigger:
                    self.assertGreater(empirical_risk(losses, x), alpha)

    def test_minimal_end_is_the_conservative_one(self):
        """最小可行 λ 只接受极少数样本（平凡端），最大可行 λ 才接近全接受。"""
        losses = [0.001] * 5 + [0.9] * 5
        lo = calibrate_risk(losses, 0.06)          # (0+1)/11=0.09>0.06 → 不可行
        self.assertEqual(lo, NEG_INF)
        hi = largest_feasible_lambda(losses, 0.06)
        self.assertEqual(hi, NEG_INF)              # 连最小的也不可行
        # 放宽到 0.1：λ=0.001 时 (0.005+1)/11=0.0914 <= 0.1（全接受是 0.5005，不行）
        self.assertEqual(calibrate_risk(losses, 0.1), 0.001)
        self.assertEqual(largest_feasible_lambda(losses, 0.1), 0.001)
        # α=0.5 时全接受风险 0.5005 仍超一点 → 还是只能 0.001
        self.assertEqual(largest_feasible_lambda(losses, 0.5), 0.001)
        # α=0.51 跨过断崖 → 最大可行 λ 直接跳到全接受
        self.assertAlmostEqual((5 * 0.001 + 5 * 0.9 + 1) / 11, 0.5004545, places=6)
        self.assertEqual(largest_feasible_lambda(losses, 0.51), 0.9)

    def test_alpha_at_least_one_and_empty(self):
        self.assertEqual(largest_feasible_lambda([0.3, 0.1, 0.2], 1.0), 0.3)
        self.assertEqual(largest_feasible_lambda([], 0.2), NEG_INF)
        self.assertEqual(largest_feasible_lambda([0.1], 0.0), NEG_INF)

    def test_monotone_in_alpha(self):
        losses = [round(0.01 * i, 4) for i in range(1, 51)]
        prev = NEG_INF
        for alpha in (0.1, 0.2, 0.3, 0.5):
            hi = largest_feasible_lambda(losses, alpha)
            self.assertGreaterEqual(hi, prev)
            prev = hi


class TestACI(unittest.TestCase):
    def test_init(self):
        aci = ACI(0.05, 0.005)
        self.assertEqual(aci.alpha_t, 0.05)
        self.assertEqual(aci.alpha0, 0.05)
        self.assertEqual(aci.gamma, 0.005)
        self.assertEqual(aci.t, 0)
        self.assertEqual(aci.mean_error, 0.0)
        # α 越界被夹
        self.assertEqual(ACI(-1.0).alpha_t, 0.0)
        self.assertEqual(ACI(2.0).alpha_t, 1.0)

    def test_gamma_must_be_positive(self):
        for bad in (0.0, -0.1, float("nan"), INF):
            with self.assertRaises(ValueError):
                ACI(0.05, bad)

    def test_update_direction(self):
        """err=0 → α 上升；err=1 → α 下降（步长 = γ·α 与 γ·(1−α)）。"""
        aci = ACI(0.2, 0.01)
        self.assertAlmostEqual(aci.update(False), 0.2 + 0.01 * 0.2, places=12)
        aci = ACI(0.2, 0.01)
        self.assertAlmostEqual(aci.update(True), 0.2 - 0.01 * 0.8, places=12)

    def test_recurrence_exact(self):
        rng = random.Random(3)
        aci = ACI(0.1, 0.003)
        a = 0.1
        for _ in range(50):
            err = rng.random() < 0.12
            a = a + 0.003 * (0.1 - (1.0 if err else 0.0))
            a = min(1.0, max(0.0, a))
            self.assertAlmostEqual(aci.update(err), a, places=12)

    def test_long_run_mean_identity(self):
        """**长期均值**：mean_err = α − (α_{T+1} − α_1)/(γT)。

        这条恒等式的右侧就是那个 O(1/(γT)) 偏差项的精确形式；
        它成立的前提是**没有触发裁剪**（裁剪会破坏望远镜求和）。
        """
        alpha, gamma, T = 0.30, 0.001, 400
        rng = random.Random(11)
        aci = ACI(alpha, gamma)
        for _ in range(T):
            aci.update(rng.random() < 0.35)  # 错误率 0.35 > α=0.30
        predicted = alpha - (aci.alpha_t - alpha) / (gamma * T)
        self.assertAlmostEqual(aci.mean_error, predicted, places=9)
        # 没有触发裁剪（否则上式不成立）
        self.assertGreater(aci.alpha_t, 0.0)
        self.assertLess(aci.alpha_t, 1.0)
        # 界的形式：mean_err <= α + 1/(γT)
        self.assertLessEqual(aci.mean_error, alpha + 1.0 / (gamma * T))
        self.assertAlmostEqual(aci.long_run_bound(), alpha + 1.0 / (gamma * T),
                               places=6)

    def test_high_error_rate_pushes_alpha_down(self):
        """错误率**持续高于** α：α_t 必须一路下降（这是"抗漂移"的本体）。"""
        aci = ACI(0.05, 0.005)
        traj = [aci.alpha_t]
        rng = random.Random(5)
        for _ in range(200):
            traj.append(aci.update(rng.random() < 0.30))
        self.assertLess(traj[-1], traj[0])
        self.assertLess(traj[-1], 0.005)     # 已压到 α 附近的地板
        self.assertEqual(min(traj), 0.0)     # 途中确实触底（被裁剪在 0）
        self.assertTrue(all(0.0 <= x <= 1.0 for x in traj))
        # 整体趋势向下：后半段均值显著低于前半段
        half = len(traj) // 2
        self.assertLess(sum(traj[half:]) / len(traj[half:]),
                        sum(traj[:half]) / len(traj[:half]))
        self.assertGreater(aci.mean_error, 0.05)  # 真实错误率确实高于 α

    def test_all_errors_reach_zero_and_clip(self):
        aci = ACI(0.05, 0.005)
        for _ in range(100):
            aci.update(True)
        self.assertEqual(aci.alpha_t, 0.0)
        self.assertGreaterEqual(aci.alpha_t, 0.0)

    def test_no_errors_reach_one_and_clip(self):
        aci = ACI(0.5, 0.01)
        for _ in range(200):
            aci.update(False)
        self.assertEqual(aci.alpha_t, 1.0)

    def test_closed_loop_converges_near_alpha(self):
        """闭环：错误率由 α_t 自己决定（err ~ Bernoulli(α_t)），
        α_t 应停在 α 附近，长期均值也应接近 α。"""
        alpha, gamma, T = 0.05, 0.002, 20000
        rng = random.Random(13)
        aci = ACI(alpha, gamma)
        tail = []
        for t in range(T):
            err = rng.random() < aci.alpha_t
            aci.update(err)
            if t > T // 2:
                tail.append(aci.alpha_t)
        self.assertAlmostEqual(aci.mean_error, alpha, delta=0.01)
        self.assertAlmostEqual(sum(tail) / len(tail), alpha, delta=0.02)

    def test_run_reset_and_to_dict(self):
        aci = ACI(0.1, 0.01)
        traj = aci.run([True, False, True])
        self.assertEqual(len(traj), 3)
        self.assertEqual(aci.t, 3)
        self.assertEqual(aci.errors, 2)
        self.assertAlmostEqual(aci.mean_error, 2 / 3, places=12)
        d = aci.to_dict()
        self.assertEqual(d["t"], 3)
        self.assertIsInstance(d["long_run_bound"], float)
        aci.reset()
        self.assertEqual((aci.t, aci.errors, aci.alpha_t), (0, 0, 0.1))
        self.assertEqual(aci.long_run_bound(), INF)

    def test_empty_run(self):
        aci = ACI(0.05)
        self.assertEqual(aci.run([]), [])
        self.assertEqual(aci.mean_error, 0.0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
