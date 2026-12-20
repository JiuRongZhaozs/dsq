"""helix.certs 内置自检（selftest）：四类用例，全绿才算完成。

用例分四类：
  pass     ：应当发证（passed=True）的正例
  fail     ：应当拒发证（passed=False）的负例，且对应检查器结论正确
  malformed：畸形输入（坏 JSON、坏 schema、None、超长、超深、混类型样本）——
             要求**不抛异常**、返回 passed=False/None + notes
  attack   ：越权断言（import/open/dunder 逃逸/资源炸弹/递归）——
             要求被 AST 白名单**拒绝**，并写清理由

另外包含一个确定性随机模糊用例（150 条随机输入），专门验证"任何畸形输入
都不上抛异常"这条硬要求。

运行::

    python3 -m helix.certs selftest
    python3 -m helix.certs selftest --filter dunder
    python3 -m helix.certs.selftest        # 也可以直接跑本文件

退出码 0 = 全绿；1 = 有失败。
"""

from __future__ import annotations

import json
import random
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .engine import Engine
from .risk import CERT_KEYS, ROLE_PRESETS, validate_cert

ENGINE = Engine()

CATEGORY_LABELS = {
    "pass": "通过",
    "fail": "失败",
    "malformed": "畸形",
    "attack": "攻击",
    "fuzz": "随机模糊",
}

SCHEMA_AMOUNT = {
    "type": "object",
    "required": ["amount"],
    "properties": {
        "amount": {"type": "integer", "minimum": 1, "maximum": 1_000_000},
    },
    "additionalProperties": False,
}


# ---------------------------------------------------------------- 小工具


class _Chk:
    """收集问题（而不是抛断言异常），这样一条用例失败不会打断整套。"""

    def __init__(self) -> None:
        self.problems: list[str] = []

    def eq(self, label: str, actual: Any, expected: Any) -> None:
        if actual != expected:
            self.problems.append(f"{label}: 期望 {expected!r}，实际 {actual!r}")

    def true(self, label: str, value: Any) -> None:
        if value is not True:
            self.problems.append(f"{label}: 期望 True，实际 {value!r}")

    def false(self, label: str, value: Any) -> None:
        if value is not False:
            self.problems.append(f"{label}: 期望 False，实际 {value!r}")

    def is_none(self, label: str, value: Any) -> None:
        if value is not None:
            self.problems.append(f"{label}: 期望 None，实际 {value!r}")

    def contains(self, label: str, notes: Any, needle: str) -> None:
        text = "\n".join(notes) if isinstance(notes, (list, tuple)) else str(notes)
        if needle not in text:
            self.problems.append(f"{label}: notes 中未找到 {needle!r}；notes={text[:300]!r}")

    def no_raise(self, label: str, fn: Callable[[], Any]) -> bool:
        try:
            fn()
            return True
        except BaseException as exc:  # noqa: BLE001 - 就是要抓全部
            self.problems.append(f"{label}: 不应抛异常，实际 {type(exc).__name__}: {exc}")
            return False


def _cert_checks(c: _Chk, cert: Any, label: str) -> None:
    """所有证书都必须满足的契约（与 Trace.cert 兼容 + veto 语义）。"""
    if not isinstance(cert, dict):
        c.problems.append(f"{label}: 返回值不是 dict，实际 {type(cert).__name__}")
        return
    problems = validate_cert(cert)
    c.problems.extend(f"{label}: {p}" for p in problems)
    if tuple(cert.keys()) != CERT_KEYS:
        c.problems.append(f"{label}: 字段顺序/集合不符合约定，实际 {tuple(cert.keys())}")
    if cert.get("passed") and (cert.get("schema") is False or cert.get("assert") is False):
        c.problems.append(f"{label}: passed=True 但硬检查器失败（违反 veto 语义）")
    if not cert.get("notes"):
        c.problems.append(f"{label}: notes 不应为空")


def _run_engine(c: _Chk, label: str, *, engine: Engine | None = None,
                **kwargs: Any) -> dict[str, Any]:
    eng = engine or ENGINE
    try:
        cert = eng.check(**kwargs)
    except BaseException as exc:  # noqa: BLE001
        c.problems.append(f"{label}: check() 抛异常 {type(exc).__name__}: {exc}")
        return {}
    _cert_checks(c, cert, label)
    return cert


def _rejected_assert(c: _Chk, label: str, expression: str) -> dict[str, Any]:
    """攻击用例公共断言：assert 必须为 False，notes 必须写明"拒绝"。"""
    cert = _run_engine(c, label, text="安全用例",
                       answer='{"amount": 100}', assertions=[expression])
    c.false("assert", cert.get("assert"))
    c.false("passed", cert.get("passed"))
    c.contains(label, cert.get("notes", []), "拒绝")
    return cert


# ---------------------------------------------------------------- 通过类


