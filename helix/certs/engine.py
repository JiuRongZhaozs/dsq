"""证书引擎（Engine）：一个原语，六个角色。

== 这是什么 ==
本地小模型不缺"会不会"，缺的是"敢不敢交答案"。证书就是那张"敢交"的凭据：
把一次答案压成七个字段，让上游（runner/analyze/metrics）可以只凭证书就做
决策，而不必理解检查器内部。

    cert = {
      "schema": bool|None,        # 结构契约：答案是否符合 JSON Schema 子集
      "assert": bool|None,        # 语义契约：任务自定义断言（AST 白名单求值）
      "consistency": bool|None,   # 统计证据：n 个样本两两一致
      "entropy": float|None,      # 统计证据：模板归一化熵 ∈ [0,1]（越低越确定）
      "passed": bool,             # 最终是否发证
      "score": float,             # 加权综合分 ∈ [0,1]
      "notes": [...],             # 人可读解释（为什么不发证）
    }

这七个字段与 `helix.core.schema.Trace.cert` 的约定逐字段兼容，
`risk.validate_cert` 可以做机器校验。

== 五类检查器 ==
schema（`schema_check`）/ assert（`assert_check`）/
consistency + entropy（`samples`）/ risk（`risk`，聚合器）。
全部纯标准库、全部对畸形输入返回 passed=False + notes、绝不向上抛异常。

== 默认权重（可在 Engine(weights={...}) 覆盖，也可用 role 预设覆盖） ==
    schema 0.35 / assert 0.30 / consistency 0.20 / entropy 0.15

  理由（细节见 risk.py 模块文档）：
  * 显式契约（schema+assert）0.65：确定、可审计、不会被"同分布的错误"骗过；
  * 统计证据（consistency+entropy）0.35：只是代理指标，模型可以"自信地一致错"，
    因此只能调节分数，不能单独发证（无硬证据时门槛额外 +0.10）；
  * schema > assert：结构先于语义，且 schema 通常机器生成、assert 可能写错；
  * entropy 最低：二阶信号，只用于定性"确定/发散"。

== 通过判据 ==
硬检查器失败 → 一票否决；否则 score >= pass_score（默认 0.80，仅统计证据时
0.90）且 coverage >= min_coverage（默认 0.30，防止凭一个弱检查器发证）。
没有提供任何检查器 → passed=False（没有证据就没有证书）。

== 六个角色 ==
`Engine(role=...)`：gate（①推理门禁，默认）/ coverage（②覆盖定义）/
artifact（③工件验收）/ train_gate（④训练门禁）/ exam（⑤考卷）/
conflict（⑥冲突仲裁）。P0 只把 gate 做到可用可测，其余是同一聚合器换参数。

用法::

    from helix.certs import Engine, check_answer
    cert = Engine().check(text="...", answer='{"amount": 100}',
                          schema={"type": "object", "required": ["amount"]},
                          assertions=["x.amount > 0"], samples=["...", "..."])
    assert cert["passed"] is True

    cert = check_answer(text="...", answer="{}", assertions=["x.amount > 0"])
"""

from __future__ import annotations

import json
import os
from typing import Any

from .assert_check import (
    DEFAULT_MAX_DEPTH as ASSERT_MAX_DEPTH,
    DEFAULT_MAX_LENGTH as ASSERT_MAX_LENGTH,
    DEFAULT_MAX_NODES as ASSERT_MAX_NODES,
    DEFAULT_MAX_GROWTH as ASSERT_MAX_GROWTH,
    SAFE_BUILTINS,
    check_assertions,
)
from .common import CheckerResult, nota
from .jsonutil import canonical_json_text, extract_json, is_found
from .risk import (
    ROLE_PRESETS,
    aggregate,
    make_failed_cert,
    normalize_weights,
)
from .samples import (
    DEFAULT_MAX_SAMPLE_CHARS,
    DEFAULT_MAX_SAMPLES,
    DEFAULT_SHINGLE_K,
    DEFAULT_W_SHINGLE,
    DEFAULT_W_TEMPLATE,
    check_consistency,
    check_entropy,
)
from .schema_check import MAX_SCHEMA_DEPTH, validate_schema

_INVALID = object()


