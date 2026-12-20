"""helix.runner 单元测试（纯标准库 unittest）。

运行方式（两种都可）::

    cd /root/444 && python3 -m unittest helix.tests.test_runner -v
    cd /root/444 && python3 helix/tests/test_runner.py

覆盖：mock 确定性/梯度、失败隔离与 Side.error、决策矩阵、重试、
成本表、Trace 往返、批量文件解析、ingest 去重、CLI 端到端。
所有用例只写临时目录，不污染 data/logs/traces.jsonl。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[2]
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

from helix.core import COST_TABLE, Task, Trace  # noqa: E402
from helix.runner.adapters import (  # noqa: E402
    Adapter,
    AdapterError,
    MockAdapter,
    build_adapters,
)
from helix.runner.oracle import (  # noqa: E402
    answer_matches,
    canonical_answer,
    detect_kind,
    difficulty_of,
)
from helix.runner.pipeline import (  # noqa: E402
    answers_agree,
    cost_for,
    ingest_file,
    load_tasks_file,
    run_batch,
    run_task,
    summarize,
)
from helix.runner.synth import DEMO_COUNT, make_demo_tasks  # noqa: E402


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class FailingAdapter(Adapter):
    kind = "test"
    name = "failing"
    model = "failing-model"

    def __init__(self, message: str = "boom"):
        self.message = message

    def generate(self, prompt: str) -> dict:
        raise AdapterError(self.message)


class FixedAdapter(Adapter):
    kind = "test"
    name = "fixed"
    model = "fixed-model"

    def __init__(self, answer: str, ok: bool = True):
        self.answer = answer
        self.ok = ok

    def generate(self, prompt: str) -> dict:
        if not self.ok:
            raise AdapterError("fixed failure")
        return {
            "answer": self.answer,
            "latency_ms": 1.0,
            "tokens_in": 5,
            "tokens_out": 3,
            "model": self.model,
        }


class FlakyAdapter(Adapter):
    kind = "test"
    name = "flaky"
    model = "flaky-model"

    def __init__(self):
        self.calls = 0

    def generate(self, prompt: str) -> dict:
        self.calls += 1
        if self.calls == 1:
            raise AdapterError("transient failure")
        return {
            "answer": "ok",
            "latency_ms": 2.0,
            "tokens_in": 2,
            "tokens_out": 1,
            "model": self.model,
        }


# ---------------------------------------------------------------------------
# mock 适配器：确定性 / 梯度 / 失败注入
# ---------------------------------------------------------------------------


class TestMockAdapter(unittest.TestCase):
    def test_same_prompt_same_output(self):
        prompt = "计算：3 的 4 次方是多少？"
        a = MockAdapter(name="a", model="m1", competence=0.8)
        b = MockAdapter(name="a", model="m1", competence=0.8)
        first = a.generate(prompt)
        self.assertEqual(first, a.generate(prompt))
        self.assertEqual(first, b.generate(prompt))
        self.assertIn("answer", first)
        for key in ("latency_ms", "tokens_in", "tokens_out", "model"):
            self.assertIn(key, first)

    def test_different_prompt_differs(self):
        a = MockAdapter(competence=0.9, difficulty_penalty=0.0, fail_rate=0.0)
        self.assertNotEqual(a.generate("任务甲")["answer"], a.generate("任务乙")["answer"])

    def test_deterministic_gradient(self):
        """简单任务答对率显著高于复杂任务（ρ_rep / p_L 的前提）。"""
        adapter = MockAdapter(competence=0.90, difficulty_penalty=0.80)
        easy_prompts = [
            f"判断这条评论是正面还是负面：第{i}条，服务很好。"
            for i in range(200)
        ]
        hard_prompts = [
            f"请分步骤推理并写出代码：第{i}题，设计一个函数比较两组数据的统计显著性，"
            "说明假设、计算过程和最终结论。"
            for i in range(200)
        ]
        easy = [
            answer_matches(adapter.generate(p)["answer"], canonical_answer(p))
            for p in easy_prompts
        ]
        hard = [
            answer_matches(adapter.generate(p)["answer"], canonical_answer(p))
            for p in hard_prompts
        ]
        easy_rate = sum(easy) / len(easy)
        hard_rate = sum(hard) / len(hard)
        self.assertGreater(
            easy_rate,
            hard_rate + 0.15,
            f"难度梯度不足: easy={easy_rate:.2f} hard={hard_rate:.2f}",
        )
        self.assertGreater(easy_rate, 0.5)
        self.assertLess(hard_rate, 0.9)

    def test_fail_rate_is_deterministic(self):
        adapter = MockAdapter(fail_rate=1.0)
        with self.assertRaises(AdapterError):
            adapter.generate("任意任务")
        adapter2 = MockAdapter(fail_rate=0.0)
        self.assertTrue(adapter2.generate("任意任务")["answer"])

    def test_build_adapters_mock(self):
        local, cloud = build_adapters(mock=True)
        self.assertTrue(local.is_mock)
        self.assertTrue(cloud.is_mock)
        self.assertEqual(local.generate("测试")["model"], "qwen2.5-1.5b-instruct")
        self.assertEqual(cloud.generate("测试")["model"], "deepseek-chat")


# ---------------------------------------------------------------------------
# oracle：类型 / 难度 / 判分
# ---------------------------------------------------------------------------


class TestOracle(unittest.TestCase):
    def test_detect_kind(self):
        cases = {
            "把这段话总结成一句话：今天下雨了。": "summarize",
            "把这句话翻译成英文：今天可能下雨。": "translate",
            "从文本中抽取金额和日期：金额 12 元，日期 2026-01-01。": "extract",
            "判断这条评论是正面还是负面：很好。": "classify",
            "计算：45 减 18 等于多少？": "math",
            "写一个 Python 函数判断回文，并给出测试用例。": "code",
            "帮我制定一个三步计划：两周内完成部署。": "plan",
            "问：HELIX 的目标是什么？资料：降低云端成本。": "qa",
        }
        for text, expected in cases.items():
            self.assertEqual(detect_kind(text), expected, text)

    def test_difficulty_range_and_gradient(self):
        easy = difficulty_of("判断这条评论是正面还是负面：很好。")
        hard = difficulty_of(
            "请分步骤推理并写出代码：设计一个函数比较两组数据的统计显著性，"
            "说明假设、计算过程和最终结论。"
        )
        self.assertGreaterEqual(easy, 0.0)
        self.assertLessEqual(hard, 1.0)
        self.assertGreater(hard, easy + 0.2)
        self.assertEqual(difficulty_of("同一句话"), difficulty_of("同一句话"))

    def test_canonical_answer_deterministic(self):
        text = "把这段话总结成一句话：今天下雨了。"
        self.assertEqual(canonical_answer(text), canonical_answer(text))
        self.assertTrue(canonical_answer(text).startswith("摘要#"))
        self.assertTrue(answer_matches(canonical_answer(text), canonical_answer(text)))
        self.assertFalse(answer_matches("别的答案", canonical_answer(text)))
        self.assertFalse(answer_matches("", canonical_answer(text)))


# ---------------------------------------------------------------------------
# 单条双跑：决策矩阵 / 失败隔离 / 重试 / 成本
# ---------------------------------------------------------------------------


class TestRunTask(unittest.TestCase):
    def test_both_agree_local_commit(self):
        trace = run_task(
            Task(text="任务", meta={"gold": "答案A"}),
            FixedAdapter("答案A"),
            FixedAdapter("答案A"),
            retries=0,
        )
        self.assertEqual(trace.decision, "local_commit")
        self.assertTrue(trace.cert["consistency"])
        self.assertTrue(trace.cert["passed"])
        self.assertTrue(trace.outcome["local_correct"])
        self.assertTrue(trace.outcome["cloud_correct"])
        self.assertFalse(trace.outcome["escalation_was_needed"])
        self.assertTrue(trace.outcome["accepted"])

    def test_conflict_escalate(self):
        trace = run_task(Task(text="任务"), FixedAdapter("答案A"), FixedAdapter("答案B"), retries=0)
        self.assertEqual(trace.decision, "escalate")
        self.assertFalse(trace.cert["consistency"])
        self.assertFalse(trace.cert["passed"])

    def test_local_failure_escalate_with_side_error(self):
        trace = run_task(Task(text="任务"), FailingAdapter("local-boom"), FixedAdapter("答案A"))
        self.assertEqual(trace.decision, "escalate")
        self.assertFalse(trace.local.ok)
        self.assertIn("local-boom", trace.local.error)
        self.assertIn("attempts", trace.local.meta)
        self.assertEqual(trace.local.meta["attempts"], 2)  # 默认 retries=1
        self.assertIsNone(trace.cert["consistency"])

    def test_cloud_failure_local_commit(self):
        trace = run_task(Task(text="任务"), FixedAdapter("答案A"), FailingAdapter("cloud-boom"))
        self.assertEqual(trace.decision, "local_commit")
        self.assertTrue(trace.cert["passed"])
        self.assertIsNone(trace.cert["consistency"])
        self.assertFalse(trace.cloud.ok)
        self.assertIn("cloud-boom", trace.cloud.error)

    def test_both_failure_skipped(self):
        trace = run_task(Task(text="任务"), FailingAdapter("x"), FailingAdapter("y"), retries=0)
        self.assertEqual(trace.decision, "skipped")
        self.assertFalse(trace.cert["passed"])
        self.assertFalse(trace.outcome["accepted"])

    def test_retry_then_success(self):
        flaky = FlakyAdapter()
        trace = run_task(Task(text="任务"), flaky, FixedAdapter("ok"), retries=1)
        self.assertTrue(trace.local.ok)
        self.assertEqual(trace.local.meta["attempts"], 2)
        self.assertEqual(trace.local.meta.get("retry_errors"), ["AdapterError: transient failure"])
        self.assertEqual(trace.decision, "local_commit_after_retry")

    def test_answers_agree(self):
        self.assertTrue(answers_agree("答案 A", "答案  a"))
        self.assertFalse(answers_agree("", "答案"))
        self.assertFalse(answers_agree("答案A", "答案B"))

    def test_cost_table(self):
        cost, basis = cost_for("cloud", "deepseek-chat", 1_000_000, 1_000_000)
        expected = COST_TABLE["deepseek-chat"]["in"] + COST_TABLE["deepseek-chat"]["out"]
        self.assertAlmostEqual(cost, expected, places=8)
        self.assertEqual(basis, "deepseek-chat")

        local_cost, local_basis = cost_for("local", "qwen2.5-1.5b-instruct", 10**6, 10**6)
        self.assertEqual(local_cost, 0.0)
        self.assertIn("free", local_basis)

        fallback_cost, fallback_basis = cost_for("cloud", "unknown-model", 10**6, 0)
        self.assertGreater(fallback_cost, 0.0)
        self.assertIn("fallback", fallback_basis)

    def test_cost_recorded_on_side(self):
        trace = run_task(Task(text="任务"), FixedAdapter("同"), FixedAdapter("同"), retries=0)
        self.assertEqual(trace.local.cost_usd, 0.0)
        # cloud: 5 in + 3 out tokens * deepseek-chat 单价
        expected = (5 * COST_TABLE["deepseek-chat"]["in"] + 3 * COST_TABLE["deepseek-chat"]["out"]) / 10**6
        self.assertAlmostEqual(trace.cloud.cost_usd, expected, places=10)


# ---------------------------------------------------------------------------
# Trace 往返 / 批量 / 摘要
# ---------------------------------------------------------------------------


class TestTraceAndBatch(unittest.TestCase):
    def test_trace_roundtrip(self):
        trace = run_task(
            Task(text="任务", meta={"gold": canonical_answer("任务")}),
            FixedAdapter(canonical_answer("任务")),
            FixedAdapter(canonical_answer("任务")),
            retries=0,
            run_id="rt",
        )
        row = json.loads(trace.to_json())
        parsed = Trace.from_dict(row)
        self.assertEqual(parsed.trace_id, trace.trace_id)
        self.assertEqual(parsed.decision, trace.decision)
        self.assertEqual(parsed.local.answer, trace.local.answer)
        self.assertEqual(parsed.outcome["local_correct"], True)
        self.assertEqual(parsed.meta["run_id"], "rt")

    def test_batch_failure_isolated_and_valid_jsonl(self):
        tasks = [Task(text=f"任务{i}") for i in range(5)]
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "traces.jsonl"
            result = run_batch(
                tasks,
                FixedAdapter("同一个答案"),
                FailingAdapter("cloud-down"),
                retries=0,
                log_path=log,
                write=True,
                run_id="batch-1",
            )
            self.assertEqual(len(result.traces), 5)
            for trace in result.traces:
                self.assertTrue(trace.local.ok)
                self.assertFalse(trace.cloud.ok)
                self.assertIn("cloud-down", trace.cloud.error)

            lines = [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 5)
            for line in lines:
                parsed = Trace.from_dict(json.loads(line))
                self.assertEqual(parsed.decision, "local_commit")

            summary = summarize(result.traces)
            self.assertEqual(summary["traces_n"], 5)
            self.assertEqual(summary["local_ok"], 5)
            self.assertEqual(summary["cloud_errors"], 5)

    def test_batch_write_false_keeps_log_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "traces.jsonl"
            result = run_batch(
                [Task(text="任务")],
                FixedAdapter("a"),
                FixedAdapter("a"),
                retries=0,
                log_path=log,
                write=False,
            )
            self.assertFalse(log.exists())
            self.assertEqual(result.summary["traces_n"], 1)

    def test_summary_accuracy_and_cost(self):
        gold = canonical_answer("任务")
        tasks = [
            Task(text="任务", meta={"gold": gold}),
            Task(text="任务（重复问法）", meta={"gold": gold}),
        ]
        result = run_batch(
            tasks,
            FixedAdapter(gold),
            FixedAdapter("错误答案"),
            retries=0,
            write=False,
        )
        summary = result.summary
        self.assertEqual(summary["graded_n"], 2)
        self.assertEqual(summary["local_accuracy"], 1.0)
        self.assertEqual(summary["cloud_accuracy"], 0.0)
        self.assertEqual(summary["decisions"]["escalate"], 2)
        self.assertGreater(summary["cost_total_usd"], 0.0)


# ---------------------------------------------------------------------------
# 任务文件 / 导入
# ---------------------------------------------------------------------------


class TestFilesAndIngest(unittest.TestCase):
    def test_load_tasks_file_formats(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tasks.jsonl"
            path.write_text(
                '"纯字符串任务"\n'
                '{"text": "对象任务", "gold": "g", "kind": "math"}\n'
                "{坏行}\n"
                "\n"
                '{"prompt": "prompt 字段任务"}\n',
                encoding="utf-8",
            )
            tasks, errors = load_tasks_file(path)
            self.assertEqual(len(tasks), 3)
            self.assertEqual(len(errors), 1)
            self.assertEqual(tasks[0].text, "纯字符串任务")
            self.assertEqual(tasks[1].meta["gold"], "g")
            self.assertEqual(tasks[1].meta["kind"], "math")
            self.assertEqual(tasks[2].text, "prompt 字段任务")

    def test_load_tasks_json_array(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tasks.json"
            path.write_text(
                json.dumps([{"text": "甲"}, {"text": "乙"}], ensure_ascii=False),
                encoding="utf-8",
            )
            tasks, errors = load_tasks_file(path)
            self.assertEqual([t.text for t in tasks], ["甲", "乙"])
            self.assertEqual(errors, [])

    def test_ingest_dedupes_by_trace_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "src.jsonl"
            target = base / "target.jsonl"
            result = run_batch(
                [Task(text="a"), Task(text="b"), Task(text="c")],
                FixedAdapter("x"),
                FixedAdapter("x"),
                retries=0,
                log_path=src,
                write=True,
            )
            self.assertEqual(len(result.traces), 3)

            first = ingest_file(src, log_path=target)
            self.assertEqual(first["imported"], 3)
            self.assertEqual(first["duplicates"], 0)
            self.assertEqual(first["invalid"], 0)

            second = ingest_file(src, log_path=target)
            self.assertEqual(second["imported"], 0)
            self.assertEqual(second["duplicates"], 3)

            lines = [ln for ln in target.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 3)
            for line in lines:
                Trace.from_dict(json.loads(line))

    def test_ingest_bad_lines_do_not_raise(self):
        trace = run_task(Task(text="任务"), FixedAdapter("x"), FixedAdapter("x"), retries=0)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "import.jsonl"
            src.write_text(
                "{不是 JSON}\n"
                + json.dumps(trace.to_dict(), ensure_ascii=False)
                + "\n"
                + json.dumps({"foo": "bar"}, ensure_ascii=False)
                + "\n",
                encoding="utf-8",
            )
            counts = ingest_file(src, log_path=base / "out.jsonl")
            self.assertEqual(counts["invalid"], 2)
            self.assertEqual(counts["imported"], 1)
            self.assertEqual(counts["lines"], 3)

    def test_ingest_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "src.jsonl"
            target = base / "target.jsonl"
            run_batch(
                [Task(text="a")],
                FixedAdapter("x"),
                FixedAdapter("x"),
                retries=0,
                log_path=src,
                write=True,
            )
            counts = ingest_file(src, log_path=target, dry_run=True)
            self.assertEqual(counts["imported"], 1)
            self.assertFalse(target.exists())


# ---------------------------------------------------------------------------
# 合成 demo 数据
# ---------------------------------------------------------------------------


class TestDemoTasks(unittest.TestCase):
    def test_demo_count_and_coverage(self):
        tasks = make_demo_tasks(DEMO_COUNT)
        self.assertEqual(len(tasks), DEMO_COUNT)
        kinds = {t.meta["kind"] for t in tasks}
        self.assertGreaterEqual(len(kinds), 6, f"任务类型覆盖不足: {kinds}")
        difficulties = [t.meta["difficulty"] for t in tasks]
        self.assertGreater(max(difficulties) - min(difficulties), 0.2)
        self.assertTrue(all(t.meta.get("gold") for t in tasks))
        self.assertTrue(all(t.source == "synthetic" for t in tasks))
        # 存在完全重复的 prompt（ρ_rep 有意义）
        texts = [t.text for t in tasks]
        self.assertLess(len(set(texts)), len(texts))

    def test_demo_count_custom(self):
        self.assertEqual(len(make_demo_tasks(5)), 5)
        self.assertEqual(make_demo_tasks(0), [])

    def test_demo_batch_valid_traces(self):
        tasks = make_demo_tasks(12)
        local, cloud = build_adapters(mock=True)
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "demo.jsonl"
            result = run_batch(tasks, local, cloud, retries=0, log_path=log, write=True)
            self.assertEqual(len(result.traces), 12)
            summary = result.summary
            self.assertEqual(summary["traces_n"], 12)
            self.assertIsNotNone(summary["local_accuracy"])
            self.assertIsNotNone(summary["cloud_accuracy"])
            for line in log.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    Trace.from_dict(json.loads(line))


# ---------------------------------------------------------------------------
# CLI 端到端
# ---------------------------------------------------------------------------


def run_cli(args: list[str], cwd: Path = WORKSPACE, timeout: int = 120):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(WORKSPACE) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-m", "helix.runner", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


class TestCLI(unittest.TestCase):
    def test_help(self):
        result = run_cli(["--help"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ask", result.stdout)
        self.assertIn("replay", result.stdout)
        self.assertIn("ingest", result.stdout)
        self.assertIn("demo", result.stdout)

    def test_ask_mock_writes_valid_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "traces.jsonl"
            result = run_cli(
                [
                    "ask",
                    "--text",
                    "把下面这段话总结成一句话：今天下雨了，记得带伞。",
                    "--mock",
                    "--log",
                    str(log),
                ]
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("[decision]", result.stdout)
            lines = [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1)
            trace = Trace.from_dict(json.loads(lines[0]))
            self.assertTrue(trace.local.ok)
            self.assertTrue(trace.cloud.ok)
            self.assertTrue(trace.meta["mock"])
            self.assertIsNotNone(trace.local.model)

    def test_ask_mock_global_flag_before_subcommand(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "traces.jsonl"
            result = run_cli(["--mock", "--log", str(log), "ask", "--text", "测试"])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(log.exists())

    def test_demo_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "demo.jsonl"
            run_dir = Path(tmp) / "runs"
            result = run_cli(
                ["demo", "--count", "10", "--log", str(log), "--run-dir", str(run_dir), "-q"],
                timeout=180,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 10)
            for line in lines:
                Trace.from_dict(json.loads(line))
            self.assertEqual(len(list(run_dir.glob("*.json"))), 1)

    def test_replay_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            tasks_file = base / "tasks.jsonl"
            tasks_file.write_text(
                '"任务一"\n{"text": "任务二", "gold": "' + canonical_answer("任务二") + '"}\n',
                encoding="utf-8",
            )
            log = base / "traces.jsonl"
            run_dir = base / "runs"
            result = run_cli(
                ["replay", "--file", str(tasks_file), "--mock", "--log", str(log),
                 "--run-dir", str(run_dir), "-q"]
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 2)

    def test_ingest_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "src.jsonl"
            target = base / "target.jsonl"
            run_batch(
                [Task(text="a"), Task(text="b")],
                FixedAdapter("x"),
                FixedAdapter("x"),
                retries=0,
                log_path=src,
                write=True,
            )
            result = run_cli(["ingest", "--file", str(src), "--log", str(target)])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("imported=2", result.stdout)
            self.assertEqual(
                len([ln for ln in target.read_text(encoding="utf-8").splitlines() if ln.strip()]),
                2,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