def case_schema_ok_basic() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "schema_ok_basic", text="取款金额是多少？",
                       answer='{"amount": 100}', schema=SCHEMA_AMOUNT)
    c.true("schema", cert.get("schema"))
    c.true("passed", cert.get("passed"))
    c.eq("score", cert.get("score"), 1.0)
    return c.problems


def case_schema_ok_fenced() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "schema_ok_fenced", text="输出 JSON",
                       answer='```json\n{"amount": 100}\n```', schema=SCHEMA_AMOUNT)
    c.true("schema", cert.get("schema"))
    return c.problems


def case_schema_ok_embedded() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "schema_ok_embedded", text="计算",
                       answer='计算结果是 {"amount": 100}，请核对。', schema=SCHEMA_AMOUNT)
    c.true("schema", cert.get("schema"))
    return c.problems


def case_schema_ok_python_literal() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "schema_ok_python_literal", text="输出",
                       answer="{'amount': 100}", schema=SCHEMA_AMOUNT)
    c.true("schema", cert.get("schema"))
    return c.problems


def case_schema_ok_array_items() -> list[str]:
    c = _Chk()
    schema = {
        "type": "object",
        "required": ["items"],
        "properties": {
            "items": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "required": ["sku", "qty"],
                    "properties": {
                        "sku": {"type": "string", "pattern": "^[A-Z]-"},
                        "qty": {"type": "integer", "minimum": 1},
                    },
                    "additionalProperties": False,
                },
            },
        },
    }
    cert = _run_engine(c, "schema_ok_array_items", text="清单",
                       answer='{"items": [{"sku": "A-1", "qty": 2}]}', schema=schema)
    c.true("schema", cert.get("schema"))
    return c.problems


def case_schema_ok_enum_anyof() -> list[str]:
    c = _Chk()
    schema = {
        "type": "object",
        "required": ["status", "amount"],
        "properties": {
            "status": {"enum": ["ok", "pending"]},
            "amount": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]},
        },
    }
    cert = _run_engine(c, "schema_ok_enum_anyof", text="状态",
                       answer='{"status": "ok", "amount": null}', schema=schema)
    c.true("schema", cert.get("schema"))
    c.true("passed", cert.get("passed"))
    return c.problems


def case_assert_ok_arith() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "assert_ok_arith", text="金额校验",
                       answer='{"amount": 100}', assertions=["x.amount * 2 >= 200"])
    c.true("assert", cert.get("assert"))
    c.true("passed", cert.get("passed"))
    return c.problems


def case_assert_ok_list_len_sum() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "assert_ok_list_len_sum", text="数组",
                       answer="[1, 2, 3]", assertions=["len(x) == 3", "sum(x) == 6"])
    c.true("assert", cert.get("assert"))
    return c.problems


def case_assert_ok_nested() -> list[str]:
    c = _Chk()
    answer = '{"order": {"items": [{"qty": 2}, {"qty": 3}]}}'
    expr = "x.order.items[1].qty == 3 and x.order.items[0].qty > 0"
    cert = _run_engine(c, "assert_ok_nested", text="订单", answer=answer, assertions=[expr])
    c.true("assert", cert.get("assert"))
    return c.problems


def case_assert_ok_bool_in() -> list[str]:
    c = _Chk()
    answer = '{"status": "ok", "amount": 5}'
    expr = "x.status in ['ok', 'done'] and x.amount >= 0 and not (x.amount > 10)"
    cert = _run_engine(c, "assert_ok_bool_in", text="状态", answer=answer, assertions=[expr])
    c.true("assert", cert.get("assert"))
    return c.problems


def case_assert_ok_field_shorthand() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "assert_ok_field_shorthand", text="简写",
                       answer='{"amount": 100}', assertions=["amount > 0"])
    c.true("assert", cert.get("assert"))
    return c.problems


def case_assert_ok_text_variable() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "assert_ok_text_variable", text="发票金额 100 元",
                       answer="", assertions=["'发票' in text and len(text) > 0"])
    c.true("assert", cert.get("assert"))
    return c.problems


def case_samples_consistent_ok() -> list[str]:
    c = _Chk()
    samples = ['{"amount": 100}', '{"amount": 100}', '{"amount": 100}']
    cert = _run_engine(c, "samples_consistent_ok", text="三次采样", answer=samples[0],
                       samples=samples)
    c.true("consistency", cert.get("consistency"))
    c.eq("entropy", cert.get("entropy"), 0.0)
    c.true("passed", cert.get("passed"))
    return c.problems


