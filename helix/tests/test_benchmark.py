"""helix.benchmark 的单元测试（纯标准库 unittest）。

覆盖：建模单调性 / 判据自洽 / mock 校准与确定性 / 清单增删 / 三条排序 /
内存判定 / 边际收益 / 报告要素 / HTTP provider（本地假 OpenAI 服务）/ CLI 端到端。

跑法（不需要任何模型或网络）：
    cd /root/444 && python3 -m unittest helix.tests.test_benchmark -v
    # 或
    cd /root/444 && python3 helix/tests/test_benchmark.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[2]
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

from helix.benchmark import (  # noqa: E402
    capability as cap,
    evalset,
    manifest,
    providers,
    report,
    scoring,
)


def _items(n: int = 16) -> list[dict]:
    return evalset.build_eval_set(n=n, seed=1337)


def _cands() -> list[dict]:
    cands, _ = manifest.load_candidates()
    return cands


# ---------------------------------------------------------------- 建模


class TestCapability(unittest.TestCase):
    def test_capacity_monotone_and_diminishing(self):
        c1, c15, c3 = cap.capacity(1.0), cap.capacity(1.5), cap.capacity(3.0)
        self.assertLess(c1, c15)
        self.assertLess(c15, c3)
        # 每 1B 参数带来的能力增量应该递减（1B→1.5B vs 1.5B→3B）
        per_b_first = (c15 - c1) / 0.5
        per_b_second = (c3 - c15) / 1.5
        self.assertGreater(per_b_first, per_b_second)

    def test_quantization_loss(self):
        self.assertGreater(cap.quant_factor(1.5, "Q8_0"), cap.quant_factor(1.5, "Q4_K_M"))
        self.assertGreater(cap.quant_factor(1.5, "Q4_K_M"), cap.quant_factor(1.5, "Q3_K_M"))
        # 小模型对量化更敏感
        self.assertGreater(cap.quant_loss_rate(1.0, "Q4_K_M"),
                           cap.quant_loss_rate(3.0, "Q4_K_M"))

    def test_latency_scales_with_params_and_bits(self):
        base = cap.latency_ms(1.5, "Q4_K_M", 120, 40)
        self.assertLess(base, cap.latency_ms(3.0, "Q4_K_M", 120, 40))
        self.assertLess(base, cap.latency_ms(1.5, "Q8_0", 120, 40))
        self.assertGreater(base, cap.latency_ms(1.0, "Q4_K_M", 120, 40))
        self.assertGreaterEqual(cap.latency_ms(1.5, "Q4_K_M", 120, 40), 1.0)

    def test_ram_and_fit(self):
        ram1b = cap.ram_estimate(0.9, 1.0)
        ram3b = cap.ram_estimate(2.2, 3.0)
        self.assertLess(ram1b["total_gb"], ram3b["total_gb"])
        self.assertEqual(cap.fit_verdict(ram1b["total_gb"], 2.6)["status"], "ok")
        fit3b = cap.fit_verdict(ram3b["total_gb"], 2.6)
        self.assertEqual(fit3b["status"], "oom")
        self.assertIn("装不下", fit3b["label"])
        # 3B 降上下文到 512 才有救
        self.assertEqual(cap.min_ctx_to_fit(2.2, 3.0, 2.6), 512)
        self.assertIsNone(cap.min_ctx_to_fit(5.0, 7.0, 2.6))

    def test_energy_and_power(self):
        self.assertGreater(cap.power_w(2.0), cap.power_w(0.9))
        e = cap.energy_j(2000, 1.2)
        self.assertGreater(e, 0)
        self.assertGreater(cap.energy_cost_usd(e), 0)


# ---------------------------------------------------------------- 评测集 / 判据


class TestEvalSet(unittest.TestCase):
    def test_shape_and_balance(self):
        items = evalset.build_eval_set(n=80, seed=1337)
        self.assertEqual(len(items), 80)
        summary = evalset.dataset_summary(items)
        self.assertTrue(all(v == 20 for v in summary["per_type"].values()))
        self.assertEqual(summary["per_difficulty"]["easy"]
                         + summary["per_difficulty"]["medium"]
                         + summary["per_difficulty"]["hard"], 80)
        self.assertEqual(len({it["id"] for it in items}), 80)

    def test_every_gold_passes_judge(self):
        for it in evalset.build_eval_set(n=80, seed=1337):
            res = evalset.judge(it, evalset.render_gold(it))
            self.assertTrue(res["correct"], f"{it['id']} gold 未通过: {res}")

    def test_every_wrong_fails_judge(self):
        for it in evalset.build_eval_set(n=80, seed=1337):
            for seed in range(3):
                ans = evalset.render_wrong(it, __import__("random").Random(seed))
                self.assertFalse(evalset.judge(it, ans)["correct"],
                                 f"{it['id']} 错误答案被误判为对: {ans!r}")

    def test_json_extraction_variants(self):
        obj = {"a": 1}
        for text in ('{"a": 1}', '```json\n{"a": 1}\n```', '好的，结果是 {"a": 1} 请查收'):
            self.assertEqual(evalset.extract_json_obj(text), obj)
        self.assertIsNone(evalset.extract_json_obj("没有 JSON"))

    def test_judge_rejects_empty(self):
        it = _items()[0]
        self.assertFalse(evalset.judge(it, "")["correct"])
        self.assertFalse(evalset.judge(it, "   ")["correct"])

    def test_estimate_tokens(self):
        self.assertGreater(evalset.estimate_tokens("中文一句话"), 3)
        self.assertGreaterEqual(evalset.estimate_tokens(""), 1)


# ---------------------------------------------------------------- mock provider


class TestMockProvider(unittest.TestCase):
    def test_triple_contract_and_determinism(self):
        cand = _cands()[0]
        item = _items()[0]
        prov = providers.MockProvider(cand)
        g1 = prov.generate(item["prompt"], meta={"item": item})
        g2 = providers.MockProvider(cand).generate(item["prompt"], meta={"item": item})
        self.assertEqual(g1.answer, g2.answer)
        self.assertEqual(g1.latency_ms, g2.latency_ms)
        answer, latency, tokens = g1.triple()          # 契约三元组
        self.assertEqual(answer, g1.answer)
        self.assertGreater(latency, 0)
        self.assertGreater(tokens, 0)

    def test_calibration_intended_equals_judged(self):
        """mock 的意图（答对/答错）必须和判据结果完全一致，否则 coverage 不可信。"""
        items = _items(16)
        for cand in _cands():
            prov = providers.MockProvider(cand)
            for item in items:
                gen = prov.generate(item["prompt"], meta={"item": item})
                got = evalset.judge(item, gen.answer)["correct"]
                self.assertEqual(bool(gen.meta["intended_correct"]), bool(got),
                                 f"{cand['name']} {item['id']}")

    def test_capability_tier_ordering(self):
        """大模型/高精度的期望覆盖率更高（否则排序没有意义）。"""
        items = _items(80)
        by_id = {c["id"]: c for c in _cands()}
        small = providers.MockProvider(by_id["llama-3.2-1b-instruct::Q4_K_M"])
        big = providers.MockProvider(by_id["qwen2.5-3b-instruct::Q4_K_M"])
        q4 = providers.MockProvider(by_id["qwen2.5-1.5b-instruct::Q4_K_M"])
        q8 = providers.MockProvider(by_id["qwen2.5-1.5b-instruct::Q8_0"])

        def cov(p):
            return sum(evalset.judge(it, p.generate(it["prompt"],
                                                    meta={"item": it}).answer)["correct"]
                       for it in items) / len(items)

        self.assertGreater(cov(big), cov(q4))
        self.assertGreater(cov(q4), cov(small))
        self.assertGreaterEqual(cov(q8), cov(q4))

    def test_latency_ordering(self):
        items = _items(8)
        by_id = {c["id"]: c for c in _cands()}
        q4 = providers.MockProvider(by_id["qwen2.5-1.5b-instruct::Q4_K_M"])
        q8 = providers.MockProvider(by_id["qwen2.5-1.5b-instruct::Q8_0"])
        b3 = providers.MockProvider(by_id["qwen2.5-3b-instruct::Q4_K_M"])

        def mean_ms(p):
            vals = [p.generate(it["prompt"], meta={"item": it}).latency_ms for it in items]
            return sum(vals) / len(vals)

        self.assertGreater(mean_ms(q8), mean_ms(q4))
        self.assertGreater(mean_ms(b3), mean_ms(q4))


# ---------------------------------------------------------------- 清单


class TestManifest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "candidates.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_generate_from_core(self):
        man, wrote = manifest.ensure_manifest(self.path)
        self.assertTrue(wrote)
        self.assertEqual(man["source"], "helix.core.CANDIDATES")
        self.assertGreaterEqual(len(man["candidates"]), 7)
        for c in man["candidates"]:
            for key in ("id", "name", "params_b", "quant", "est_ram_gb", "family"):
                self.assertIn(key, c)
            self.assertGreater(c["params_b"], 0)
            self.assertGreater(c["est_ram_gb"], 0)
        self.assertTrue(self.path.exists())

    def test_set_binary_survives_refresh(self):
        manifest.ensure_manifest(self.path)
        target = manifest.load_candidates(self.path)[0][0]
        manifest.set_binary(self.path, target["id"], "/root/models/x.gguf",
                            model_id="qwen-local")
        man, _ = manifest.ensure_manifest(self.path, refresh=True)
        kept = [c for c in man["candidates"] if c["id"] == target["id"]][0]
        self.assertEqual(kept["binary_path"], "/root/models/x.gguf")
        self.assertEqual(kept["model_id"], "qwen-local")
        self.assertEqual(kept["provider"], "http")

    def test_add_candidate(self):
        manifest.ensure_manifest(self.path)
        entry = manifest.add_candidate(self.path, "my-2b", 2.0, "Q5_K_M", 1.6,
                                       binary_path="/root/models/my2b.gguf")
        self.assertEqual(entry["origin"], "user")
        self.assertEqual(entry["family"], "generic")
        cands, _ = manifest.load_candidates(self.path)
        self.assertIn("my-2b::Q5_K_M", [c["id"] for c in cands])
        with self.assertRaises(ValueError):
            manifest.add_candidate(self.path, "my-2b", 2.0, "Q5_K_M", 1.6)

    def test_unknown_candidate_raises(self):
        manifest.ensure_manifest(self.path)
        with self.assertRaises(KeyError):
            manifest.set_binary(self.path, "no-such-model", "/tmp/x.gguf")

    def test_budget_override(self):
        self.assertGreater(manifest.device_budget_gb(), 0.1)
        old = os.environ.get("HELIX_RAM_BUDGET_GB")
        os.environ["HELIX_RAM_BUDGET_GB"] = "3.5"
        try:
            self.assertAlmostEqual(manifest.device_budget_gb(), 3.5)
        finally:
            if old is None:
                os.environ.pop("HELIX_RAM_BUDGET_GB", None)
            else:
                os.environ["HELIX_RAM_BUDGET_GB"] = old


# ---------------------------------------------------------------- 打分 / 排序


class TestScoring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.items = _items(80)
        cls.results = [scoring.run_candidate(providers.MockProvider(c), c, cls.items, 2.6)
                       for c in _cands()]
        cls.feasible = scoring.apply_rankings(cls.results)

    def test_metrics_ranges(self):
        for r in self.results:
            self.assertGreaterEqual(r.coverage, 0.0)
            self.assertLessEqual(r.coverage, 1.0)
            self.assertEqual(r.n, len(self.items))
            self.assertGreaterEqual(r.p50_ms, 0.0)
            self.assertGreaterEqual(r.p99_ms, r.p50_ms)
            self.assertGreater(r.cost_usd, 0.0)
            self.assertEqual(set(r.ranks), {"coverage", "value_cost", "value_latency"})

    def test_balanced_p50_removes_type_mixture_artifact(self):
        """同参数量/同量化的两个模型，平衡 p50 必须几乎一致（差异只能来自抖动）。"""
        same = [r for r in self.results
                if abs((r.candidate.get("params_b") or 0) - 3.0) < 1e-9]
        self.assertEqual(len(same), 2)
        a, b = same
        self.assertLess(abs(a.p50_ms - b.p50_ms) / a.p50_ms, 0.25)

    def test_composite_only_for_feasible(self):
        for r in self.results:
            if r.feasible:
                self.assertIsNotNone(r.composite)
                self.assertGreaterEqual(r.composite, 0.0)
                self.assertLessEqual(r.composite, 100.0)
            else:
                self.assertIsNone(r.composite)
        for r in self.feasible:
            self.assertTrue(r.feasible)

    def test_three_rankings(self):
        cov_order = sorted(self.results, key=lambda r: -r.coverage)
        self.assertEqual(cov_order[0].ranks["coverage"], 1)
        for r in self.results:
            self.assertGreaterEqual(r.ranks["value_cost"], 1)
            self.assertGreaterEqual(r.ranks["value_latency"], 1)

    def test_marginal_curve_diminishing(self):
        marg = scoring.marginal_table(self.results)
        self.assertGreaterEqual(len(marg), 3)
        ram = [m["ram_total_gb"] for m in marg]
        self.assertEqual(ram, sorted(ram))
        ppg = [m["pp_per_gb"] for m in marg if m["pp_per_gb"] is not None]
        self.assertGreaterEqual(len(ppg), 2)
        for prev, nxt in zip(ppg, ppg[1:]):
            self.assertLessEqual(nxt, prev + 1e-9, f"边际收益没有递减: {ppg}")

    def test_quant_loss_table(self):
        table = scoring.quant_loss_table(self.results)
        self.assertTrue(table)
        row = [t for t in table if t["name"] == "qwen2.5-1.5b-instruct"][0]
        self.assertEqual(row["low_quant"]["quant"], "Q4_K_M")
        self.assertEqual(row["high_quant"]["quant"], "Q8_0")
        self.assertGreater(row["delta_ram_gb"], 0)
        self.assertGreater(row["delta_p50_pct"], 0)

    def test_oom_table(self):
        oom = scoring.oom_table(self.results, 2.6)
        self.assertEqual(len(oom), 2)
        for o in oom:
            self.assertGreater(o["over_gb"], 0)

    def test_recommendation_and_paired_test(self):
        rec = scoring.build_recommendation(
            self.results, {"weights": scoring.DEFAULT_WEIGHTS, "budget_gb": 2.6},
            self.feasible)
        self.assertTrue(rec["winner"])
        self.assertEqual(rec["winner"], self.feasible[0].id)
        self.assertIn("runner_up", rec)
        self.assertGreaterEqual(rec["score_gap"], 0.0)
        paired = rec["paired_test"]
        self.assertIn("mcnemar_exact_p", paired)
        self.assertGreaterEqual(paired["mcnemar_exact_p"], 0.0)
        self.assertLessEqual(paired["mcnemar_exact_p"], 1.0)
        self.assertIn(rec["paired_test"]["verdict"], ("差异显著 (p<0.05)",
                                                      "差异接近噪声，建议都保留、用真实流量再定"))

    def test_sensitivity_variants(self):
        sens = scoring.sensitivity(self.results)
        self.assertEqual(len(sens), len(scoring.WEIGHT_VARIANTS))
        for s in sens:
            self.assertIn(s["winner"], [r.id for r in self.results])

    def test_dominated_candidates(self):
        dom = scoring.dominated_candidates(self.results)
        self.assertTrue(dom)
        for d in dom:
            self.assertNotEqual(d["id"], d["dominated_by"])


# ---------------------------------------------------------------- HTTP provider


class _FakeOpenAI(BaseHTTPRequestHandler):
    fail_next = False

    def log_message(self, *a):      # 安静
        pass

    def _send(self, code: int, obj: dict):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/health"):
            self._send(200, {"status": "ok"})
        else:
            self._send(404, {"error": "nope"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if type(self).fail_next:
            self._send(500, {"error": "boom"})
            return
        self._send(200, {
            "model": body.get("model", "fake"),
            "choices": [{"index": 0, "message": {"role": "assistant",
                                                 "content": "退款"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 2,
                      "total_tokens": 14},
        })


class TestHttpProvider(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeOpenAI)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}/v1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _FakeOpenAI.fail_next = False
        self.cand = {"name": "fake-model", "quant": "Q4_K_M", "params_b": 1.5,
                     "est_ram_gb": 1.2, "family": "qwen", "id": "fake::Q4_K_M"}

    def test_generate_parses_openai_response(self):
        prov = providers.HttpProvider(self.cand, base_url=self.base, timeout=5)
        gen = prov.generate("把这条消息分类…")
        self.assertTrue(gen.ok, gen.error)
        self.assertEqual(gen.answer, "退款")
        self.assertEqual(gen.tokens_in, 12)
        self.assertEqual(gen.tokens_out, 2)
        self.assertGreater(gen.latency_ms, 0)

    def test_health(self):
        prov = providers.HttpProvider(self.cand, base_url=self.base, timeout=5)
        ok, detail = prov.health()
        self.assertTrue(ok, detail)

    def test_error_is_captured_not_raised(self):
        _FakeOpenAI.fail_next = True
        prov = providers.HttpProvider(self.cand, base_url=self.base, timeout=5)
        gen = prov.generate("x")
        self.assertFalse(gen.ok)
        self.assertIn("500", gen.error)
        self.assertEqual(gen.answer, "")

    def test_connection_refused_is_captured(self):
        prov = providers.HttpProvider(self.cand, base_url="http://127.0.0.1:9/v1",
                                      timeout=2)
        gen = prov.generate("x")
        self.assertFalse(gen.ok)
        self.assertTrue(gen.error)

    def test_judge_integration_with_real_answer(self):
        """HTTP provider 的答案也要走同一套判据。"""
        items = _items(4)
        cls_item = [it for it in items if it["type"] == "classification"][0]
        prov = providers.HttpProvider(self.cand, base_url=self.base, timeout=5)
        gen = prov.generate(cls_item["prompt"], meta={"item": cls_item})
        judged = evalset.judge(cls_item, gen.answer)
        self.assertTrue(judged["correct"], judged)


# ---------------------------------------------------------------- 报告


class TestReport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from helix.benchmark import run as bench_run
        cls.tmp = tempfile.TemporaryDirectory()
        cfg = bench_run.RunConfig(out=Path(cls.tmp.name), demo=True, mirror=False,
                                  quiet=True, tasks=Path(cls.tmp.name) / "eval.jsonl",
                                  n_tasks=16)
        cls.payload = bench_run.execute(cfg, log=lambda *a, **k: None)
        cls.md = (Path(cls.tmp.name) / "selection.md").read_text(encoding="utf-8")
        cls.js = json.loads((Path(cls.tmp.name) / "selection.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_four_sections(self):
        for h in ("## 结论", "## 数字", "## 分档/建议", "## 方法与局限"):
            self.assertIn(h, self.md)

    def test_data_source_at_top(self):
        head = self.md.split("## 结论")[0]
        self.assertIn("数据来源", head)
        self.assertIn("MOCK", head)
        self.assertIn("非实测", head)

    def test_required_content(self):
        self.assertIn("装不下", self.md)
        self.assertIn("综合推荐", self.md)
        self.assertIn("第二名", self.md)
        self.assertIn("McNemar", self.md)
        self.assertIn("边际收益", self.md)
        self.assertIn("量化损失", self.md)
        self.assertNotIn("TODO", self.md)

    def test_json_payload(self):
        for key in ("candidates", "rankings", "recommendation", "oom", "marginal",
                    "quant_loss", "sensitivity", "assumptions", "limitations",
                    "data_source", "dataset"):
            self.assertIn(key, self.js)
        self.assertEqual(self.js["data_source"], "mock")
        self.assertEqual(self.js["dataset"]["n"], 16)
        winner = self.js["recommendation"]["winner"]
        self.assertTrue(winner)
        self.assertTrue(any(c["id"] == winner for c in self.js["candidates"]))
        for c in self.js["candidates"]:
            if c["feasible"]:
                self.assertIsNotNone(c["composite"])

    def test_terminal_table_no_ansi_when_color_off(self):
        text = report.build_terminal_summary(self.payload, color=False)
        self.assertNotIn("\033[", text)
        self.assertIn("推荐", text)
        colored = report.build_terminal_summary(self.payload, color=True)
        self.assertIn("\033[", colored)


# ---------------------------------------------------------------- llama-server


class TestLlamaServer(unittest.TestCase):
    def test_finds_vendor_binary(self):
        binary = providers.find_llama_server()
        self.assertTrue(binary, "vendor/llama-b13494/llama-server 应存在")
        self.assertTrue(Path(binary).exists())

    def test_command_construction(self):
        srv = providers.LlamaServer("/root/models/m.gguf", port=18099,
                                    ctx=1024, threads=2, threads_batch=3)
        cmd = srv.command()
        self.assertIn("-m", cmd)
        self.assertIn("/root/models/m.gguf", cmd)
        self.assertEqual(cmd[cmd.index("--port") + 1], "18099")
        self.assertEqual(cmd[cmd.index("-c") + 1], "1024")
        self.assertEqual(cmd[cmd.index("-t") + 1], "2")
        self.assertIn("/v1", srv.base_url)

    def test_missing_model_raises(self):
        srv = providers.LlamaServer("/root/models/definitely-not-here.gguf")
        with self.assertRaises(FileNotFoundError):
            srv.start()

    def test_name_guessing(self):
        self.assertEqual(providers.guess_quant_from_name("x-Q8_0.gguf"), "Q8_0")
        self.assertEqual(providers.guess_quant_from_name("x-q4_k_m.gguf"), "Q4_K_M")
        self.assertEqual(providers.guess_quant_from_name("x.gguf"), "Q4_K_M")
        self.assertAlmostEqual(providers.guess_params_from_name("qwen2.5-1.5b-instruct.gguf"), 1.5)
        self.assertAlmostEqual(providers.guess_params_from_name("smollm2-1.7b-instruct.gguf"), 1.7)
        self.assertEqual(providers.guess_params_from_name("model.gguf"), 0.0)


# ---------------------------------------------------------------- CLI 端到端


def _run_cli(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(WORKSPACE) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run([sys.executable, "-m", "helix.benchmark", *args],
                          cwd=str(WORKSPACE), capture_output=True, text=True,
                          timeout=timeout, env=env)


class TestCLI(unittest.TestCase):
    def test_help(self):
        cp = _run_cli(["--help"])
        self.assertEqual(cp.returncode, 0, cp.stderr)
        for cmd in ("run", "candidates", "gen-tasks", "set-binary", "selftest"):
            self.assertIn(cmd, cp.stdout)

    def test_run_demo_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            cp = _run_cli(["run", "--demo", "--out", td, "--no-mirror", "--quiet",
                           "--n", "16", "--tasks", os.path.join(td, "eval.jsonl")])
            self.assertEqual(cp.returncode, 0, cp.stderr)
            md = Path(td) / "selection.md"
            js = Path(td) / "selection.json"
            self.assertTrue(md.exists())
            self.assertTrue(js.exists())
            text = md.read_text(encoding="utf-8")
            self.assertIn("## 结论", text)
            self.assertIn("MOCK", text)
            data = json.loads(js.read_text(encoding="utf-8"))
            self.assertEqual(data["data_source"], "mock")
            self.assertEqual(data["dataset"]["n"], 16)

    def test_selftest(self):
        cp = _run_cli(["selftest"])
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        self.assertIn("SELFTEST PASSED", cp.stdout)

    def test_candidates_json(self):
        cp = _run_cli(["candidates", "--json"])
        self.assertEqual(cp.returncode, 0, cp.stderr)
        data = json.loads(cp.stdout)
        self.assertGreaterEqual(len(data["candidates"]), 7)

    def test_dry_run_model_path(self):
        cp = _run_cli(["run", "--model-path", "/tmp/whatever.gguf", "--dry-run"])
        # 模型不存在 → 清晰报错，不抛栈
        self.assertNotEqual(cp.returncode, 0)
        self.assertIn("不存在", cp.stderr + cp.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
