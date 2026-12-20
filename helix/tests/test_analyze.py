"""helix.analyze 单元测试（标准库 only）。

运行方式（任选其一）::

    cd /root/444
    python3 -m unittest discover -s helix/tests -t . -v
    python3 helix/tests/test_analyze.py

覆盖: 聚类阈值单调性、五个数字的非退化取值、报告四段式与"数值/怎么算/
样本量/置信度"四要素、分档边界、N_MIN 可训判定、mock 适配器标注、空日志。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

# 允许 `python3 helix/tests/test_analyze.py` 直接运行
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.analyze import (  # noqa: E402
    analyze_traces,
    generate_demo_traces,
    load_input,
    render_markdown,
    write_reports,
)
from helix.analyze.clustering import build_signatures, cluster_at_tau, coverage  # noqa: E402
from helix.analyze.demo import (  # noqa: E402
    DEMO_N,
    FAMILIES,
    load_demo_traces,
    write_traces,
)
from helix.analyze.numbers import (  # noqa: E402
    TAU_GRID,
    build_records,
    classify,
    entities_of,
    is_mock_trace,
    jaccard_sets,
    template_similarity,
)
from helix.core.config import H0, N_MIN, TOP_K_CLUSTERS  # noqa: E402
from helix.core.schema import Side, Task, Trace  # noqa: E402

SECTIONS = ["## 结论", "## 数字", "## 分档/建议", "## 方法与局限"]


def _trace(text: str, local_ans: str = "答案", cloud_ans: str = "答案",
           decision: str = "local_commit", outcome: dict | None = None,
           local_ok: bool = True, cloud_ok: bool = True,
           mock: bool = False) -> Trace:
    return Trace(
        task=Task(text=text),
        local=Side(model="qwen2.5-1.5b-instruct", answer=local_ans, ok=local_ok),
        cloud=Side(model="deepseek-chat", answer=cloud_ans, ok=cloud_ok),
        decision=decision,
        outcome=outcome or {},
        meta={"mock": mock},
    )


class TestClustering(unittest.TestCase):
    def test_same_text_merges(self):
        sigs = build_signatures(["帮我提取发票金额 a3f2", "帮我提取发票金额 a3f2",
                                 "完全不同的任务：解释牛顿第二定律"])
        c = cluster_at_tau(sigs, 0.80)
        self.assertEqual(c.n_clusters, 2)
        cov = coverage(c, top_k=1)
        self.assertAlmostEqual(cov["rho"], 2 / 3, places=6)

    def test_threshold_monotonic(self):
        """tau 升高，簇数不减、rho 不增（同一份签名）。"""
        traces = generate_demo_traces(120, seed=7)
        sigs = build_signatures([t.text for t in traces])
        prev_rho, prev_clusters = 1.01, 0
        for tau in (0.6, 0.7, 0.8, 0.9):
            c = cluster_at_tau(sigs, tau)
            cov = coverage(c, TOP_K_CLUSTERS)
            self.assertLessEqual(cov["rho"], prev_rho + 1e-9, f"tau={tau} 时 rho 反升")
            self.assertGreaterEqual(c.n_clusters, prev_clusters, f"tau={tau} 时簇数反降")
            prev_rho, prev_clusters = cov["rho"], c.n_clusters

    def test_pairs_mode_exact_for_small_n(self):
        sigs = build_signatures(["任务 A", "任务 B"])
        self.assertEqual(cluster_at_tau(sigs, 0.8).pair_mode, "exact")


class TestEntities(unittest.TestCase):
    def test_numbers_and_ids(self):
        ents = entities_of("金额 1280.50 元，日期 2024-03-12，文件 report_v2.json")
        self.assertIn("1280.50", ents)
        self.assertIn("2024-03-12", ents)
        self.assertTrue(any("report_v2.json" == e for e in ents))

    def test_empty_sets_are_equal(self):
        self.assertEqual(jaccard_sets(frozenset(), frozenset()), 1.0)
        self.assertEqual(jaccard_sets(frozenset({"1"}), frozenset({"1", "2"})), 0.5)

    def test_template_similarity(self):
        self.assertEqual(template_similarity("金额 num 元", "金额 num 元"), 1.0)
        self.assertLess(template_similarity("金额 num 元", "摘要 num"), 1.0)
        self.assertEqual(template_similarity("", "x"), 0.0)


class TestLabels(unittest.TestCase):
    def test_priority_local_correct(self):
        recs = build_records([
            _trace("t1", "金额 10 元", "金额 99 元",
                   outcome={"local_correct": True}),
        ])
        self.assertEqual(recs[0].label_source, "local_correct")
        self.assertTrue(recs[0].label)

    def test_weak_label_agrees_on_same_template(self):
        recs = build_records([_trace("t2", "金额 10 元", "金额 99 元")])
        # 模板一致（数字被抹掉）+ 实体不同 → 弱标注应为 False（金额不同）
        self.assertEqual(recs[0].label_source, "weak")
        self.assertFalse(recs[0].label)
        recs = build_records([_trace("t3", "金额 10 元", "金额 10 元")])
        self.assertTrue(recs[0].label)

    def test_accepted_only_counts_on_commit(self):
        recs = build_records([
            _trace("t4", "答案 x", "答案 y", decision="local_commit",
                   outcome={"accepted": False}),
            _trace("t5", "答案 x", "答案 y", decision="escalate",
                   outcome={"accepted": False}),
        ])
        self.assertEqual(recs[0].label_source, "accepted")
        self.assertFalse(recs[0].label)
        self.assertEqual(recs[1].label_source, "weak")

    def test_local_failure_is_incorrect(self):
        recs = build_records([_trace("t6", "", "答案", local_ok=False)])
        self.assertEqual(recs[0].label_source, "local_call_failed")
        self.assertFalse(recs[0].label)


class TestDemo(unittest.TestCase):
    def test_count_and_determinism(self):
        a = generate_demo_traces(200, seed=42)
        b = generate_demo_traces(200, seed=42)
        self.assertEqual(len(a), DEMO_N)
        self.assertEqual([t.text for t in a], [t.text for t in b])
        self.assertEqual([t.local.answer for t in a], [t.local.answer for t in b])

    def test_family_weights_sum(self):
        self.assertEqual(sum(f["weight"] for f in FAMILIES), 200)

    def test_write_and_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "demo.jsonl"
            traces = generate_demo_traces(30, seed=3)
            write_traces(traces, p)
            back = load_demo_traces(p)
            self.assertEqual(len(back), 30)
            self.assertEqual(back[0].text, traces[0].text)


class TestAnalyzePipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.res = analyze_traces(generate_demo_traces(200, seed=20241219),
                                 source_path="demo", mode="synthetic")

    def test_five_numbers_present(self):
        five = self.res["five_numbers"]
        for key in ("rho_rep", "h_s_min", "kappa", "p_L",
                    "cost_ratio_cL_over_cA", "speculative_worthwhile"):
            self.assertIn(key, five)
        self.assertTrue(0.0 <= five["rho_rep"] <= 1.0)
        self.assertTrue(0.0 <= five["kappa"] <= 1.0)
        self.assertTrue(0.0 <= five["p_L"] <= 1.0)

    def test_tau_sensitivity_grid(self):
        sens = self.res["rho_rep"]["sensitivity"]
        self.assertEqual([s["tau"] for s in sens], list(TAU_GRID))
        for s in sens:
            self.assertTrue(0.0 <= s["rho"] <= 1.0)

    def test_hs_buckets_consistent(self):
        hs = self.res["hs"]
        total = (len(hs["trainable"]) + len(hs["underpowered"])
                 + len(hs["not_trainable"]))
        self.assertEqual(total, len(hs["clusters"]))
        for c in hs["trainable"]:
            self.assertLess(c["h_s"], H0)
            self.assertGreaterEqual(c["n"], N_MIN)
        for c in hs["underpowered"]:
            self.assertLess(c["h_s"], H0)
            self.assertLess(c["n"], N_MIN)

    def test_tier_letter(self):
        self.assertIn(self.res["tier"]["code"], ("A", "B", "C"))
        self.assertEqual(len(self.res["tier"]["recommendations"]), 3)

    def test_cost_identity(self):
        cost = self.res["cost"]
        if cost["ratio"] is not None:
            self.assertAlmostEqual(cost["ratio"]["c_A"], 1.0)
        if cost["threshold_a"] is not None:
            self.assertAlmostEqual(
                cost["threshold_a"],
                (cost["c_L"] + cost["c_v"]) / cost["c_A"], places=6)

    def test_markdown_sections_and_four_elements(self):
        md = render_markdown(self.res)
        idx = [md.find(s) for s in SECTIONS]
        self.assertTrue(all(i >= 0 for i in idx), "缺少约定的一级段落")
        self.assertEqual(idx, sorted(idx), "四段式顺序不对")
        for marker in ("**数值**", "**怎么算**", "**样本量**", "**置信度/局限**"):
            self.assertEqual(md.count(marker), 5,
                             f"{marker} 应每个数字各出现一次（5 次数）")

    def test_json_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            written = write_reports(self.res, td, mirror=False)
            self.assertEqual(len(written), 2)
            data = json.loads((Path(td) / "p0.json").read_text(encoding="utf-8"))
            self.assertEqual(data["five_numbers"]["rho_rep"],
                             self.res["five_numbers"]["rho_rep"])
            md = (Path(td) / "p0.md").read_text(encoding="utf-8")
            self.assertIn("## 结论", md)


class TestTrainableRule(unittest.TestCase):
    def test_identical_cluster_crosses_n_min(self):
        """300 条同任务同答案 → H_s=0 且 n≥N_MIN → 必须进「值得训练」。"""
        traces = [_trace("统一的发票提取任务 a3f2", "金额 10 元", "金额 10 元",
                         outcome={"local_correct": True})
                  for _ in range(N_MIN)]
        res = analyze_traces(traces, source_path="synthetic", mode="synthetic")
        self.assertEqual(res["rho_rep"]["n_clusters"], 1)
        self.assertAlmostEqual(res["rho_rep"]["value"], 1.0)
        self.assertEqual(res["hs"]["n_trainable"], 1)
        c = res["hs"]["trainable"][0]
        self.assertEqual(c["n"], N_MIN)
        self.assertLess(c["h_s"], H0)
        self.assertEqual(res["tier"]["code"], "A")


class TestClassify(unittest.TestCase):
    def _kappa(self, value=0.95, passed=True):
        return {"value": value, "gate_pass": passed}

    def _hs(self, trainable=1, under=0, clusters=None):
        return {"n_trainable": trainable, "n_underpowered": under,
                "clusters": clusters or []}

    def test_boundaries(self):
        cases = [(0.71, "A"), (0.70, "B"), (0.55, "B"), (0.40, "B"), (0.39, "C"), (0.0, "C")]
        for rho, want in cases:
            got = classify(rho, 500, self._kappa(), self._hs())["code"]
            self.assertEqual(got, want, f"rho={rho} 应分到 {want}，实际 {got}")

    def test_no_data(self):
        out = classify(None, 0, {"value": None, "gate_pass": False}, self._hs(0))
        self.assertEqual(out["code"], "N/A")
        self.assertEqual(len(out["recommendations"]), 3)

    def test_recommendations_mention_threshold(self):
        out = classify(0.69, 200, self._kappa(0.6, False), self._hs(0, 3))
        self.assertEqual(out["code"], "B")
        self.assertIn("300", " ".join(out["recommendations"]))
        self.assertIn("0.9", " ".join(out["recommendations"]))


class TestMockAndEmpty(unittest.TestCase):
    def test_mock_detected(self):
        traces = [_trace("任务一", mock=True), _trace("任务二", mock=False)]
        self.assertTrue(is_mock_trace(traces[0]))
        self.assertFalse(is_mock_trace(traces[1]))
        res = analyze_traces(traces, source_path="x", mode="real")
        self.assertEqual(res["source"]["n_mock"], 1)
        self.assertTrue(any("mock" in w for w in res["warnings"]))
        self.assertIn("mock 适配器", render_markdown(res))

    def test_empty_traces_still_render(self):
        res = analyze_traces([], source_path="missing.jsonl")
        self.assertEqual(res["tier"]["code"], "N/A")
        self.assertEqual(res["source"]["n_traces"], 0)
        md = render_markdown(res)
        for s in SECTIONS:
            self.assertIn(s, md)
        with tempfile.TemporaryDirectory() as td:
            write_reports(res, td, mirror=False)
            self.assertTrue((Path(td) / "p0.md").exists())
            self.assertTrue((Path(td) / "p0.json").exists())


class TestCLI(unittest.TestCase):
    def test_help(self):
        import subprocess
        root = Path(__file__).resolve().parents[2]
        p = subprocess.run([sys.executable, "-m", "helix.analyze", "--help"],
                           cwd=root, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("report", p.stdout)
        self.assertIn("demo", p.stdout)




def _task_lines(n: int = 8) -> list[dict]:
    """任务清单格式的行（只有 task.text，没有 model 输出）。"""
    texts = [
        "帮我把发票里的金额和日期提取出来",
        "把这段会议记录总结成三条要点",
        "给这条工单打一个类别标签",
        "计算这两个日期相差多少天",
        "把这句话翻译成英文",
        "为什么这段代码会报错",
        "打开设置并关闭蓝牙",
        "把这段会议记录总结成三条要点",
    ]
    return [{"task_id": f"t{i}", "ts": 1_700_000_000 + i, "session_id": "s1",
             "text": texts[i % len(texts)], "source": "dsh_session", "meta": {}}
            for i in range(n)]


class TestTaskListInput(unittest.TestCase):
    """第二类输入：纯任务清单（无 model 输出）→ 只算 ρ_rep / H_s_task。"""

    @classmethod
    def setUpClass(cls):
        cls.td = tempfile.TemporaryDirectory()
        cls.path = Path(cls.td.name) / "tasks.jsonl"
        cls.path.write_text(
            "\n".join(json.dumps(d, ensure_ascii=False) for d in _task_lines(8)) + "\n",
            encoding="utf-8")
        cls.loaded = load_input(cls.path)
        cls.res = analyze_traces(cls.loaded.traces, source_path=str(cls.path),
                                 input_kind=cls.loaded.analysis_kind)

    @classmethod
    def tearDownClass(cls):
        cls.td.cleanup()

    def test_loader_detects_tasks(self):
        self.assertEqual(self.loaded.kind, "tasks")
        self.assertEqual(self.loaded.analysis_kind, "tasks")
        self.assertFalse(self.loaded.has_model_output)
        self.assertEqual(len(self.loaded.traces), 8)
        self.assertEqual(self.loaded.n_skipped, 0)
        # 任务行不允许被当成"本地调用失败"
        recs = build_records(self.loaded.traces, no_output=True)
        self.assertEqual([r.label_source for r in recs], ["no_model_output"] * 8)

    def test_rho_and_task_side_entropy(self):
        five = self.res["five_numbers"]
        self.assertIsNotNone(five["rho_rep"])
        self.assertTrue(0.0 <= five["rho_rep"] <= 1.0)
        self.assertIsNotNone(five["h_s_task_min"])
        self.assertIn(self.res["tier"]["code"], ("A", "B", "C"))

    def test_unavailable_numbers_are_none(self):
        self.assertIsNone(self.res["p_L"]["value"])
        self.assertIsNone(self.res["kappa"]["value"])
        self.assertIsNone(self.res["cost"]["ratio"])
        self.assertIsNone(self.res["five_numbers"]["h_s_min"])
        self.assertFalse(self.res["hs"]["h_s_available"])
        self.assertEqual(self.res["hs"]["n_trainable"], 0)
        # 缺数据不能算门禁不通过，要是 N/A
        self.assertIsNone(self.res["gates"]["kappa_min"]["pass"])

    def test_report_marks_na_not_fake_zero(self):
        md = render_markdown(self.res)
        for sec in SECTIONS:
            self.assertIn(sec, md)
        self.assertEqual(md.count("**数值**"), 5)
        self.assertIn("N/A", md)
        self.assertIn("任务侧", md)
        self.assertIn("不可判定", md)

    def test_cli_tasks_flag(self):
        import subprocess
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as td:
            p = subprocess.run(
                [sys.executable, "-m", "helix.analyze", "report",
                 "--tasks", str(self.path), "--out", td, "--no-mirror"],
                cwd=root, capture_output=True, text=True, timeout=120)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue((Path(td) / "p0.md").exists())
            data = json.loads((Path(td) / "p0.json").read_text(encoding="utf-8"))
            self.assertEqual(data["source"]["input_kind"], "tasks")
            self.assertIsNone(data["p_L"]["value"])

    def test_repeated_tasks_only_give_rho(self):
        """重复任务：ρ 高 → 档位 A，但可训判定仍不可用。"""
        lines = [dict(d, task_id=f"x{i}") for i, d in
                 enumerate([_task_lines(1)[0]] * 300)]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "many.jsonl"
            p.write_text("\n".join(json.dumps(d, ensure_ascii=False) for d in lines) + "\n",
                         encoding="utf-8")
            loaded = load_input(p)
            res = analyze_traces(loaded.traces, source_path=str(p),
                                 input_kind=loaded.analysis_kind)
        self.assertAlmostEqual(res["five_numbers"]["rho_rep"], 1.0)
        self.assertEqual(res["tier"]["code"], "A")
        self.assertEqual(res["hs"]["n_trainable"], 0)   # 没有答案 → 不能说可训
        self.assertFalse(res["hs"]["h_s_available"])


class TestMixedInput(unittest.TestCase):
    def test_mixed_file_trace_plus_task(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "mixed.jsonl"
            trace = _trace("把这段会议记录总结成三条要点",
                           local_ans="摘要 num", cloud_ans="摘要 num",
                           outcome={"local_correct": True})
            lines = [trace.to_dict()] + _task_lines(3)
            p.write_text("\n".join(json.dumps(d, ensure_ascii=False) for d in lines) + "\n",
                         encoding="utf-8")
            loaded = load_input(p)
            self.assertEqual(loaded.kind, "mixed")
            self.assertEqual(loaded.analysis_kind, "trace")
            res = analyze_traces(loaded.traces, source_path=str(p),
                                 input_kind=loaded.analysis_kind)
        # 任务行不应污染 p_L：只有那条 trace 有标注
        self.assertEqual(res["p_L"]["n_labeled"], 1)
        self.assertEqual(res["p_L"]["value"], 1.0)

    def test_bad_lines_are_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.jsonl"
            p.write_text('{"task_id":"a","text":"任务一"}\nnot-json\n{"foo":1}\n',
                         encoding="utf-8")
            loaded = load_input(p)
        self.assertEqual(len(loaded.traces), 1)
        self.assertEqual(loaded.n_skipped, 2)
        self.assertEqual(loaded.kind, "tasks")


if __name__ == "__main__":
    unittest.main(verbosity=2)