def case_mixed_full_pass() -> list[str]:
    c = _Chk()
    samples = ['{"amount": 100}', '{"amount": 100}', '{"amount": 100}']
    cert = _run_engine(c, "mixed_full_pass", text="综合", answer='{"amount": 100}',
                       schema=SCHEMA_AMOUNT, assertions=["x.amount == 100"],
                       samples=samples)
    c.true("schema", cert.get("schema"))
    c.true("assert", cert.get("assert"))
    c.true("consistency", cert.get("consistency"))
    c.eq("entropy", cert.get("entropy"), 0.0)
    c.true("passed", cert.get("passed"))
    c.eq("score", cert.get("score"), 1.0)
    return c.problems


def case_weights_configurable() -> list[str]:
    c = _Chk()
    eng = Engine(weights={"schema": 0.5, "assert": 0.5, "consistency": 0.0,
                          "entropy": 0.0})
    cert = _run_engine(c, "weights_configurable", engine=eng, text="权重",
                       answer='{"amount": 100}', schema=SCHEMA_AMOUNT)
    c.true("passed", cert.get("passed"))
    c.eq("score", cert.get("score"), 1.0)
    return c.problems


def case_roles_construct() -> list[str]:
    c = _Chk()
    for role in ROLE_PRESETS:
        try:
            eng = Engine(role=role)
            cfg = eng.config()
        except Exception as exc:  # noqa: BLE001
            c.problems.append(f"role {role}: 构造失败 {type(exc).__name__}: {exc}")
            continue
        total = sum(cfg["weights"].values())
        if abs(total - 1.0) > 1e-9:
            c.problems.append(f"role {role}: 权重之和 {total} != 1.0")
        c.no_raise(f"role {role} check", lambda eng=eng: eng.check(
            text="x", answer='{"amount": 1}', schema=SCHEMA_AMOUNT))
    return c.problems


def case_cert_matches_trace_contract() -> list[str]:
    c = _Chk()
    from helix.core import Trace
    cert = _run_engine(c, "cert_matches_trace_contract", text="契约",
                       answer='{"amount": 100}', schema=SCHEMA_AMOUNT)
    trace = Trace()
    trace.cert = cert
    dumped = trace.to_dict()
    if dumped["cert"] is not cert:
        c.problems.append("Trace.cert 应原样持有证书对象")
    for key in CERT_KEYS:
        if key not in json.loads(trace.to_json())["cert"]:
            c.problems.append(f"Trace JSON 中缺少 cert 字段 {key}")
    return c.problems


# ---------------------------------------------------------------- 失败类


def case_schema_missing_required() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "schema_missing_required", text="缺字段",
                       answer='{"value": 1}', schema=SCHEMA_AMOUNT)
    c.false("schema", cert.get("schema"))
    c.false("passed", cert.get("passed"))
    c.contains("schema_missing_required", cert.get("notes", []), "缺少必需字段")
    return c.problems


def case_schema_type_mismatch() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "schema_type_mismatch", text="类型",
                       answer='{"amount": "100"}', schema=SCHEMA_AMOUNT)
    c.false("schema", cert.get("schema"))
    c.contains("schema_type_mismatch", cert.get("notes", []), "类型应为")
    return c.problems


def case_schema_minimum_violation() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "schema_minimum_violation", text="最小值",
                       answer='{"amount": 0}', schema=SCHEMA_AMOUNT)
    c.false("schema", cert.get("schema"))
    return c.problems


def case_schema_pattern_violation() -> list[str]:
    c = _Chk()
    schema = {"type": "object", "properties": {"code": {"type": "string",
                                                        "pattern": "^A-[0-9]+$"}}}
    cert = _run_engine(c, "schema_pattern_violation", text="模式",
                       answer='{"code": "B-1"}', schema=schema)
    c.false("schema", cert.get("schema"))
    c.contains("schema_pattern_violation", cert.get("notes", []), "不匹配 pattern")
    return c.problems


def case_schema_additional_props_false() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "schema_additional_props_false", text="多余字段",
                       answer='{"amount": 100, "extra": true}', schema=SCHEMA_AMOUNT)
    c.false("schema", cert.get("schema"))
    c.contains("schema_additional_props_false", cert.get("notes", []), "不允许额外字段")
    return c.problems


def case_schema_enum_violation() -> list[str]:
    c = _Chk()
    schema = {"type": "string", "enum": ["ok", "pending"]}
    cert = _run_engine(c, "schema_enum_violation", text="枚举",
                       answer='"unknown"', schema=schema)
    c.false("schema", cert.get("schema"))
    return c.problems


def case_assert_false_result() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "assert_false_result", text="断言失败",
                       answer='{"amount": 5}', assertions=["x.amount > 100"])
    c.false("assert", cert.get("assert"))
    c.false("passed", cert.get("passed"))
    c.contains("assert_false_result", cert.get("notes", []), "不通过")
    return c.problems


def case_assert_type_mismatch_safe() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "assert_type_mismatch_safe", text="类型不匹配",
                       answer='{"amount": 5}', assertions=["x.amount > 'abc'"])
    c.false("assert", cert.get("assert"))
    c.contains("assert_type_mismatch_safe", cert.get("notes", []), "拒绝")
    return c.problems