def _coerce_text(value: Any, *, max_chars: int) -> tuple[str, list[str]]:
    if value is None:
        return "", ["输入: text 为 None，按空文本处理"]
    if isinstance(value, str):
        text = value
    elif isinstance(value, (bytes, bytearray)):
        text = bytes(value).decode("utf-8", "replace")
        return text, ["输入: text 是字节串，已按 UTF-8 解码"]
    else:
        text = str(value)
        return text, [f"输入: text 类型 {type(value).__name__}，已转成字符串"]
    if len(text) > max_chars:
        return text[:max_chars], [f"输入: text 超过 {max_chars} 字符，已截断"]
    return text, []


def _positive_int(value: Any, name: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} 必须是正整数，实际 {value!r}")
    return value


def _unit(value: Any, name: str, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须是数字，实际 {type(value).__name__}")
    value = float(value)
    if value != value or value < 0.0 or value > 1.0:
        raise ValueError(f"{name} 必须在 [0,1] 内，实际 {value}")
    return value


class Engine:
    """证书引擎。线程内无状态（每次 check 都是纯函数语义），可复用。"""

    def __init__(self, *,
                 role: str = "gate",
                 weights: dict[str, float] | None = None,
                 pass_score: float | None = None,
                 min_coverage: float | None = None,
                 soft_only_penalty: float | None = None,
                 consistency_tau: float | None = None,
                 entropy_tau: float | None = None,
                 shingle_k: int | None = None,
                 w_shingle: float | None = None,
                 w_template: float | None = None,
                 assert_allowed_funcs: dict[str, Any] | None = None,
                 assert_max_length: int | None = None,
                 assert_max_nodes: int | None = None,
                 assert_max_depth: int | None = None,
                 assert_max_growth: int | None = None,
                 max_samples: int | None = None,
                 max_sample_chars: int | None = None,
                 max_answer_chars: int = 200_000,
                 max_schema_depth: int | None = None):
        if not isinstance(role, str) or role not in ROLE_PRESETS:
            raise ValueError(
                f"未知 role {role!r}；可用角色: {sorted(ROLE_PRESETS)}")
        preset = ROLE_PRESETS[role]
        self.role = role
        self.role_description = preset["description"]
        self.weights = normalize_weights(weights if weights is not None else preset["weights"])
        self.pass_score = _unit(pass_score, "pass_score", preset["pass_score"])
        self.min_coverage = _unit(min_coverage, "min_coverage", preset["min_coverage"])
        self.soft_only_penalty = _unit(soft_only_penalty, "soft_only_penalty",
                                       preset["soft_only_penalty"])
        self.consistency_tau = _unit(consistency_tau, "consistency_tau",
                                     preset["consistency_tau"])
        self.entropy_tau = _unit(entropy_tau, "entropy_tau", preset["entropy_tau"])
        self.shingle_k = _positive_int(shingle_k, "shingle_k", DEFAULT_SHINGLE_K)
        self.w_shingle = _unit(w_shingle, "w_shingle", DEFAULT_W_SHINGLE)
        self.w_template = _unit(w_template, "w_template", DEFAULT_W_TEMPLATE)
        self.assert_max_length = _positive_int(assert_max_length, "assert_max_length",
                                               ASSERT_MAX_LENGTH)
        self.assert_max_nodes = _positive_int(assert_max_nodes, "assert_max_nodes",
                                              ASSERT_MAX_NODES)
        self.assert_max_depth = _positive_int(assert_max_depth, "assert_max_depth",
                                              ASSERT_MAX_DEPTH)
        self.assert_max_growth = _positive_int(assert_max_growth, "assert_max_growth",
                                               ASSERT_MAX_GROWTH)
        self.max_samples = _positive_int(max_samples, "max_samples", DEFAULT_MAX_SAMPLES)
        self.max_sample_chars = _positive_int(max_sample_chars, "max_sample_chars",
                                             DEFAULT_MAX_SAMPLE_CHARS)
        self.max_answer_chars = _positive_int(max_answer_chars, "max_answer_chars",
                                             200_000)
        self.max_schema_depth = _positive_int(max_schema_depth, "max_schema_depth",
                                             MAX_SCHEMA_DEPTH)

        funcs = dict(SAFE_BUILTINS)
        if assert_allowed_funcs:
            if not isinstance(assert_allowed_funcs, dict):
                raise ValueError("assert_allowed_funcs 必须是 dict")
            for name, func in assert_allowed_funcs.items():
                if not isinstance(name, str) or not name.isidentifier():
                    raise ValueError(f"assert_allowed_funcs 的名字非法: {name!r}")
                if not callable(func):
                    raise ValueError(f"assert_allowed_funcs[{name!r}] 必须可调用")
                funcs[name] = func
        self.allowed_funcs = funcs

    # -- 配置快照（日志/报告用） ---------------------------------------
    def config(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "role_description": self.role_description,
            "weights": dict(self.weights),
            "pass_score": self.pass_score,
            "min_coverage": self.min_coverage,
            "soft_only_penalty": self.soft_only_penalty,
            "consistency_tau": self.consistency_tau,
            "entropy_tau": self.entropy_tau,
            "shingle_k": self.shingle_k,
            "w_shingle": self.w_shingle,
            "w_template": self.w_template,
            "assert_max_length": self.assert_max_length,
            "assert_max_nodes": self.assert_max_nodes,
            "assert_max_depth": self.assert_max_depth,
            "assert_max_growth": self.assert_max_growth,
            "max_samples": self.max_samples,
            "max_sample_chars": self.max_sample_chars,
            "max_answer_chars": self.max_answer_chars,
            "max_schema_depth": self.max_schema_depth,
            "allowed_funcs": sorted(self.allowed_funcs),
        }

    # -- 主入口 --------------------------------------------------------
    def check(self, *, text: Any = "", answer: Any = "",
              samples: Any = None, schema: Any = None,
              assertions: Any = None) -> dict[str, Any]:
        """对一条答案发证。返回 Trace.cert 兼容字典。**永不抛异常**。"""
        cert, _detail = self.check_detailed(text=text, answer=answer, samples=samples,
                                            schema=schema, assertions=assertions)
        return cert

    def check_detailed(self, *, text: Any = "", answer: Any = "",
                       samples: Any = None, schema: Any = None,
                       assertions: Any = None) -> tuple[dict[str, Any], dict[str, Any]]:
        """同 check，额外返回每个检查器的细节（只给 CLI/调试用，不进 cert）。"""
        try:
            return self._run(text=text, answer=answer, samples=samples,
                             schema=schema, assertions=assertions)
        except (KeyboardInterrupt, SystemExit):  # pragma: no cover
            raise
        except BaseException as exc:  # noqa: BLE001 - 证书引擎的最后一道防线
            try:
                desc = f"{type(exc).__name__}: {exc}"
            except Exception:  # pragma: no cover - 异常自身的 __str__ 也坏了
                desc = type(exc).__name__
            cert = make_failed_cert(f"聚合: 证书引擎内部异常（已捕获，未上抛）：{desc}")
            return cert, {"internal_error": desc, "config": self.config()}

    def check_trace(self, trace: Any, *, side: str = "local",
                    samples: Any = None, schema: Any = None,
                    assertions: Any = None) -> dict[str, Any]:
        """直接对一条 Trace（或等价的 dict）发证：text 取 task.text，answer 取 side.answer。"""
        text, answer = self._trace_fields(trace, side)
        return self.check(text=text, answer=answer, samples=samples,
                          schema=schema, assertions=assertions)

    @staticmethod
    def _trace_fields(trace: Any, side: str) -> tuple[Any, Any]:
        try:
            if isinstance(trace, dict):
                task = trace.get("task") or {}
                side_obj = trace.get(side) or {}
                return task.get("text", ""), side_obj.get("answer", "")
            task = getattr(trace, "task", None)
            side_obj = getattr(trace, side, None)
            return getattr(task, "text", ""), getattr(side_obj, "answer", "")
        except Exception:
            return "", ""

    # -- 内部：真正执行 ------------------------------------------------
    def _run(self, *, text: Any, answer: Any, samples: Any, schema: Any,
             assertions: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        notes: list[str] = []

        text_s, text_notes = _coerce_text(text, max_chars=self.max_answer_chars)
        notes.extend(text_notes)

        extracted = extract_json(answer, max_text=self.max_answer_chars)
        if extracted.note:
            notes.append(f"answer: {extracted.note}")
        parsed = extracted.obj

        results: dict[str, CheckerResult] = {}

        # 1) schema
        schema_obj, schema_notes = self._schema_input(schema)
        if schema is not None:
            if schema_obj is _INVALID:
                # 不适用（配置/解析问题），不是答案的错；note 由检查器结果携带一次。
                reason = schema_notes[-1] if schema_notes else "schema 不合法"
                if reason.startswith("schema: "):
                    reason = reason[len("schema: "):]
                results["schema"] = nota("schema", reason)
            else:
                notes.extend(schema_notes)  # 仅"从字符串/文件解析成功"这类信息
                results["schema"] = validate_schema(
                    parsed, schema_obj, max_depth=self.max_schema_depth)

        # 2) assert（AND 语义；输入是解析后的 JSON 对象）
        if assertions is not None:
            results["assert"] = check_assertions(
                assertions, obj=parsed, text=text_s,
                allowed_funcs=self.allowed_funcs,
                max_length=self.assert_max_length,
                max_nodes=self.assert_max_nodes,
                max_depth=self.assert_max_depth,
                max_growth=self.assert_max_growth,
            )

        # 3) consistency / 4) entropy（同一批样本）
        if samples is not None:
            results["consistency"] = check_consistency(
                samples, tau=self.consistency_tau, shingle_k=self.shingle_k,
                w_shingle=self.w_shingle, w_template=self.w_template,
                max_samples=self.max_samples,
                max_sample_chars=self.max_sample_chars)
            results["entropy"] = check_entropy(
                samples, tau=self.entropy_tau,
                max_samples=self.max_samples,
                max_sample_chars=self.max_sample_chars)

        cert, agg_detail = aggregate(
            results,
            weights=self.weights,
            pass_score=self.pass_score,
            min_coverage=self.min_coverage,
            soft_only_penalty=self.soft_only_penalty,
            extra_notes=notes,
        )

        detail: dict[str, Any] = {
            "role": self.role,
            "role_description": self.role_description,
            "config": self.config(),
            "inputs": {
                "text_chars": len(text_s),
                "answer_type": type(answer).__name__,
                "answer_kind": extracted.kind,
                "answer_parsed": is_found(parsed),
                "answer_preview": (canonical_json_text(parsed, max_chars=600)
                                   if is_found(parsed) else text_s[:200]),
                "assertion_count": (len(assertions) if isinstance(assertions, (list, tuple))
                                    else (1 if isinstance(assertions, str) else 0)),
                "samples_count": (len(samples) if isinstance(samples, (list, tuple))
                                  else (1 if samples is not None else 0)),
                "schema_given": schema is not None,
            },
            "checkers": {name: result.to_dict() for name, result in results.items()},
            "aggregate": agg_detail,
        }
        return cert, detail

    def _schema_input(self, schema: Any) -> tuple[Any, list[str]]:
        """把 schema 参数规整成 dict；无法规整时返回 (_INVALID, notes)。"""
        if schema is None:
            return None, []
        if isinstance(schema, dict):
            return schema, []
        if isinstance(schema, (bytes, bytearray)):
            try:
                schema = bytes(schema).decode("utf-8", "replace")
            except Exception:  # pragma: no cover
                return _INVALID, ["schema: 字节串无法解码"]
        if isinstance(schema, str):
            raw = schema.strip()
            if not raw:
                return _INVALID, ["schema: 传入空字符串"]
            try:
                parsed = json.loads(raw)
            except (json.JSONDecodeError, ValueError, RecursionError):
                parsed = None
            if isinstance(parsed, dict):
                return parsed, ["schema: 已从 JSON 字符串解析"]
            if parsed is not None:
                return _INVALID, ["schema: JSON 字符串必须解析成对象"]
            # 尝试当作文件路径（CLI 之外的便捷路径；只读，不改任何文件）
            if len(raw) < 4096 and os.path.isfile(raw):
                try:
                    with open(raw, "r", encoding="utf-8") as fh:
                        loaded = json.load(fh)
                except (OSError, json.JSONDecodeError, ValueError, RecursionError) as exc:
                    return _INVALID, [f"schema: 读取文件失败（{type(exc).__name__}）"]
                if isinstance(loaded, dict):
                    return loaded, [f"schema: 已从文件读取 {raw}"]
                return _INVALID, ["schema: 文件内容不是 JSON 对象"]
            return _INVALID, ["schema: 既不是 JSON 对象也不是可读文件路径"]
        return _INVALID, [f"schema: 类型不支持（{type(schema).__name__}）"]


def check_answer(*, text: Any = "", answer: Any = "", samples: Any = None,
                 schema: Any = None, assertions: Any = None,
                 role: str = "gate", **engine_kwargs: Any) -> dict[str, Any]:
    """便捷函数：用默认配置（或指定 role）对一条答案发证。永不抛异常。"""
    engine = Engine(role=role, **engine_kwargs)
    return engine.check(text=text, answer=answer, samples=samples,
                        schema=schema, assertions=assertions)
