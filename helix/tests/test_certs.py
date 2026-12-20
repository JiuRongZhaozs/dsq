"""helix.certs 单元测试（纯标准库 unittest）。

运行方式（两种都可以）::

    cd /root/444 && python3 -m unittest helix.tests.test_certs -v
    cd /root/444 && python3 helix/tests/test_certs.py

覆盖范围：
  * JSON 抽取（纯 JSON / ```json / 平衡片段 / Python 字面量 / 畸形）
  * JSON Schema 子集（每个支持关键字 + "不支持就拒发证"）
  * 安全断言（AST 白名单、资源上限、逃逸链、数据不是代码）
  * consistency / entropy（含边界与畸形输入）
  * risk 聚合（权重、coverage、硬约束 veto、仅统计证据罚分、cert 契约）
  * Engine（完整链路、check_trace、配置、永不抛异常、随机模糊）
  * CLI（--help / check / selftest / demo / --json / --save / --strict-exit）
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

if __package__ in (None, ""):  # 支持 `python3 helix/tests/test_certs.py`
    _WORKSPACE = Path(__file__).resolve().parents[2]
    if str(_WORKSPACE) not in sys.path:
        sys.path.insert(0, str(_WORKSPACE))
else:  # pragma: no cover - 模块方式运行时路径已正确
    _WORKSPACE = Path(__file__).resolve().parents[2]

from helix.certs import (  # noqa: E402
    CERT_KEYS,
    DEFAULT_WEIGHTS,
    Engine,
    ROLE_PRESETS,
    aggregate,
    canonical_json_text,
    check_answer,
    check_consistency,
    check_entropy,
    check_assertions,
    evaluate_assertion,
    extract_json,
    json_equal,
    make_failed_cert,
    normalize_weights,
    validate_cert,
    validate_schema,
)
from helix.core import Side, Task, Trace  # noqa: E402

SCHEMA_AMOUNT = {
    "type": "object",
    "required": ["amount"],
    "properties": {"amount": {"type": "integer", "minimum": 1, "maximum": 10**6}},
    "additionalProperties": False,
}


def _cert_keys(cert: dict) -> tuple[str, ...]:
    return tuple(cert.keys())


class TestJsonExtract(unittest.TestCase):
    def test_raw_json(self):
        ex = extract_json('{"amount": 100}')
        self.assertTrue(ex.ok)
        self.assertEqual(ex.kind, "raw")
        self.assertEqual(ex.obj, {"amount": 100})

    def test_fenced_json(self):
        ex = extract_json('说明\n```json\n{"amount": 100}\n```\n结束')
        self.assertTrue(ex.ok)
        self.assertEqual(ex.kind, "fenced")
        self.assertEqual(ex.obj, {"amount": 100})

    def test_fenced_without_language(self):
        ex = extract_json("```\n[1, 2, 3]\n```")
        self.assertTrue(ex.ok)
        self.assertEqual(ex.obj, [1, 2, 3])

    def test_embedded_balanced_fragment(self):
        ex = extract_json('计算结果是 {"amount": 100}，请核对。')
        self.assertTrue(ex.ok)
        self.assertEqual(ex.kind, "balanced")
        self.assertEqual(ex.obj, {"amount": 100})

    def test_balanced_ignores_braces_inside_strings(self):
        ex = extract_json('前缀 {"a": 1, "b": "}"} 后缀')
        self.assertTrue(ex.ok)
        self.assertEqual(ex.obj, {"a": 1, "b": "}"})

    def test_python_literal_single_quotes(self):
        ex = extract_json("{'amount': 100}")
        self.assertTrue(ex.ok)
        self.assertEqual(ex.kind, "literal")
        self.assertEqual(ex.obj, {"amount": 100})

    def test_already_parsed_object(self):
        ex = extract_json({"a": 1})
        self.assertTrue(ex.ok)
        self.assertEqual(ex.kind, "already")

    def test_scalar_answer(self):
        ex = extract_json("42")
        self.assertTrue(ex.ok)
        self.assertEqual(ex.obj, 42)

    def test_empty_and_none(self):
        self.assertFalse(extract_json("").ok)
        self.assertFalse(extract_json("   ").ok)
        self.assertFalse(extract_json(None).ok)
        self.assertEqual(extract_json(None).kind, "empty")

    def test_garbage_does_not_raise(self):
        for text in ["{{{", "]]]", '"unterminated', "```json\n{bad}\n```",
                     "\\", "```", "{'a': }", "1e999999", "\x00\x01"]:
            with self.subTest(text=text):
                ex = extract_json(text)  # 不抛异常即可
                self.assertIn(ex.kind, {"none", "raw", "literal", "fenced", "balanced", "empty"})

    def test_too_long(self):
        ex = extract_json("x" * 10, max_text=5)
        self.assertFalse(ex.ok)
        self.assertIn("过长", ex.note)

    def test_canonical_json_text_is_stable(self):
        a = canonical_json_text({"b": 1, "a": [1, 2]})
        b = canonical_json_text({"a": [1, 2], "b": 1})
        self.assertEqual(a, b)
        self.assertEqual(a, '{"a":[1,2],"b":1}')

    def test_canonical_json_text_never_raises(self):
        self.assertIsInstance(canonical_json_text(object()), str)


class TestSchemaCheck(unittest.TestCase):
    def _ok(self, obj, schema):
        result = validate_schema(obj, schema)
        self.assertTrue(result.ok, msg=f"期望通过，实际 {result.notes}")
        self.assertEqual(result.score, 1.0)
        return result

    def _fail(self, obj, schema):
        result = validate_schema(obj, schema)
        self.assertFalse(result.ok, msg=f"期望不通过，实际 {result.notes}")
        self.assertEqual(result.score, 0.0)
        return result

    def test_basic_types(self):
        self._ok({"a": 1}, {"type": "object", "properties": {"a": {"type": "integer"}}})
        self._ok([1, 2], {"type": "array", "items": {"type": "integer"}})
        self._ok("x", {"type": "string"})
        self._ok(1.5, {"type": "number"})
        self._ok(None, {"type": "null"})
        self._ok(True, {"type": "boolean"})
        self._ok(1, {"type": ["integer", "string"]})

    def test_bool_is_not_integer(self):
        self._fail(True, {"type": "integer"})
        self._ok(1, {"type": "integer"})
        self._fail(1, {"enum": [True]})
        self._fail(True, {"enum": [1]})

    def test_required_and_properties(self):
        self._fail({}, {"type": "object", "required": ["amount"]})
        self._ok({"amount": 1}, {"type": "object", "required": ["amount"]})
        self._fail({"amount": "x"}, {"type": "object",
                                     "properties": {"amount": {"type": "integer"}}})

    def test_numeric_bounds(self):
        schema = {"type": "number", "minimum": 0, "maximum": 10,
                  "exclusiveMinimum": 0, "exclusiveMaximum": 10}
        self._ok(5, schema)
        self._fail(0, schema)
        self._fail(10, schema)
        self._fail(-1, {"type": "number", "minimum": 0})
        self._fail(11, {"type": "number", "maximum": 10})
        self._ok(4, {"type": "number", "multipleOf": 2})
        self._fail(5, {"type": "number", "multipleOf": 2})

    def test_string_constraints(self):
        self._ok("abc", {"type": "string", "minLength": 3, "maxLength": 3})
        self._fail("ab", {"type": "string", "minLength": 3})
        self._fail("abcd", {"type": "string", "maxLength": 3})
        self._ok("A-1", {"type": "string", "pattern": "^A-[0-9]+$"})
        self._fail("B-1", {"type": "string", "pattern": "^A-[0-9]+$"})

    def test_array_constraints(self):
        self._ok([1, 2], {"type": "array", "minItems": 1, "maxItems": 3})
        self._fail([], {"type": "array", "minItems": 1})
        self._fail([1, 2, 3, 4], {"type": "array", "maxItems": 3})
        self._fail([1, 1], {"type": "array", "uniqueItems": True})
        self._ok([1, 2], {"type": "array", "uniqueItems": True})
        # items 数组 = 元组校验
        self._ok([1, "x"], {"type": "array",
                            "items": [{"type": "integer"}, {"type": "string"}]})
        self._fail([1, 2], {"type": "array",
                            "items": [{"type": "integer"}, {"type": "string"}]})

    def test_object_constraints(self):
        self._ok({"a": 1}, {"type": "object", "properties": {"a": {"type": "integer"}},
                            "additionalProperties": False})
        self._fail({"a": 1, "b": 2},
                   {"type": "object", "properties": {"a": {"type": "integer"}},
                    "additionalProperties": False})
        self._ok({"a": 1, "b": "x"},
                 {"type": "object", "properties": {"a": {"type": "integer"}},
                  "additionalProperties": {"type": "string"}})
        self._fail({"a": 1, "b": 2},
                   {"type": "object", "properties": {"a": {"type": "integer"}},
                    "additionalProperties": {"type": "string"}})
        self._fail({}, {"type": "object", "minProperties": 1})
        self._fail({"a": 1, "b": 2}, {"type": "object", "maxProperties": 1})

    def test_combinators(self):
        any_schema = {"anyOf": [{"type": "integer"}, {"type": "string"}]}
        self._ok(1, any_schema)
        self._ok("x", any_schema)
        self._fail(1.5, any_schema)
        one_schema = {"oneOf": [{"type": "integer"}, {"type": "number"}]}
        self._fail(1, one_schema)    # integer 与 number 同时命中 → oneOf 失败
        self._ok(1.5, one_schema)    # 只命中 number → 通过
        all_schema = {"allOf": [{"type": "integer"}, {"minimum": 1}]}
        self._ok(2, all_schema)
        self._fail(0, all_schema)

    def test_invalid_schema_returns_none(self):
        cases = [
            ({"a": 1}, 42, "不是对象"),
            ({"a": 1}, {"type": "wat"}, "未知 type"),
            ({"a": 1}, {"type": "object", "not": {}}, "不支持的约束"),
            ({"a": 1}, {"$ref": "#/defs/x"}, "不支持的约束"),
            ({"a": 1}, {"type": "object", "properties": {"a": {"minimum": "x"}}},
             "minimum"),
            ("abc", {"type": "string", "pattern": "["}, "正则"),
        ]
        for value, schema, label in cases:
            with self.subTest(label=label):
                result = validate_schema(value, schema)
                self.assertIsNone(result.ok, msg=f"{label}: 期望不适用，实际 {result.notes}")
                self.assertTrue(result.notes)

    def test_deep_schema_returns_none(self):
        schema = {"type": "object"}
        value: dict = {}
        node, vnode = schema, value
        for _ in range(100):
            node["properties"] = {"a": {"type": "object"}}
            node = node["properties"]["a"]
            vnode["a"] = {}
            vnode = vnode["a"]
        result = validate_schema(value, schema)
        self.assertIsNone(result.ok)
        self.assertIn("深度", " ".join(result.notes))

    def test_not_found_means_fail(self):
        from helix.certs import NOT_FOUND
        result = validate_schema(NOT_FOUND, {"type": "object"})
        self.assertFalse(result.ok)

    def test_missing_schema_means_not_applicable(self):
        result = validate_schema({"a": 1}, None)
        self.assertIsNone(result.ok)

    def test_json_equal_semantics(self):
        self.assertFalse(json_equal(True, 1))
        self.assertTrue(json_equal(1, 1.0))
        self.assertTrue(json_equal(None, None))
        self.assertFalse(json_equal(None, False))
        self.assertTrue(json_equal([1, {"a": 2}], [1.0, {"a": 2}]))


class TestAssertSecurity(unittest.TestCase):
    def _eval(self, expr, obj=None, **kwargs):
        return evaluate_assertion(expr, obj=obj if obj is not None else {"amount": 100},
                                  text="任务原文", **kwargs)

    def test_allowed_arithmetic_and_boolean(self):
        expressions = [
            "x.amount > 0",
            "x.amount >= 100 and x.amount < 1000",
            "x.amount * 2 == 200",
            "x.amount / 2 == 50",
            "x.amount // 3 == 33",
            "x.amount % 100 == 0",
            "-x.amount < 0",
            "+x.amount == 100",
            "x.amount != 0 or False",
            "not (x.amount < 0)",
            "amount == 100",  # 字段简写
            "x['amount'] == 100",
            "text == '任务原文'",
        ]
        for expr in expressions:
            with self.subTest(expr=expr):
                result = self._eval(expr)
                self.assertTrue(result.ok, msg=f"{expr} -> {result.notes}")

    def test_allowed_functions_and_containers(self):
        obj = {"nums": [1, 2, 3], "name": "abc"}
        self.assertTrue(self._eval("len(x.nums) == 3", obj).ok)
        self.assertTrue(self._eval("sum(x.nums) == 6", obj).ok)
        self.assertTrue(self._eval("min(x.nums) == 1", obj).ok)
        self.assertTrue(self._eval("max(x.nums) == 3", obj).ok)
        self.assertTrue(self._eval("abs(-x.nums[0]) == 1", obj).ok)
        self.assertTrue(self._eval("x.name in ['abc', 'def']", obj).ok)
        self.assertTrue(self._eval("2 in x.nums", obj).ok)
        self.assertTrue(self._eval("None is None", obj).ok)
        self.assertTrue(self._eval("x.nums[0:2] == [1, 2]", obj).ok)
        self.assertFalse(self._eval("len(x.nums) == 4", obj).ok)

    def test_false_result_is_fail_not_reject(self):
        result = self._eval("x.amount > 1000")
        self.assertFalse(result.ok)
        self.assertIn("不通过", " ".join(result.notes))
        self.assertNotIn("拒绝", " ".join(result.notes))

    def test_attacks_rejected(self):
        attacks = [
            "__import__('os').system('id')",
            "import os",
            "open('/etc/passwd').read()",
            "().class.__bases__",
            "().__class__.__bases__",
            "''.__class__.__mro__[1].__subclasses__()",
            "x.__class__",
            "getattr(x, '__class__')",
            "setattr(x, 'a', 1)",
            "eval('1 + 1')",
            "exec('import os')",
            "compile('1', '<s>', 'eval')",
            "globals()",
            "locals()",
            "vars()",
            "dir(x)",
            "type(x)",
            "object()",
            "lambda: 1",
            "[i for i in range(10)]",
            "{k: v for k, v in x.items()}",
            "(i for i in x)",
            "2 ** 99999999",
            "1 << 100000",
            "'a' * 10000000",
            "[0] * 100000000",
            "f'{1 + 1}'",
            "(y := 1) > 0",
            "{**x}",
            "1j == 1j",
            "b'abc' == b'abc'",
            "x.amount.bit_length()",
            "len.__call__(x)",
            "getattr(__builtins__, 'open')",
            "_secret > 0",
            "().__class__.__mro__",
            "x.__dict__",
            "().__getattribute__('__class__')",
        ]
        for expr in attacks:
            with self.subTest(expr=expr):
                result = self._eval(expr)
                self.assertFalse(result.ok, msg=f"{expr} 未被拒绝")
                self.assertEqual(result.score, 0.0)
                self.assertIn("拒绝", " ".join(result.notes))

    def test_size_limits(self):
        cases = [
            " + ".join(["1"] * 1000),          # 超长
            "1" + " + 1" * 300,                # 节点预算
            "(" * 500 + "1" + ")" * 500,       # 嵌套语法
            "not " * 60 + "True",              # AST 深度
        ]
        for expr in cases:
            with self.subTest(expr=expr[:40]):
                result = self._eval(expr)
                self.assertFalse(result.ok)
                self.assertIn("拒绝", " ".join(result.notes))

    def test_sequence_growth_guard(self):
        result = self._eval("'a' * 999999")
        self.assertFalse(result.ok)
        self.assertIn("过大", " ".join(result.notes))

    def test_answer_data_is_not_code(self):
        obj = extract_json(json.dumps({"cmd": "__import__('os').system('id')"})).obj
        result = evaluate_assertion("len(x.cmd) > 0", obj=obj)
        self.assertTrue(result.ok)

    def test_dunder_key_needs_safe_access(self):
        obj = extract_json('{"__class__": 1}').obj
        self.assertFalse(evaluate_assertion("x.__class__", obj=obj).ok)
        self.assertTrue(evaluate_assertion("len(x) == 1", obj=obj).ok)

    def test_field_name_collision_with_methods(self):
        obj = extract_json('{"items": [1, 2], "count": 2}').obj
        self.assertTrue(evaluate_assertion("len(x.items) == 2", obj=obj).ok)
        self.assertTrue(evaluate_assertion("x.count == 2", obj=obj).ok)

    def test_bad_expressions_do_not_raise(self):
        for expr in [None, 42, "", "   ", "x >", "'unterminated", "x if x else 1",
                     "x @ x", "x | x", "x ^ x", "x << 1", "await x",
                     "yield x", "x == *y", "x, y = 1, 2"]:
            with self.subTest(expr=repr(expr)):
                result = evaluate_assertion(expr, obj={"a": 1})
                self.assertFalse(result.ok)

    def test_allowed_funcs_extension(self):
        result = evaluate_assertion("inc(x.amount) == 101", obj={"amount": 100},
                                    allowed_funcs={"inc": lambda v: v + 1})
        self.assertTrue(result.ok)
        # 扩展白名单不影响内置白名单
        self.assertTrue(evaluate_assertion("len(text) >= 0").ok)

    def test_check_assertions_and_semantics(self):
        result = check_assertions(["x.amount > 0", "x.amount < 1000"],
                                  obj={"amount": 100})
        self.assertTrue(result.ok)
        self.assertEqual(result.score, 1.0)
        partial = check_assertions(["x.amount > 0", "x.amount > 1000"],
                                   obj={"amount": 100})
        self.assertFalse(partial.ok)
        self.assertEqual(partial.score, 0.5)
        self.assertIsNone(check_assertions(None).ok)
        self.assertIsNone(check_assertions([]).ok)


class TestSamplesCheckers(unittest.TestCase):
    def test_consistency_identical(self):
        result = check_consistency(['{"a": 1}', '{"a": 1}', '{"a": 1}'])
        self.assertTrue(result.ok)
        self.assertAlmostEqual(result.score, 1.0)

    def test_consistency_whitespace_invariant(self):
        result = check_consistency(['{"a": 1}', '{ "a" : 1 }'])
        self.assertTrue(result.ok)

    def test_consistency_divergent(self):
        result = check_consistency(["{'a': 1}", "完全不同的话题：天气很好",
                                    "another topic entirely"])
        self.assertFalse(result.ok)

    def test_consistency_template_equal_values_differ(self):
        result = check_consistency(['{"amount": 100}', '{"amount": 101}'])
        self.assertFalse(result.ok)  # 结构一致但值不同 → 不算一致
        self.assertGreater(result.score, 0.0)

    def test_consistency_needs_two(self):
        self.assertIsNone(check_consistency([]).ok)
        self.assertIsNone(check_consistency(["only one"]).ok)
        self.assertIsNone(check_consistency(None).ok)

    def test_consistency_malformed_samples(self):
        for samples in ["single", 42, {"a": 1}, ["a", None, {"b": 2}, 3.5]]:
            with self.subTest(samples=repr(samples)):
                result = check_consistency(samples)
                self.assertIsInstance(result.notes, list)

    def test_consistency_limits(self):
        many = [str(i) for i in range(50)]
        result = check_consistency(many, max_samples=4)
        self.assertTrue(any("截断" in n for n in result.notes) or result.applicable)

    def test_entropy_low_and_high(self):
        low = check_entropy(["答案 100", "答案 200", "答案 300"])
        self.assertTrue(low.ok)
        self.assertGreaterEqual(low.detail["entropy"], 0.0)
        high = check_entropy(["完全不同 100", "另一个 200", "还有 300"])
        self.assertFalse(high.ok)
        self.assertEqual(high.detail["entropy"], 1.0)

    def test_entropy_needs_two(self):
        self.assertIsNone(check_entropy([]).ok)
        self.assertIsNone(check_entropy(["x"]).ok)

    def test_entropy_negative_zero_normalized(self):
        result = check_entropy(["a 1", "a 2"])
        self.assertEqual(result.detail["entropy"], 0.0)
        self.assertEqual(str(result.detail["entropy"]), "0.0")


class TestRiskAggregation(unittest.TestCase):
    def test_default_weights_sum_to_one(self):
        self.assertAlmostEqual(sum(DEFAULT_WEIGHTS.values()), 1.0)
        self.assertEqual(set(DEFAULT_WEIGHTS), set(CERT_KEYS) - {"passed", "score", "notes"})

    def test_normalize_weights(self):
        self.assertEqual(normalize_weights(None), DEFAULT_WEIGHTS)
        with self.assertRaises(ValueError):
            normalize_weights({"schema": 1.0})
        with self.assertRaises(ValueError):
            normalize_weights({"schema": 0.5, "assert": 0.5, "consistency": 0.0,
                               "entropy": 0.0, "bogus": 0.0})
        with self.assertRaises(ValueError):
            normalize_weights({"schema": -1, "assert": 1, "consistency": 1, "entropy": 1})
        with self.assertRaises(ValueError):
            normalize_weights("nope")

    def test_empty_results_never_pass(self):
        cert, detail = aggregate({})
        self.assertFalse(cert["passed"])
        self.assertEqual(detail["coverage"], 0.0)
        self.assertEqual(tuple(cert.keys()), CERT_KEYS)
        self.assertEqual(validate_cert(cert), [])

    def test_hard_veto(self):
        cert, _detail = aggregate({
            "schema": validate_schema({"x": 1}, {"type": "object", "required": ["amount"]}),
            "assert": evaluate_assertion("x.amount > 0", obj={"x": 1}),
        })
        self.assertFalse(cert["passed"])
        self.assertFalse(cert["assert"])

    def test_coverage_requirement(self):
        cert, detail = aggregate({"entropy": check_entropy(["a 1", "a 2"])})
        self.assertFalse(cert["passed"])
        self.assertLess(detail["coverage"], detail["min_coverage"])

    def test_soft_only_penalty(self):
        consistency = check_consistency(['{"a": 1}', '{"a": 1}'])
        entropy = check_entropy(['{"a": 1}', '{"a": 1}'])
        cert, detail = aggregate({"consistency": consistency, "entropy": entropy})
        self.assertGreater(detail["threshold"], 0.80)
        self.assertTrue(cert["passed"])  # 完美统计证据仍可发证
        # 罚分把门槛抬到 1.0；完美统计证据（score=1.0）仍然刚好达标。
        cert2, detail2 = aggregate({"consistency": consistency, "entropy": entropy},
                                   soft_only_penalty=0.20)
        self.assertAlmostEqual(detail2["threshold"], 1.0)
        self.assertTrue(cert2["passed"])
        # 只要有一点不完美，就过不了 1.0 的门槛。
        mixed = check_consistency(['{"a": 1}', "完全不同的内容"])
        cert3, detail3 = aggregate({"consistency": mixed, "entropy": entropy},
                                   soft_only_penalty=0.20)
        self.assertAlmostEqual(detail3["threshold"], 1.0)
        self.assertFalse(cert3["passed"])

    def test_weights_affect_score(self):
        schema_ok = validate_schema({"amount": 1}, SCHEMA_AMOUNT)
        cert, _detail = aggregate({"schema": schema_ok},
                                  weights={"schema": 1.0, "assert": 0.0,
                                           "consistency": 0.0, "entropy": 0.0})
        self.assertEqual(cert["score"], 1.0)
        self.assertTrue(cert["passed"])

    def test_validate_cert_catches_malformed(self):
        self.assertTrue(validate_cert(None))
        self.assertTrue(validate_cert({}))
        bad = make_failed_cert("x")
        bad["score"] = 2.0
        self.assertTrue(validate_cert(bad))
        bad2 = make_failed_cert("x")
        bad2["schema"] = "yes"
        self.assertTrue(validate_cert(bad2))
        bad3 = make_failed_cert("x")
        bad3["extra"] = 1
        self.assertTrue(validate_cert(bad3))
        self.assertEqual(validate_cert(make_failed_cert("x")), [])

    def test_make_failed_cert(self):
        cert = make_failed_cert("内部错误")
        self.assertFalse(cert["passed"])
        self.assertEqual(cert["notes"], ["内部错误"])
        self.assertEqual(tuple(cert.keys()), CERT_KEYS)


class TestEngine(unittest.TestCase):
    def setUp(self):
        self.engine = Engine()

    def test_full_pass(self):
        cert = self.engine.check(
            text="取款金额是多少？", answer='{"amount": 100}',
            schema=SCHEMA_AMOUNT, assertions=["x.amount > 0"],
            samples=['{"amount": 100}', '{"amount": 100}', '{"amount": 100}'])
        self.assertTrue(cert["passed"])
        self.assertEqual(cert["score"], 1.0)
        for key in ("schema", "assert", "consistency"):
            self.assertIs(cert[key], True)
        self.assertEqual(cert["entropy"], 0.0)
        self.assertEqual(tuple(cert.keys()), CERT_KEYS)
        self.assertEqual(validate_cert(cert), [])

    def test_all_fail_paths(self):
        cert = self.engine.check(text="t", answer='{"amount": 0}',
                                 schema=SCHEMA_AMOUNT,
                                 assertions=["x.amount > 0"])
        self.assertFalse(cert["passed"])
        self.assertIs(cert["schema"], False)
        self.assertIs(cert["assert"], False)

    def test_no_evidence_no_certificate(self):
        cert = self.engine.check(text="t", answer="whatever")
        self.assertFalse(cert["passed"])
        self.assertTrue(any("没有证据" in n for n in cert["notes"]))

    def test_schema_from_json_string(self):
        cert = self.engine.check(text="t", answer='{"amount": 1}',
                                 schema=json.dumps(SCHEMA_AMOUNT))
        self.assertIs(cert["schema"], True)

    def test_schema_from_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schema.json"
            path.write_text(json.dumps(SCHEMA_AMOUNT), encoding="utf-8")
            cert = self.engine.check(text="t", answer='{"amount": 1}', schema=str(path))
            self.assertIs(cert["schema"], True)

    def test_check_trace_object(self):
        trace = Trace(task=Task(text="取款"), local=Side(answer='{"amount": 100}'))
        cert = self.engine.check_trace(trace, schema=SCHEMA_AMOUNT)
        self.assertTrue(cert["passed"])
        self.assertEqual(validate_cert(cert), [])

    def test_check_trace_dict(self):
        trace = {"task": {"text": "t"},
                 "local": {"answer": '{"amount": 5}'}}
        cert = self.engine.check_trace(trace, schema=SCHEMA_AMOUNT,
                                       assertions=["x.amount == 5"])
        self.assertTrue(cert["passed"])

    def test_roles_and_config(self):
        for role in ROLE_PRESETS:
            with self.subTest(role=role):
                engine = Engine(role=role)
                cfg = engine.config()
                self.assertEqual(cfg["role"], role)
                self.assertAlmostEqual(sum(cfg["weights"].values()), 1.0)
                self.assertEqual(validate_cert(engine.check(
                    text="t", answer='{"amount": 1}', schema=SCHEMA_AMOUNT)), [])
        with self.assertRaises(ValueError):
            Engine(role="does-not-exist")

    def test_config_overrides(self):
        engine = Engine(weights={"schema": 0.4, "assert": 0.3,
                                 "consistency": 0.2, "entropy": 0.1},
                        pass_score=0.95, consistency_tau=0.9)
        self.assertEqual(engine.pass_score, 0.95)
        self.assertEqual(engine.consistency_tau, 0.9)
        with self.assertRaises(ValueError):
            Engine(pass_score=1.5)
        with self.assertRaises(ValueError):
            Engine(assert_max_length=0)

    def test_assert_limits_configurable(self):
        engine = Engine(assert_max_length=10)
        cert = engine.check(text="t", answer='{"amount": 1}',
                            assertions=["x.amount > 0"])
        self.assertIs(cert["assert"], False)
        self.assertIn("过长", " ".join(cert["notes"]))

    def test_never_raises_on_garbage(self):
        garbage = [
            dict(text=None, answer=None),
            dict(text=123, answer=b"\xff\xfe"),
            dict(answer="", schema=[1, 2]),
            dict(answer="{", samples=object()),
            dict(answer='{"a": 1}', assertions=[None, 3, ""]),
            dict(answer='{"a": 1}', schema={"type": "object", "required": "x"}),
            dict(answer='{"a": 1}', samples=[object(), None, b"x"]),
            dict(answer="['" * 500, schema={"type": "array"}),
        ]
        for kwargs in garbage:
            with self.subTest(kwargs=str(kwargs)[:60]):
                cert = self.engine.check(**kwargs)
                self.assertIsInstance(cert, dict)
                self.assertEqual(validate_cert(cert), [])

    def test_random_fuzz_never_raises(self):
        import random
        rng = random.Random(7)
        alphabet = "{}[]\":,\\0123456789ab xyz\n"
        for _ in range(120):
            cert = self.engine.check(
                text="".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40))),
                answer="".join(rng.choice(alphabet) for _ in range(rng.randint(0, 80))),
                schema=rng.choice([None, {}, {"type": "object"}, 42]),
                assertions=rng.choice([None, [], ["x > 0"], ["import os"], [1]]),
                samples=rng.choice([None, [], ["a", "a"], 3, [None, {"a": 1}]]),
            )
            self.assertEqual(validate_cert(cert), [])

    def test_check_answer_convenience(self):
        cert = check_answer(text="t", answer='{"amount": 1}', schema=SCHEMA_AMOUNT)
        self.assertTrue(cert["passed"])
        self.assertEqual(validate_cert(cert), [])

    def test_determinism(self):
        kwargs = dict(text="t", answer='{"amount": 1}', schema=SCHEMA_AMOUNT,
                      assertions=["x.amount > 0"],
                      samples=['{"amount": 1}', '{"amount": 2}'])
        a = self.engine.check(**kwargs)
        b = self.engine.check(**kwargs)
        self.assertEqual(a, b)


class TestCLI(unittest.TestCase):
    def _run(self, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(_WORKSPACE) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        return subprocess.run([sys.executable, "-m", "helix.certs", *args],
                              cwd=str(_WORKSPACE), env=env, capture_output=True,
                              text=True, timeout=timeout)

    def test_help(self):
        proc = self._run("--help")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("check", proc.stdout)
        self.assertIn("selftest", proc.stdout)

    def test_check_json(self):
        proc = self._run("check", "--text", "取款", "--answer", '{"amount": 1}',
                         "--schema", json.dumps(SCHEMA_AMOUNT), "--json")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        cert = json.loads(proc.stdout)
        self.assertTrue(cert["passed"])
        self.assertEqual(tuple(cert.keys()), CERT_KEYS)

    def test_check_strict_exit(self):
        proc = self._run("check", "--answer", '{"value": 1}',
                         "--schema", json.dumps(SCHEMA_AMOUNT), "--strict-exit")
        self.assertEqual(proc.returncode, 1)
        proc_ok = self._run("check", "--answer", '{"amount": 1}',
                            "--schema", json.dumps(SCHEMA_AMOUNT), "--strict-exit")
        self.assertEqual(proc_ok.returncode, 0)

    def test_check_inline_assert_and_samples(self):
        proc = self._run("check", "--answer", '{"amount": 100}',
                         "--assert", "x.amount > 0",
                         "--samples", "3",
                         "--sample", '{"amount": 100}',
                         "--sample", '{"amount": 100}',
                         "--sample", '{"amount": 100}')
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("passed      : True", proc.stdout)

    def test_check_schema_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.json"
            path.write_text(json.dumps(SCHEMA_AMOUNT), encoding="utf-8")
            proc = self._run("check", "--answer", '{"amount": 1}',
                             "--schema", str(path), "--json")
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["passed"])

    def test_check_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "cert.json"
            proc = self._run("check", "--answer", '{"amount": 1}',
                             "--schema", json.dumps(SCHEMA_AMOUNT),
                             "--save", str(target))
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertTrue(target.is_file())
            payload = json.loads(target.read_text(encoding="utf-8"))
            self.assertIn("cert", payload)
            self.assertEqual(validate_cert(payload["cert"]), [])

    def test_check_weights_and_role(self):
        proc = self._run("check", "--answer", '{"amount": 1}',
                         "--schema", json.dumps(SCHEMA_AMOUNT),
                         "--role", "artifact",
                         "--weights",
                         "schema=0.5,assert=0.5,consistency=0.0,entropy=0.0",
                         "--json")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["passed"])

    def test_check_bad_args(self):
        proc = self._run("check", "--schema", "{not json")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("参数错误", proc.stderr)
        proc2 = self._run("check", "--schema", "[1, 2]")
        self.assertEqual(proc2.returncode, 2)

    def test_selftest_filter(self):
        proc = self._run("selftest", "--filter", "attack_dunder_import")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("[PASS]", proc.stdout)
        self.assertIn("全绿", proc.stdout)

    def test_demo(self):
        proc = self._run("demo")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("passed", proc.stdout)

    def test_check_bad_weights(self):
        proc = self._run("check", "--answer", "{}",
                         "--weights", "schema=1")  # 缺其它三个 → 参数错误
        self.assertEqual(proc.returncode, 2)
        self.assertIn("参数错误", proc.stderr)

    def test_save_default_dir(self):
        from helix.certs import __main__ as cli
        from helix.certs import make_failed_cert
        with tempfile.TemporaryDirectory() as tmp:
            old = cli.DEFAULT_SAVE_DIR
            cli.DEFAULT_SAVE_DIR = Path(tmp)
            try:
                path = cli._save(make_failed_cert("内部错误"), {"detail": 1}, "")
            finally:
                cli.DEFAULT_SAVE_DIR = old
            self.assertTrue(path.is_file())
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertFalse(payload["cert"]["passed"])
            self.assertEqual(validate_cert(payload["cert"]), [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