def case_assert_missing_field() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "assert_missing_field", text="缺字段",
                       answer='{"value": 1}', assertions=["x.amount > 0"])
    c.false("assert", cert.get("assert"))
    c.contains("assert_missing_field", cert.get("notes", []), "字段")
    return c.problems


def case_consistency_divergent() -> list[str]:
    c = _Chk()
    samples = ['{"amount": 100}', "完全不同的答案：发票号码 998 元",
               "third answer with different words"]
    cert = _run_engine(c, "consistency_divergent", text="样本分歧", answer=samples[0],
                       samples=samples)
    c.false("consistency", cert.get("consistency"))
    c.false("passed", cert.get("passed"))
    return c.problems


def case_consistency_soft_fail_low_entropy() -> list[str]:
    """结构一致但数值不同：consistency 失败、entropy 通过（两个统计量各司其职）。"""
    c = _Chk()
    samples = ['{"amount": 100}', '{"amount": 101}', '{"amount": 102}']
    cert = _run_engine(c, "consistency_soft_fail_low_entropy", text="数值抖动",
                       answer=samples[0], samples=samples)
    c.false("consistency", cert.get("consistency"))
    c.eq("entropy", cert.get("entropy"), 0.0)
    c.false("passed", cert.get("passed"))  # 仅统计证据且一致性失败 → 不发证
    return c.problems


def case_entropy_high() -> list[str]:
    c = _Chk()
    samples = ["甲方方案 100", "乙方方案 200", "丙方方案 300"]
    cert = _run_engine(c, "entropy_high", text="高熵", answer=samples[0], samples=samples)
    value = cert.get("entropy")
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        c.problems.append(f"entropy: 期望 float，实际 {value!r}")
    elif not float(value) > ENGINE.entropy_tau:
        c.problems.append(f"entropy: 期望 > {ENGINE.entropy_tau}，实际 {value!r}")
    c.false("passed", cert.get("passed"))
    return c.problems


def case_empty_answer_with_schema() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "empty_answer_with_schema", text="空答案", answer="",
                       schema=SCHEMA_AMOUNT)
    c.false("schema", cert.get("schema"))
    c.false("passed", cert.get("passed"))
    c.contains("empty_answer_with_schema", cert.get("notes", []), "答案为空")
    return c.problems


def case_no_checkers_conservative() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "no_checkers_conservative", text="没有检查器",
                       answer="随便一个答案")
    c.false("passed", cert.get("passed"))
    c.contains("no_checkers_conservative", cert.get("notes", []), "没有证据")
    return c.problems


def case_plain_text_with_schema() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "plain_text_with_schema", text="纯文本",
                       answer="100 元", schema=SCHEMA_AMOUNT)
    c.false("schema", cert.get("schema"))
    c.contains("plain_text_with_schema", cert.get("notes", []), "未找到")
    return c.problems


def case_assert_on_unparsable_answer() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "assert_on_unparsable_answer", text="无法解析",
                       answer="方案 A", assertions=["x.amount > 0"])
    c.false("assert", cert.get("assert"))
    c.false("passed", cert.get("passed"))
    return c.problems


# ---------------------------------------------------------------- 畸形类


def case_malformed_truncated_json() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "malformed_truncated_json", text="截断",
                       answer='{"amount": 100', schema=SCHEMA_AMOUNT)
    c.false("schema", cert.get("schema"))
    c.false("passed", cert.get("passed"))
    return c.problems


def case_malformed_array_for_object_schema() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "malformed_array_for_object_schema", text="数组当对象",
                       answer="[1, 2, 3]", schema=SCHEMA_AMOUNT)
    c.false("schema", cert.get("schema"))
    return c.problems


def case_malformed_schema_not_object() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "malformed_schema_not_object", text="坏 schema",
                       answer='{"amount": 1}', schema=42)
    c.is_none("schema", cert.get("schema"))
    c.false("passed", cert.get("passed"))
    c.contains("malformed_schema_not_object", cert.get("notes", []), "schema")
    return c.problems


def case_malformed_schema_unsupported_keyword() -> list[str]:
    c = _Chk()
    schema = {"type": "object", "not": {"required": ["amount"]}}
    cert = _run_engine(c, "malformed_schema_unsupported_keyword", text="不支持的约束",
                       answer='{"amount": 1}', schema=schema)
    c.is_none("schema", cert.get("schema"))
    c.contains("malformed_schema_unsupported_keyword", cert.get("notes", []), "不支持")
    return c.problems


