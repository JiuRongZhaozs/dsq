"""helix.metrics 单元/集成测试（纯 stdlib unittest，无 pytest）。

跑法（从 /root/444）:
    python3 helix/tests/test_metrics.py
    python3 -m unittest helix.tests.test_metrics -v

覆盖重点（按"看板不能骗人"的优先级）:
  * 中文字符宽度算 2、表格每行显示宽度严格相等（歪掉的表 = 不可信的仪表盘）
  * 每个指标在"没数据"时必须是 N/A + 原因，不能是 0
  * ACI 严格按 ts 顺序递推、公式正确、状态可持久化
  * 标签口径（不用 accepted 弱标签）、未知标签排除而不是当 0
  * 成本显式/推导来源区分；时延显式/推导来源计数
  * CRR 只从 cert.notes 解析，解析不到就 N/A
  * 门禁 PASS/FAIL/N/A 三态与缺口文案方向正确
  * 历史快照追加 + 趋势箭头
  * CLI 端到端：--help / dash --gate --demo --json
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from helix.core import ALPHA, Side, Task, Trace  # noqa: E402

from helix.metrics import (  # noqa: E402
    cluster_coverage,
    collect_warnings,
    commit_samples,
    compute_all,
    evaluate_gates,
    load_traces_file,
    make_demo_traces,
    parse_crr,
    percentile,
)
from helix.metrics.aci import Sample, load_state, replay, save_state  # noqa: E402
from helix.metrics.dataset import demo_summary  # noqa: E402
from helix.metrics.history import (  # noqa: E402
    TREND_ROWS,
    append_history,
    build_trend,
    load_history,
    render_trend,
)
from helix.metrics.indicators import (  # noqa: E402
    MIN_N_BY_METRIC,
    STATUS_LOW_N,
    STATUS_NA,
    STATUS_OK,
    Metric,
    side_cost,
)
from helix.metrics.report import build_snapshot, render_dashboard  # noqa: E402
from helix.metrics.textutil import (  # noqa: E402
    char_width,
    display_width,
    fmt_value,
    pad,
    render_table,
    truncate,
    wrap_display,
)

UNSET = object()


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------


def make_trace(
    i: int = 0,
    *,
    decision: str = "local_commit",
    ts: float = 1_000.0,
    text: str = "把发票金额汇总成一个表格",
    local_correct: object = UNSET,
    verified: object = UNSET,
    accepted: object = UNSET,
    local_latency: float = 100.0,
    cloud_latency: float = 200.0,
    local_cost: float = 0.0,
    cloud_cost: float = 0.0,
    local_model: str = "local-model",
    cloud_model: str = "deepseek-chat",
    local_tokens: tuple[int, int] = (0, 0),
    cloud_tokens: tuple[int, int] = (0, 0),
    cert: dict | None = None,
    meta: dict | None = None,
    skill: str = "",
) -> Trace:
    outcome: dict = {}
    if local_correct is not UNSET:
        outcome["local_correct"] = local_correct
    if verified is not UNSET:
        outcome["verified_correct"] = verified
    if accepted is not UNSET:
        outcome["accepted"] = accepted
    return Trace(
        trace_id=f"t-{i:04d}",
        ts=ts,
        task=Task(text=text, task_id=f"task-{i:04d}", ts=ts, skill=skill),
        local=Side(
            model=local_model,
            latency_ms=local_latency,
            cost_usd=local_cost,
            tokens_in=local_tokens[0],
            tokens_out=local_tokens[1],
            answer="local answer",
        ),
        cloud=Side(
            model=cloud_model,
            latency_ms=cloud_latency,
            cost_usd=cloud_cost,
            tokens_in=cloud_tokens[0],
            tokens_out=cloud_tokens[1],
            answer="cloud answer",
        ),
        decision=decision,
        cert=cert or {},
        outcome=outcome,
        meta=meta or {},
    )


def metrics_of(traces: list[Trace]) -> dict:
    return compute_all(traces).metrics


# ---------------------------------------------------------------------------
# 1. 终端宽度 / 表格对齐
# ---------------------------------------------------------------------------


class TestTextUtil(unittest.TestCase):
    def test_cjk_width_is_two(self):
        self.assertEqual(char_width("中"), 2)
        self.assertEqual(char_width("a"), 1)
        self.assertEqual(char_width("，"), 2)   # 全角标点
        self.assertEqual(display_width("中文abc"), 2 + 2 + 3)

    def test_pad_and_truncate_by_display_width(self):
        self.assertEqual(display_width(pad("中文", 6)), 6)
        self.assertEqual(display_width(pad("ab", 5, "right")), 5)
        # 宽度不齐时无法刚好填满（中文字符占 2 列），但绝不能超过目标宽度
        w = display_width(truncate("中文中文中文", 7))
        self.assertLessEqual(w, 7)
        self.assertGreaterEqual(w, 5)
        self.assertLessEqual(display_width(truncate("中文中文", 5)), 5)

    def test_table_lines_have_equal_display_width(self):
        headers = ["指标", "值", "n"]
        rows = [["自主率 ρ", "56.5%", "138"], ["CRR 工件覆盖", "N/A", "0"]]
        table = render_table(headers, rows, ["left", "right", "left"])
        widths = {display_width(line) for line in table.splitlines()}
        self.assertEqual(len(widths), 1, f"表格行宽度不一致: {widths}")

    def test_table_truncation_keeps_alignment(self):
        table = render_table(
            ["指标", "说明"], [["很长很长的指标名", "x" * 200]], max_col_widths=[8, 20]
        )
        widths = {display_width(line) for line in table.splitlines()}
        self.assertEqual(len(widths), 1)

    def test_wrap_display_respects_width(self):
        text = "这是一段很长的中文说明，里面夹杂 English words 和 paths/like/this/one"
        for line in wrap_display(text, 30):
            self.assertLessEqual(display_width(line), 32)  # 允许收尾标点溢出 2
        # 英文单词不被劈开（除非超长）
        joined = "".join(wrap_display(text, 30))
        self.assertEqual(joined.replace(" ", ""), text.replace(" ", ""))

    def test_fmt_value(self):
        self.assertEqual(fmt_value(None, "pct"), "N/A")
        self.assertEqual(fmt_value(0.5652, "pct"), "56.5%")
        self.assertEqual(fmt_value(0.000123, "usd"), "$0.000123")
        self.assertEqual(fmt_value(2284, "ms"), "2,284ms")


# ---------------------------------------------------------------------------
# 2. 分位数
# ---------------------------------------------------------------------------


class TestPercentile(unittest.TestCase):
    def test_nearest_rank(self):
        vals = [1.0, 2.0, 3.0, 4.0]
        self.assertEqual(percentile(vals, 50), 2.0)   # ceil(0.5*4)=2 -> 第2个
        self.assertEqual(percentile(vals, 99), 4.0)
        self.assertEqual(percentile([5.0], 50), 5.0)
        self.assertEqual(percentile([], 50), None)
        self.assertEqual(percentile([0.0, 0.0, 5.0], 50), 5.0)  # 非正数被忽略

    def test_metric_latency_stats(self):
        traces = [make_trace(i, local_latency=100 + i, cloud_latency=200 + i) for i in range(10)]
        m = metrics_of(traces)["latency"]
        stats = m.parts["stats"]
        self.assertEqual(stats["local"]["n"], 10)
        self.assertEqual(stats["cloud"]["n"], 10)
        self.assertEqual(stats["e2e"]["n"], 10)
        self.assertEqual(m.unit, "ms")


# ---------------------------------------------------------------------------
# 3. 自主率
# ---------------------------------------------------------------------------


class TestAutonomy(unittest.TestCase):
    def test_rate_and_skipped_excluded(self):
        traces = [
            make_trace(0, decision="local_commit"),
            make_trace(1, decision="local_commit"),
            make_trace(2, decision="escalate"),
            make_trace(3, decision="skipped"),
        ]
        m = metrics_of(traces)["autonomy_rate"]
        self.assertAlmostEqual(m.value, 2 / 3)
        self.assertEqual(m.n, 3)          # skipped 不进分母
        self.assertIn("2/3", m.detail)
        self.assertEqual(m.parts["local_commit"], 2)
        self.assertEqual(m.status, STATUS_LOW_N)  # n=3 < 30

    def test_retry_alt_metric(self):
        traces = [
            make_trace(0, decision="local_commit"),
            make_trace(1, decision="local_commit_after_retry"),
            make_trace(2, decision="escalate"),
        ]
        m = metrics_of(traces)["autonomy_rate"]
        self.assertAlmostEqual(m.value, 1 / 3)
        self.assertAlmostEqual(m.parts["alt_with_retry"], 2 / 3)

    def test_no_decided_is_na_with_reason(self):
        m = metrics_of([make_trace(0, decision="skipped")])["autonomy_rate"]
        self.assertIsNone(m.value)
        self.assertEqual(m.status, STATUS_NA)
        self.assertTrue(m.reason)


# ---------------------------------------------------------------------------
# 4. 提交错误率：标签口径
# ---------------------------------------------------------------------------


class TestCommitErrorLabels(unittest.TestCase):
    def test_labels_and_weak_label_excluded(self):
        traces = [
            make_trace(0, local_correct=False),
            make_trace(1, local_correct=True),
            make_trace(2, verified=False),          # local_correct 缺失 -> 用 verified
            make_trace(3, accepted=True),           # 只有 accepted -> 不计入（不循环论证）
        ]
        samples, unknown, sources = commit_samples(traces)
        self.assertEqual(len(samples), 3)
        self.assertEqual(unknown, 1)
        m = metrics_of(traces)["commit_error_rate"]
        self.assertAlmostEqual(m.value, 2 / 3)
        self.assertEqual(m.n, 3)
        self.assertEqual(m.parts["commit_unknown_labels"], 1)

    def test_only_accepted_is_na(self):
        m = metrics_of([make_trace(0, accepted=True)])["commit_error_rate"]
        self.assertIsNone(m.value)
        self.assertEqual(m.status, STATUS_NA)
        self.assertIn("accepted", m.reason)

    def test_escalate_verified_does_not_fake_commit_error(self):
        # escalate 的 verified_correct 说的是"云端最终答案"，不能拿来当"本地提交错误"
        traces = [make_trace(0, decision="escalate", verified=True)]
        m = metrics_of(traces)["commit_error_rate"]
        self.assertIsNone(m.value)


# ---------------------------------------------------------------------------
# 5. ACI：公式 / 顺序 / 持久化
# ---------------------------------------------------------------------------


class TestACI(unittest.TestCase):
    def test_update_formula_in_ts_order(self):
        # ts 乱序给出，必须按 ts 排序后逐条更新
        traces = [
            make_trace(0, ts=30.0, local_correct=False),  # err=1
            make_trace(1, ts=10.0, local_correct=True),   # err=0  <- 第一条
            make_trace(2, ts=20.0, local_correct=False),  # err=1
        ]
        samples, _, _ = commit_samples(traces)
        result = replay(samples)
        a = ALPHA
        a = a + 0.005 * (ALPHA - 0)     # 0.05025
        a = a + 0.005 * (ALPHA - 1)     # 0.0455
        a = a + 0.005 * (ALPHA - 1)     # 0.04075
        self.assertAlmostEqual(result.alpha, a, places=12)
        self.assertEqual(result.steps, 3)
        self.assertEqual([t["trace_id"] for t in result.tail], ["t-0001", "t-0002", "t-0000"])
        self.assertEqual([t["err"] for t in result.tail], [0, 1, 1])

    def test_same_ts_tie_break_is_deterministic(self):
        s1 = [Sample(ts=5.0, trace_id="b", err=1), Sample(ts=5.0, trace_id="a", err=0)]
        r1 = replay(s1)
        r2 = replay(list(reversed(s1)))
        self.assertEqual(r1.alpha, r2.alpha)
        self.assertEqual([t["trace_id"] for t in r1.tail], ["a", "b"])

    def test_clamped_counter(self):
        # 连续正确会把 alpha 往上推，上限 0.5 必须记账而不是静默截断
        samples = [Sample(ts=float(i), trace_id=f"s{i}", err=0) for i in range(2000)]
        result = replay(samples)
        self.assertLessEqual(result.alpha, 0.5 + 1e-12)
        self.assertGreater(result.clamped, 0)

    def test_persist_and_previous_alpha(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "aci.json"
            traces = [make_trace(0, ts=1.0, local_correct=True)]
            result = replay(commit_samples(traces)[0])
            save_state(path, result)
            state = load_state(path)
            self.assertEqual(state["steps"], 1)
            self.assertAlmostEqual(state["alpha"], result.alpha, places=6)
            self.assertAlmostEqual(state["target_alpha"], ALPHA)
            second = replay(commit_samples(traces)[0])
            state2 = save_state(path, second, previous_alpha=state["alpha"])
            self.assertAlmostEqual(state2["previous_alpha"], state["alpha"], places=6)

    def test_missing_state_file_is_empty_not_crash(self):
        self.assertEqual(load_state("/nonexistent/dir/aci.json"), {})


# ---------------------------------------------------------------------------
# 6. 无效升级率
# ---------------------------------------------------------------------------


class TestInvalidEscalation(unittest.TestCase):
    def test_unknown_labels_excluded(self):
        traces = [
            make_trace(0, decision="escalate", local_correct=True),
            make_trace(1, decision="escalate", local_correct=True),
            make_trace(2, decision="escalate", local_correct=False),
            make_trace(3, decision="escalate"),              # 未知 -> 排除
            make_trace(4, decision="local_commit", local_correct=True),  # 非升级
        ]
        m = metrics_of(traces)["invalid_escalation"]
        self.assertAlmostEqual(m.value, 2 / 3)
        self.assertEqual(m.n, 3)
        self.assertEqual(m.parts["escalate_total"], 4)
        self.assertEqual(m.parts["unknown"], 1)

    def test_no_labeled_escalation_is_na(self):
        m = metrics_of([make_trace(0, decision="escalate")])["invalid_escalation"]
        self.assertIsNone(m.value)
        self.assertEqual(m.status, STATUS_NA)
        self.assertTrue(m.reason)


# ---------------------------------------------------------------------------
# 7. 成本：显式 / 推导 / 不可计价
# ---------------------------------------------------------------------------


class TestCost(unittest.TestCase):
    def test_side_cost_sources(self):
        t = make_trace(0, local_cost=0.001, cloud_cost=0.002)
        self.assertEqual(side_cost(t.local), (0.001, "explicit"))
        self.assertEqual(side_cost(t.cloud), (0.002, "explicit"))

        t2 = make_trace(0, cloud_tokens=(1_000_000, 1_000_000))
        cost, src = side_cost(t2.cloud)
        self.assertEqual(src, "derived")
        self.assertAlmostEqual(cost, 0.27 + 1.10)

        t3 = make_trace(0)
        self.assertEqual(side_cost(t3.cloud), (0.0, "none"))

    def test_aggregate_skips_uncosted_tasks(self):
        traces = [
            make_trace(0, local_cost=0.001, cloud_cost=0.002),
            make_trace(1, cloud_tokens=(1_000_000, 1_000_000)),
            make_trace(2),  # 完全不可计价
        ]
        m = metrics_of(traces)["cost_per_task"]
        self.assertEqual(m.n, 2)
        self.assertAlmostEqual(m.parts["total_usd"], 1.373)
        self.assertAlmostEqual(m.value, 1.373 / 2)
        self.assertEqual(m.parts["n_unknown"], 1)
        self.assertEqual(m.status, STATUS_LOW_N)

    def test_all_uncosted_is_na(self):
        m = metrics_of([make_trace(0), make_trace(1)])["cost_per_task"]
        self.assertIsNone(m.value)
        self.assertEqual(m.status, STATUS_NA)
        self.assertTrue(m.reason)


# ---------------------------------------------------------------------------
# 8. 时延：显式 / 推导 / N/A
# ---------------------------------------------------------------------------


class TestLatency(unittest.TestCase):
    def test_explicit_and_derived(self):
        traces = [
            make_trace(0, decision="local_commit", meta={"e2e_ms": 500}),
            make_trace(1, decision="escalate", meta={}),          # 100+200=300
            make_trace(2, decision="local_commit", meta={}),      # max(100,200)=200
        ]
        m = metrics_of(traces)["latency"]
        self.assertEqual(m.parts["stats"]["e2e"]["n"], 3)
        self.assertEqual(m.parts["e2e_sources"], {"explicit": 1, "derived": 2})
        self.assertEqual(m.parts["stats"]["e2e"]["p50"], 300.0)
        self.assertEqual(m.parts["stats"]["e2e"]["p99"], 500.0)

    def test_no_latency_is_na(self):
        traces = [make_trace(0, local_latency=0.0, cloud_latency=0.0)]
        m = metrics_of(traces)["latency"]
        self.assertIsNone(m.value)
        self.assertEqual(m.status, STATUS_NA)
        self.assertIn("latency_ms", m.reason)

    def test_one_side_only_is_na_for_e2e(self):
        traces = [make_trace(0, local_latency=0.0, cloud_latency=200.0)]
        m = metrics_of(traces)["latency"]
        self.assertIsNone(m.value)
        self.assertEqual(m.status, STATUS_NA)
        # 但单侧明细仍然可看
        self.assertEqual(m.parts["stats"]["cloud"]["n"], 1)


# ---------------------------------------------------------------------------
# 9. CRR：只信 cert.notes
# ---------------------------------------------------------------------------


class TestCRR(unittest.TestCase):
    def test_parse_variants(self):
        cases = [
            ({"notes": ["crr=0.62"]}, (0.62, 1.0)),
            ({"notes": ["artifact_coverage=12/20"]}, (12.0, 20.0)),
            ({"notes": ["工件覆盖=1/4"]}, (1.0, 4.0)),
            ({"notes": ["crr=62%"]}, (0.62, 1.0)),
            ({"notes": [{"artifact_coverage": 3, "total_coverage": 5}]}, (3.0, 5.0)),
            ({"artifact_coverage": 2, "total_coverage": 8}, (2.0, 8.0)),
        ]
        for cert, expected in cases:
            got = parse_crr(make_trace(0, cert=cert))
            self.assertIsNotNone(got, f"未解析: {cert}")
            self.assertAlmostEqual(got[0], expected[0])
            self.assertAlmostEqual(got[1], expected[1])

    def test_invalid_and_absent_return_none(self):
        self.assertIsNone(parse_crr(make_trace(0, cert={"notes": ["artifact_coverage=25/20"]})))
        self.assertIsNone(parse_crr(make_trace(0, cert={"notes": ["crr=2.5"]})))
        self.assertIsNone(parse_crr(make_trace(0, cert={"notes": ["普通备注"]})))
        self.assertIsNone(parse_crr(make_trace(0)))

    def test_pooled_crr_and_na(self):
        traces = [
            make_trace(0, cert={"notes": ["artifact_coverage=6/10"]}),
            make_trace(1, cert={"notes": ["artifact_coverage=2/10"]}),
        ]
        m = metrics_of(traces)["crr"]
        self.assertAlmostEqual(m.value, 8 / 20)
        self.assertEqual(m.n, 2)

        na = metrics_of([make_trace(0)])["crr"]
        self.assertIsNone(na.value)
        self.assertEqual(na.status, STATUS_NA)
        self.assertIn("P2", na.reason)


# ---------------------------------------------------------------------------
# 10. 考卷 / 回归
# ---------------------------------------------------------------------------


class TestExam(unittest.TestCase):
    def test_na_without_p3_data(self):
        m = metrics_of([make_trace(0)])["exam"]
        self.assertIsNone(m.value)
        self.assertEqual(m.status, STATUS_NA)
        self.assertIn("P3", m.reason)

    def test_reads_meta_when_present(self):
        traces = [
            make_trace(0, meta={"exam_pass_rate": 1.0, "regression_breaks": 0}),
            make_trace(1, meta={"exam_pass_rate": 0.5, "regression_breaks": 2}),
        ]
        m = metrics_of(traces)["exam"]
        self.assertAlmostEqual(m.value, 0.75)
        self.assertEqual(m.parts["regression_breaks"], 2)

    def test_breaks_without_pass_rate_is_na(self):
        m = metrics_of([make_trace(0, meta={"regression_breaks": 1})])["exam"]
        self.assertIsNone(m.value)
        self.assertIn("回归退化数", m.reason)


# ---------------------------------------------------------------------------
# 11. 周度 ρ_rep
# ---------------------------------------------------------------------------


class TestRhoRep(unittest.TestCase):
    def test_cluster_coverage(self):
        texts = ["A B C"] * 5 + ["D E F"] * 3 + ["G"] + ["H"]
        from helix.core import minhash_signature

        sigs = [minhash_signature(t) for t in texts]
        res = cluster_coverage(sigs)
        self.assertEqual(res["clusters"], 4)
        self.assertAlmostEqual(res["rho_rep"], 1.0)
        self.assertEqual(res["top_sizes"][:2], [5, 3])

    def test_weekly_metric(self):
        base = datetime(2026, 1, 5, 12, 0, 0).timestamp()  # 周一，ISO 2026-W02
        week2 = base + 7 * 86400
        texts = ["把发票金额汇总成一个表格"] * 5 + ["排查日志里的 500 错误"] * 3 + ["一次性任务 A", "一次性任务 B"]
        traces = [make_trace(i, ts=base, text=t) for i, t in enumerate(texts)]
        traces += [make_trace(100 + i, ts=week2, text="把发票金额汇总成一个表格") for i in range(4)]

        m = metrics_of(traces)["weekly_rho_rep"]
        self.assertEqual(m.n, 4)                    # 最近周样本量
        self.assertAlmostEqual(m.value, 1.0)        # 4 条同文本 -> top 覆盖 100%
        weeks = m.parts["weeks"]
        self.assertEqual(len(weeks), 2)
        self.assertEqual(weeks[0]["n"], 10)
        self.assertAlmostEqual(weeks[0]["rho_rep"], 1.0)
        expected_week = datetime.fromtimestamp(base).isocalendar()
        self.assertEqual(weeks[0]["week"], f"{expected_week[0]}-W{expected_week[1]:02d}")
        self.assertEqual(m.parts["overall"]["n"], 14)

    def test_empty_text_is_na(self):
        m = metrics_of([make_trace(0, text="")])["weekly_rho_rep"]
        self.assertIsNone(m.value)
        self.assertEqual(m.status, STATUS_NA)


# ---------------------------------------------------------------------------
# 12. 门禁三态
# ---------------------------------------------------------------------------


def _metric(key, value, n, unit="pct", parts=None) -> Metric:
    return Metric(
        key=key,
        label=key,
        value=value,
        n=n,
        unit=unit,
        status=STATUS_OK if value is not None else STATUS_NA,
        parts=parts or {},
    )


class TestGates(unittest.TestCase):
    def _g1(self, rho, n_rho, inv, n_inv, n_traces=300, eff=None, n_eff=None,
            cf=None, n_cf=None):
        eff = rho if eff is None else eff
        n_eff = n_rho if n_eff is None else n_eff
        cf = rho if cf is None else cf
        n_cf = n_rho if n_cf is None else n_cf
        metrics = {
            "autonomy_rate": _metric("autonomy_rate", rho, n_rho),
            "effective_autonomy": _metric("effective_autonomy", eff, n_eff),
            "cloud_free_autonomy": _metric("cloud_free_autonomy", cf, n_cf),
            "invalid_escalation": _metric("invalid_escalation", inv, n_inv),
            "exam": _metric("exam", None, 0),
        }
        gates = evaluate_gates(metrics, n_traces, [])
        return gates["G1"], gates

    def test_pass(self):
        g1, gates = self._g1(0.60, 100, 0.10, 100)
        self.assertEqual(g1["conclusion"], "PASS")
        self.assertEqual(gates["G0"]["conclusion"], "PASS")  # 300 >= 200
        self.assertEqual([it["status"] for it in g1["items"]], ["PASS", "PASS", "PASS", "PASS"])

    def test_fail_with_direction_words(self):
        from helix.metrics.gates import describe_failure

        g1, _ = self._g1(0.40, 100, 0.30, 100, eff=0.30, cf=0.01)
        self.assertEqual(g1["conclusion"], "FAIL")
        self.assertEqual(g1["failed"], ["自主率 ρ", "有效自主率", "云端无关自主率", "无效升级率"])
        low = describe_failure(g1["items"][0])
        high = describe_failure(g1["items"][3])
        self.assertIn("<", low)
        self.assertIn("差", low)
        self.assertIn(">", high)
        self.assertIn("超出", high)

    def test_low_n_is_not_pass(self):
        g1, _ = self._g1(0.60, 10, 0.10, 10)
        self.assertEqual(g1["conclusion"], "N/A")
        self.assertEqual(g1["items"][0]["status"], "N/A")
        self.assertIn("样本不足", g1["items"][0]["note"])

    def test_no_data_is_not_pass(self):
        g1, _ = self._g1(None, 0, None, 0)
        self.assertEqual(g1["conclusion"], "N/A")

    def test_g0_insufficient_traces_fails(self):
        g1, gates = self._g1(0.60, 100, 0.10, 100, n_traces=150)
        self.assertEqual(gates["G0"]["conclusion"], "FAIL")
        self.assertEqual(gates["G2"]["conclusion"], "N/A")
        self.assertEqual(gates["G3"]["conclusion"], "N/A")


# ---------------------------------------------------------------------------
# 13. 告警 / 诚实性
# ---------------------------------------------------------------------------


class TestHonesty(unittest.TestCase):
    def test_empty_traces_all_na_with_reasons(self):
        bundle = compute_all([])
        for key, m in bundle.metrics.items():
            self.assertIsNone(m.value, f"{key} 在无数据时不应有值")
            self.assertEqual(m.status, STATUS_NA, key)
            self.assertTrue(m.reason, f"{key} 的 N/A 必须说明原因")

    def test_low_n_warning_text(self):
        traces = [make_trace(i, local_correct=True) for i in range(5)]
        warnings = collect_warnings(compute_all(traces).metrics)
        self.assertTrue(any("样本不足" in w and "结论不可信" in w for w in warnings))

    def test_status_low_n_thresholds(self):
        traces = [make_trace(i, local_correct=True) for i in range(10)]
        m = compute_all(traces).metrics["commit_error_rate"]
        self.assertEqual(m.status, STATUS_LOW_N)
        self.assertLess(m.n, MIN_N_BY_METRIC["commit_error_rate"])


# ---------------------------------------------------------------------------
# 14. demo 数据 + 端到端 & 趋势
# ---------------------------------------------------------------------------


class TestDemoAndHistory(unittest.TestCase):
    def test_demo_is_150_and_labeled(self):
        traces = make_demo_traces()
        self.assertEqual(len(traces), 150)
        summary = demo_summary(traces)
        self.assertEqual(summary["n"], 150)
        self.assertEqual(summary["decisions"]["local_commit"], 78)
        self.assertEqual(summary["decisions"]["escalate"], 48)
        # 刻意留了"未知标签"样本，验证排除逻辑
        self.assertGreater(summary["labeled_commits"], 0)
        self.assertLess(summary["labeled_commits"], 90)

    def test_demo_metrics_expectations(self):
        bundle = compute_all(make_demo_traces())
        metrics = bundle.metrics
        self.assertAlmostEqual(metrics["autonomy_rate"].value, 78 / 138)
        self.assertAlmostEqual(metrics["invalid_escalation"].value, 12 / 46)
        self.assertEqual(metrics["commit_error_rate"].n, 84)
        self.assertIsNone(metrics["crr"].value)   # P2 前必须 N/A
        self.assertIsNone(metrics["exam"].value)  # P3 前必须 N/A
        self.assertIsNotNone(metrics["weekly_rho_rep"].value)
        self.assertEqual(bundle.aci.steps, 84)

    def test_history_append_load_and_trend_arrows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dashboard_history.jsonl"
            base = {k: None for k, _, _ in TREND_ROWS}

            def rec(ts, **vals):
                m = dict(base)
                m.update(vals)
                return {
                    "ts": ts,
                    "mode": "demo",
                    "n_traces": 150,
                    "metrics": m,
                    "gates": {"G1": "FAIL"},
                }

            append_history(
                path,
                rec(1000.0, autonomy_rate=0.50, cost_mean=0.002, invalid_escalation=0.30),
            )
            append_history(
                path,
                rec(2000.0, autonomy_rate=0.55, cost_mean=0.001, invalid_escalation=0.30),
            )
            append_history(
                path,
                rec(3000.0, autonomy_rate=0.55, cost_mean=0.001, invalid_escalation=0.30),
            )
            records = load_history(path)
            self.assertEqual(len(records), 3)

            trend = build_trend(records, 3, path)
            text = render_trend(trend)
            self.assertIn("↑", text)   # 自主率上升
            self.assertIn("↓", text)   # 成本下降
            self.assertIn("→", text)   # 持平
            self.assertIn("*", text)   # demo 标记

    def test_trend_empty_history_note(self):
        trend = build_trend([], 5, "/tmp/not-exists.jsonl")
        self.assertEqual(trend["available"], 0)
        self.assertTrue(trend["note"])
        self.assertIn("无历史快照", render_trend(trend))

    def test_dashboard_rendering_aligned_and_honest(self):
        traces = make_demo_traces()
        bundle = compute_all(traces)
        gates = evaluate_gates(bundle.metrics, len(traces), traces)
        snapshot = build_snapshot(
            mode="demo",
            traces=traces,
            bundle=bundle,
            gates=gates,
            source={"mode": "demo", "seed": 1},
            load_note="合成轨迹",
            warnings=collect_warnings(bundle.metrics),
            demo_info=demo_summary(traces),
            show_gate_details=True,
        )
        text = render_dashboard(snapshot)
        lines = text.splitlines()

        # 每个表格块内所有行显示宽度必须一致（这是"表不歪"的硬断言）
        blocks: list[list[str]] = []
        cur: list[str] = []
        for line in lines:
            if "|" in line:
                cur.append(line)
            elif cur:
                blocks.append(cur)
                cur = []
        if cur:
            blocks.append(cur)
        self.assertGreaterEqual(len(blocks), 4)
        for block in blocks:
            widths = {display_width(line) for line in block}
            self.assertEqual(len(widths), 1, f"表格块宽度不一致: {widths}")

        # 表格不能宽到手机上必然折行
        self.assertLessEqual(max(display_width(line) for line in lines if "|" in line), 100)
        # 八指标都必须出现
        for label in ("自主率 ρ", "提交错误率", "无效升级率", "每任务成本", "p50/p99 时延",
                      "CRR 工件覆盖", "考卷/回归", "周度 ρ_rep"):
            self.assertIn(label, text)
        # N/A 必须带原因，而不是静默的 0
        self.assertIn("N/A", text)
        self.assertIn("P2 前无工件数据", text)
        self.assertIn("P3 前无考卷数据", text)

    def test_snapshot_json_serializable(self):
        traces = make_demo_traces()
        bundle = compute_all(traces)
        gates = evaluate_gates(bundle.metrics, len(traces), traces)
        snapshot = build_snapshot(
            mode="demo",
            traces=traces,
            bundle=bundle,
            gates=gates,
            source={"mode": "demo", "seed": 1},
            load_note="",
            warnings=[],
            demo_info=demo_summary(traces),
        )
        payload = json.dumps(snapshot, ensure_ascii=False)
        self.assertIn("autonomy_rate", payload)
        self.assertIn("weekly_rho_rep", payload)


# ---------------------------------------------------------------------------
# 15. 真实 trace 读取容错
# ---------------------------------------------------------------------------


class TestLoadTraces(unittest.TestCase):
    def test_missing_file_gives_reason_not_crash(self):
        traces, note = load_traces_file("/tmp/definitely-missing-traces.jsonl")
        self.assertEqual(traces, [])
        self.assertIn("不存在", note)

    def test_bad_lines_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "traces.jsonl"
            good = make_trace(0).to_json()
            path.write_text(good + "\n{broken json}\n\n" + make_trace(1).to_json() + "\n", encoding="utf-8")
            traces, note = load_traces_file(path)
            self.assertEqual(len(traces), 2)
            self.assertIn("跳过", note)


# ---------------------------------------------------------------------------
# 16. CLI 端到端（subprocess，和验收命令一致）
# ---------------------------------------------------------------------------


class TestCLI(unittest.TestCase):
    def _run(self, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        return subprocess.run(
            [sys.executable, "-m", "helix.metrics", *args],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )

    def test_help(self):
        for args in (("--help",), ("dash", "--help")):
            res = self._run(*args)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("dash", res.stdout)

    def test_no_subcommand_prints_help(self):
        res = self._run()
        self.assertEqual(res.returncode, 0)
        self.assertIn("usage", res.stdout)

    def test_dash_gate_demo_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run("dash", "--gate", "--demo", "--json", "--state-dir", tmp)
            self.assertEqual(res.returncode, 0, res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(len(data["metrics"]), 10)
            self.assertEqual(data["gates"]["G1"]["conclusion"], "FAIL")
            self.assertAlmostEqual(data["metrics"]["autonomy_rate"]["value"], 78 / 138)
            self.assertAlmostEqual(data["metrics"]["invalid_escalation"]["value"], 12 / 46)
            self.assertEqual(data["metrics"]["crr"]["status"], "NO_DATA")
            self.assertEqual(data["metrics"]["exam"]["status"], "NO_DATA")
            self.assertEqual(data["aci"]["steps"], 84)
            self.assertAlmostEqual(data["aci"]["alpha"], 0.046, places=3)
            # 状态目录隔离：ACI 状态必须落到指定目录
            self.assertTrue((Path(tmp) / "aci.json").exists())
            self.assertTrue((Path(tmp) / "dashboard_history.jsonl").exists())

    def test_dash_gate_demo_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run("dash", "--gate", "--demo", "--state-dir", tmp)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("G1 总结论: FAIL", res.stdout)
            self.assertIn("ACI 当前 alpha", res.stdout)
            self.assertIn("无效升级率", res.stdout)

    def test_trend_after_two_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            for seed in ("1", "2", "3"):
                res = self._run("dash", "--demo", "--seed", seed, "--json", "--state-dir", tmp)
                self.assertEqual(res.returncode, 0, res.stderr)
            res = self._run("dash", "--demo", "--seed", "4", "--trend", "3", "--state-dir", tmp)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("趋势", res.stdout)
            self.assertIn("↑", res.stdout)   # 不同 seed 的 ACI alpha / 成本必然有变化
            self.assertIn("G1", res.stdout)

    def test_mutually_exclusive_demo_and_traces(self):
        res = self._run("dash", "--demo", "--traces", "/tmp/x.jsonl")
        self.assertEqual(res.returncode, 2)

    def test_bad_trend_value(self):
        res = self._run("dash", "--demo", "--trend", "0")
        self.assertEqual(res.returncode, 2)

    def test_missing_traces_renders_all_na(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run(
                "dash", "--traces", str(Path(tmp) / "none.jsonl"), "--gate",
                "--state-dir", tmp, "--json",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["n_traces"], 0)
            self.assertEqual(data["gates"]["G1"]["conclusion"], "N/A")
            for key, m in data["metrics"].items():
                self.assertIsNone(m["value"], key)
                self.assertEqual(m["status"], "NO_DATA", key)


if __name__ == "__main__":
    unittest.main(verbosity=2)