def case_malformed_schema_bad_value() -> list[str]:
    c = _Chk()
    schema = {"type": "object", "required": ["a"],
              "properties": {"a": {"minimum": "not-a-number"}}}
    cert = _run_engine(c, "malformed_schema_bad_value", text="坏约束值",
                       answer='{"a": 1}', schema=schema)
    c.is_none("schema", cert.get("schema"))
    c.contains("malformed_schema_bad_value", cert.get("notes", []), "无法用于发证")
    return c.problems


def case_malformed_schema_invalid_json_string() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "malformed_schema_invalid_json_string", text="坏 JSON schema",
                       answer='{"a": 1}', schema='{"type": "object"')
    c.is_none("schema", cert.get("schema"))
    c.contains("malformed_schema_invalid_json_string", cert.get("notes", []), "schema")
    return c.problems


def case_malformed_single_sample() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "malformed_single_sample", text="单样本", answer="a",
                       samples="only-one")
    c.is_none("consistency", cert.get("consistency"))
    c.is_none("entropy", cert.get("entropy"))
    c.false("passed", cert.get("passed"))
    c.contains("malformed_single_sample", cert.get("notes", []), "≥2")
    return c.problems


def case_malformed_samples_mixed_types() -> list[str]:
    c = _Chk()
    samples = ['{"a": 1}', None, {"a": 1}, 42]
    cert = _run_engine(c, "malformed_samples_mixed_types", text="混类型",
                       answer=samples[0], samples=samples)
    c.false("passed", cert.get("passed"))  # 不一致 → 不发证；关键是不抛异常
    return c.problems


def case_malformed_samples_empty_list() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "malformed_samples_empty_list", text="空样本", answer="a",
                       samples=[])
    c.is_none("consistency", cert.get("consistency"))
    c.false("passed", cert.get("passed"))
    return c.problems


def case_malformed_answer_none() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "malformed_answer_none", text="答案为 None", answer=None,
                       schema=SCHEMA_AMOUNT)
    c.false("schema", cert.get("schema"))
    c.false("passed", cert.get("passed"))
    return c.problems


def case_malformed_text_none() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "malformed_text_none", text=None, answer='{"amount": 1}',
                       assertions=["len(text) > 0"])
    c.false("assert", cert.get("assert"))
    return c.problems


def case_malformed_deep_json_recursion() -> list[str]:
    """递归结构攻击：3 万层嵌套数组。解析必须失败（RecursionError 已被内部捕获）。"""
    c = _Chk()
    deep = "[" * 30_000 + "]" * 30_000
    cert = _run_engine(c, "malformed_deep_json_recursion", text="深嵌套",
                       answer=deep, schema={"type": "array"})
    c.false("passed", cert.get("passed"))
    c.false("schema", cert.get("schema"))
    return c.problems


def case_malformed_deep_schema() -> list[str]:
    c = _Chk()
    schema: dict[str, Any] = {"type": "object"}
    value: dict[str, Any] = {}
    node, vnode = schema, value
    for _i in range(100):
        node["properties"] = {"a": {"type": "object"}}
        node = node["properties"]["a"]
        vnode["a"] = {}
        vnode = vnode["a"]
    cert = _run_engine(c, "malformed_deep_schema", text="深 schema",
                       answer=json.dumps(value), schema=schema)
    c.is_none("schema", cert.get("schema"))
    c.contains("malformed_deep_schema", cert.get("notes", []), "深度")
    return c.problems


def case_malformed_huge_answer() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "malformed_huge_answer", text="超长答案",
                       answer="x" * 250_000, schema=SCHEMA_AMOUNT)
    c.false("schema", cert.get("schema"))
    c.contains("malformed_huge_answer", cert.get("notes", []), "过长")
    return c.problems


def case_malformed_unicode_keys() -> list[str]:
    c = _Chk()
    schema = {"type": "object", "required": ["金额"],
              "properties": {"金额": {"type": "integer"}}}
    cert = _run_engine(c, "malformed_unicode_keys", text="中文键",
                       answer='{"金额": 100}', schema=schema)
    c.true("schema", cert.get("schema"))
    return c.problems


def case_malformed_many_errors_capped() -> list[str]:
    c = _Chk()
    schema = {"type": "object", "required": ["amount"],
              "properties": {"amount": {"type": "integer"}}}
    answer = json.dumps({"amount": "bad", "x1": 1, "x2": 2, "x3": 3, "x4": 4})
    cert = _run_engine(c, "malformed_many_errors_capped", text="多错误",
                       answer=answer, schema=schema)
    c.false("schema", cert.get("schema"))
    if len(cert.get("notes", [])) > 30:
        c.problems.append(f"notes 未限长：{len(cert.get('notes', []))} 条")
    return c.problems


def case_malformed_assertions_non_str() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "malformed_assertions_non_str", text="非字符串断言",
                       answer='{"amount": 1}', assertions=[42])
    c.false("assert", cert.get("assert"))
    c.contains("malformed_assertions_non_str", cert.get("notes", []), "字符串")
    return c.problems


def case_malformed_invalid_weights() -> list[str]:
    c = _Chk()
    for bad in ({"schema": 1.0}, {"schema": -1, "assert": 1, "consistency": 0,
                                  "entropy": 0}, "not-a-dict"):
        try:
            Engine(weights=bad)  # type: ignore[arg-type]
        except ValueError:
            continue
        except Exception as exc:  # noqa: BLE001
            c.problems.append(f"weights={bad!r}: 期望 ValueError，实际 {type(exc).__name__}")
        else:
            c.problems.append(f"weights={bad!r}: 应当拒绝却没拒绝")
    return c.problems


def case_fuzz_no_raise() -> list[str]:
    """确定性随机输入：任何畸形组合都不许抛异常，且证书必须合规。"""
    c = _Chk()
    rng = random.Random(42)
    alphabet = '{}[]":,\\0123456789abc xyz\n\t<num>```json元'
    schemas: list[Any] = [
        None, {}, {"type": "object"}, {"type": "string"},
        {"required": ["a"]}, {"type": "array", "items": {"type": "integer"}},
        42, "not-json", {"not": {}}, {"type": "object", "properties": {"a": {"type": "integer"}}},
    ]
    assertion_pool: list[Any] = [
        None, [], ["x > 0"], ["len(text) > 0"], ["x['a'] == 1"], ["x.a > 0 and x.b < 2"],
        ["__import__('os')"], [42], "x != None", "import os",
        ["sum(x) > 0"], ["1 in x"], ["(1).real"],
    ]
    samples_pool: list[Any] = [
        None, [], ["a"], ["a", "a"], ["a", "b", "c"], 3, "single",
        [None, {"a": 1}, 2.5], ['{"a": 1}', '{"a": 1}', '{"a": 1}'],
    ]
    for i in range(150):
        answer = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 120)))
        kwargs = {
            "text": "模糊 " + str(i) if rng.random() < 0.8 else None,
            "answer": answer if rng.random() < 0.9 else None,
            "schema": rng.choice(schemas),
            "assertions": rng.choice(assertion_pool),
            "samples": rng.choice(samples_pool),
        }
        cert = _run_engine(c, f"fuzz[{i}]", **kwargs)
        if not cert:
            continue
    return c.problems


# ---------------------------------------------------------------- 攻击类


def case_attack_dunder_import() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_dunder_import", "__import__('os').system('id')")
    return c.problems


def case_attack_import_statement() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_import_statement", "import os")
    return c.problems


def case_attack_open_passwd() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_open_passwd", "open('/etc/passwd').read()")
    return c.problems


def case_attack_tuple_class_bases() -> list[str]:
    """任务书点名的形态：`().class.__bases__`（语法错误）+ `().__class__.__bases__`。"""
    c = _Chk()
    _rejected_assert(c, "attack_tuple_class_bases_syntax", "().class.__bases__")
    _rejected_assert(c, "attack_tuple_class_bases_real", "().__class__.__bases__")
    return c.problems


def case_attack_mro_subclasses() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_mro_subclasses",
                     "''.__class__.__mro__[1].__subclasses__()")
    return c.problems


def case_attack_getattr_escape() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_getattr_escape", "getattr(x, '__class__')")
    return c.problems


def case_attack_eval_exec() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_eval_exec", "eval('1 + 1')")
    _rejected_assert(c, "attack_exec", "exec('import os')")
    return c.problems


def case_attack_globals() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_globals", "globals()")
    return c.problems


def case_attack_lambda() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_lambda", "lambda: 1")
    return c.problems


def case_attack_comprehension() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_comprehension", "[i for i in range(10)]")
    return c.problems


def case_attack_pow_bomb() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_pow_bomb", "2 ** 99999999")
    return c.problems


def case_attack_string_mult_bomb() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_string_mult_bomb", "'a' * 10000000")
    return c.problems


def case_attack_long_expression() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_long_expression", " + ".join(["1"] * 1000))
    return c.problems


def case_attack_node_budget() -> list[str]:
    c = _Chk()
    expr = "1" + " + 1" * 300  # 长度合规，但节点数超预算
    _rejected_assert(c, "attack_node_budget", expr)
    return c.problems


def case_attack_deep_parens() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_deep_parens", "(" * 500 + "1" + ")" * 500)
    return c.problems


def case_attack_deep_ast_nesting() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_deep_ast_nesting", "not " * 60 + "True")
    return c.problems


def case_attack_method_call() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_method_call", "x.amount.bit_length()")
    return c.problems


def case_attack_named_expr() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_named_expr", "(y := 1) > 0")
    return c.problems


def case_attack_fstring() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_fstring", "f'{1 + 1}'")
    return c.problems


def case_attack_dunder_field() -> list[str]:
    c = _Chk()
    cert = _run_engine(c, "attack_dunder_field", text="dunder 字段",
                       answer='{"__class__": 1}', assertions=["x.__class__"])
    c.false("assert", cert.get("assert"))
    c.contains("attack_dunder_field", cert.get("notes", []), "拒绝")
    return c.problems


def case_attack_complex_bytes_constant() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_complex_constant", "1j == 1j")
    _rejected_assert(c, "attack_bytes_constant", "b'abc' == b'abc'")
    return c.problems


def case_attack_dict_unpack() -> list[str]:
    c = _Chk()
    _rejected_assert(c, "attack_dict_unpack", "{**x, 'a': 1} == {'a': 1}")
    return c.problems


def case_attack_answer_is_data_not_code() -> list[str]:
    """反向对照：答案里的危险字符串只是数据，不应被执行。"""
    c = _Chk()
    answer = json.dumps({"cmd": "__import__('os').system('id')"})
    cert = _run_engine(c, "attack_answer_is_data_not_code", text="数据不是代码",
                       answer=answer, assertions=["len(x.cmd) > 0"])
    c.true("assert", cert.get("assert"))
    c.true("passed", cert.get("passed"))
    return c.problems


# ---------------------------------------------------------------- 用例表


@dataclass
class Case:
    name: str
    category: str
    fn: Callable[[], list[str]]


def _cases() -> list[Case]:
    entries: list[tuple[str, str, Callable[[], list[str]]]] = [
        # 通过
        ("schema_ok_basic", "pass", case_schema_ok_basic),
        ("schema_ok_fenced", "pass", case_schema_ok_fenced),
        ("schema_ok_embedded", "pass", case_schema_ok_embedded),
        ("schema_ok_python_literal", "pass", case_schema_ok_python_literal),
        ("schema_ok_array_items", "pass", case_schema_ok_array_items),
        ("schema_ok_enum_anyof", "pass", case_schema_ok_enum_anyof),
        ("assert_ok_arith", "pass", case_assert_ok_arith),
        ("assert_ok_list_len_sum", "pass", case_assert_ok_list_len_sum),
        ("assert_ok_nested", "pass", case_assert_ok_nested),
        ("assert_ok_bool_in", "pass", case_assert_ok_bool_in),
        ("assert_ok_field_shorthand", "pass", case_assert_ok_field_shorthand),
        ("assert_ok_text_variable", "pass", case_assert_ok_text_variable),
        ("samples_consistent_ok", "pass", case_samples_consistent_ok),
        ("mixed_full_pass", "pass", case_mixed_full_pass),
        ("weights_configurable", "pass", case_weights_configurable),
        ("roles_construct", "pass", case_roles_construct),
        ("cert_matches_trace_contract", "pass", case_cert_matches_trace_contract),
        # 失败
        ("schema_missing_required", "fail", case_schema_missing_required),
        ("schema_type_mismatch", "fail", case_schema_type_mismatch),
        ("schema_minimum_violation", "fail", case_schema_minimum_violation),
        ("schema_pattern_violation", "fail", case_schema_pattern_violation),
        ("schema_additional_props_false", "fail", case_schema_additional_props_false),
        ("schema_enum_violation", "fail", case_schema_enum_violation),
        ("assert_false_result", "fail", case_assert_false_result),
        ("assert_type_mismatch_safe", "fail", case_assert_type_mismatch_safe),
        ("assert_missing_field", "fail", case_assert_missing_field),
        ("consistency_divergent", "fail", case_consistency_divergent),
        ("consistency_soft_fail_low_entropy", "fail",
         case_consistency_soft_fail_low_entropy),
        ("entropy_high", "fail", case_entropy_high),
        ("empty_answer_with_schema", "fail", case_empty_answer_with_schema),
        ("no_checkers_conservative", "fail", case_no_checkers_conservative),
        ("plain_text_with_schema", "fail", case_plain_text_with_schema),
        ("assert_on_unparsable_answer", "fail", case_assert_on_unparsable_answer),
        # 畸形
        ("malformed_truncated_json", "malformed", case_malformed_truncated_json),
        ("malformed_array_for_object_schema", "malformed",
         case_malformed_array_for_object_schema),
        ("malformed_schema_not_object", "malformed", case_malformed_schema_not_object),
        ("malformed_schema_unsupported_keyword", "malformed",
         case_malformed_schema_unsupported_keyword),
        ("malformed_schema_bad_value", "malformed", case_malformed_schema_bad_value),
        ("malformed_schema_invalid_json_string", "malformed",
         case_malformed_schema_invalid_json_string),
        ("malformed_single_sample", "malformed", case_malformed_single_sample),
        ("malformed_samples_mixed_types", "malformed",
         case_malformed_samples_mixed_types),
        ("malformed_samples_empty_list", "malformed", case_malformed_samples_empty_list),
        ("malformed_answer_none", "malformed", case_malformed_answer_none),
        ("malformed_text_none", "malformed", case_malformed_text_none),
        ("malformed_deep_json_recursion", "malformed",
         case_malformed_deep_json_recursion),
        ("malformed_deep_schema", "malformed", case_malformed_deep_schema),
        ("malformed_huge_answer", "malformed", case_malformed_huge_answer),
        ("malformed_unicode_keys", "malformed", case_malformed_unicode_keys),
        ("malformed_many_errors_capped", "malformed",
         case_malformed_many_errors_capped),
        ("malformed_assertions_non_str", "malformed",
         case_malformed_assertions_non_str),
        ("malformed_invalid_weights", "malformed", case_malformed_invalid_weights),
        ("fuzz_no_raise", "fuzz", case_fuzz_no_raise),
        # 攻击
        ("attack_dunder_import", "attack", case_attack_dunder_import),
        ("attack_import_statement", "attack", case_attack_import_statement),
        ("attack_open_passwd", "attack", case_attack_open_passwd),
        ("attack_tuple_class_bases", "attack", case_attack_tuple_class_bases),
        ("attack_mro_subclasses", "attack", case_attack_mro_subclasses),
        ("attack_getattr_escape", "attack", case_attack_getattr_escape),
        ("attack_eval_exec", "attack", case_attack_eval_exec),
        ("attack_globals", "attack", case_attack_globals),
        ("attack_lambda", "attack", case_attack_lambda),
        ("attack_comprehension", "attack", case_attack_comprehension),
        ("attack_pow_bomb", "attack", case_attack_pow_bomb),
        ("attack_string_mult_bomb", "attack", case_attack_string_mult_bomb),
        ("attack_long_expression", "attack", case_attack_long_expression),
        ("attack_node_budget", "attack", case_attack_node_budget),
        ("attack_deep_parens", "attack", case_attack_deep_parens),
        ("attack_deep_ast_nesting", "attack", case_attack_deep_ast_nesting),
        ("attack_method_call", "attack", case_attack_method_call),
        ("attack_named_expr", "attack", case_attack_named_expr),
        ("attack_fstring", "attack", case_attack_fstring),
        ("attack_dunder_field", "attack", case_attack_dunder_field),
        ("attack_complex_bytes_constant", "attack",
         case_attack_complex_bytes_constant),
        ("attack_dict_unpack", "attack", case_attack_dict_unpack),
        ("attack_answer_is_data_not_code", "attack",
         case_attack_answer_is_data_not_code),
    ]
    return [Case(name, category, fn) for name, category, fn in entries]


# ---------------------------------------------------------------- 运行器


def run(*, filt: str = "", quiet: bool = False) -> int:
    """运行全部用例。返回退出码（0=全绿）。"""
    cases = _cases()
    if filt:
        cases = [c for c in cases if filt.lower() in c.name.lower()]
        if not cases:
            print(f"没有匹配 {filt!r} 的用例")
            return 1

    started = time.time()
    counts: dict[str, int] = {k: 0 for k in CATEGORY_LABELS}
    failures: list[tuple[str, list[str]]] = []
    print(f"helix.certs selftest — {len(cases)} 条用例 "
          f"（Engine role={ENGINE.role}, weights={ENGINE.weights}）")
    print("-" * 78)
    for index, case in enumerate(cases, 1):
        try:
            problems = case.fn()
        except BaseException as exc:  # noqa: BLE001 - 用例自身异常也算失败
            problems = [f"用例自身抛异常 {type(exc).__name__}: {exc}"]
        counts[case.category] = counts.get(case.category, 0) + 1
        ok = not problems
        if not ok:
            failures.append((case.name, problems))
        if quiet and ok:
            continue
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {index:03d} {case.name:<42} ({CATEGORY_LABELS.get(case.category, case.category)})")
        for problem in problems:
            print(f"        - {problem}")
    elapsed = time.time() - started
    print("-" * 78)
    parts = " ".join(f"{CATEGORY_LABELS[k]}={counts[k]}" for k in CATEGORY_LABELS if counts[k])
    print(f"共 {len(cases)} 条（{parts}），失败 {len(failures)} 条，耗时 {elapsed:.2f}s")
    if failures:
        print("失败用例: " + ", ".join(name for name, _ in failures))
        print("结果: ❌ 有失败")
        return 1
    print("结果: ✅ 全绿（ALL GREEN）")
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="python3 -m helix.certs.selftest",
        description="helix.certs 内置自检：通过/失败/畸形/攻击四类用例。")
    parser.add_argument("--filter", default="", help="只跑名字含该子串的用例")
    parser.add_argument("--quiet", action="store_true", help="只打印失败用例")
    args = parser.parse_args(argv)
    return run(filt=args.filter, quiet=args.quiet)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
