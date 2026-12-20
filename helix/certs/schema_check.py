"""JSON Schema 子集校验（纯标准库）。

支持的关键字（这就是证书的"结构契约"）：
  type / required / properties / items / enum / const / minimum / maximum /
  exclusiveMinimum / exclusiveMaximum / multipleOf / minLength / maxLength /
  pattern / minItems / maxItems / uniqueItems / minProperties / maxProperties /
  additionalProperties / anyOf / oneOf / allOf

支持 `type` 为字符串或字符串列表；`items` 为单个 schema 或 schema 数组（元组校验）。

刻意不支持（遇到即拒发证，而不是静默放过）：
  $ref / $defs / definitions / patternProperties / dependencies /
  if / then / else / not / contains / propertyNames / unevaluated* / format

理由：这些关键字要么需要外部引用解析（$ref），要么语义容易被半实现搞错
（if/not）。**"校验器不懂这条约束"和"答案违反了这条约束"是两件事**，
前者必须返回 None（不适用）并在 notes 里说明，绝不能当成通过——否则
证书就是在为一条它没看过的规则背书。而 $schema/title/description 等纯
注解关键字不含约束，安全忽略。

校验器对深度（默认 64）与错误条数（默认 12）都有上限，且不递归爆栈。
"""

from __future__ import annotations

import math
import re
from typing import Any

from .common import CheckerResult, nota
from .jsonutil import NOT_FOUND, is_found

#: 校验深度上限：schema 或答案超过这个嵌套层数 → 拒绝（不适用），不递归爆栈。
MAX_SCHEMA_DEPTH = 64
#: 最多收集多少条错误（再多的错误对"为什么不发证"没有增量信息）。
MAX_ERRORS = 12

#: 纯注解、无约束，可安全忽略。
_ANNOTATIONS = frozenset({
    "$schema", "$id", "$comment", "title", "description", "default",
    "examples", "deprecated", "readOnly", "writeOnly",
})

#: 有约束语义但本引擎不支持 → 一律拒绝发证。
_UNSUPPORTED = frozenset({
    "$ref", "$defs", "definitions", "patternProperties", "dependencies",
    "dependentRequired", "dependentSchemas", "if", "then", "else", "not",
    "contains", "propertyNames", "unevaluatedProperties", "unevaluatedItems",
    "minContains", "maxContains", "format", "contentEncoding", "contentMediaType",
})


class InvalidSchema(Exception):
    """schema 本身不合法 / 含不支持约束 —— 不是答案的错，结论应为"不适用"。"""


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def json_equal(a: Any, b: Any) -> bool:
    """类型严格相等的 JSON 等价（1 != True，1 == 1.0）。"""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if _is_number(a) and _is_number(b):
        if isinstance(a, float) and (math.isnan(a) or math.isinf(a)):
            return a == b
        if isinstance(b, float) and (math.isnan(b) or math.isinf(b)):
            return a == b
        return a == b
    if isinstance(a, str) or isinstance(b, str):
        return isinstance(a, str) and isinstance(b, str) and a == b
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(json_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return (set(a.keys()) == set(b.keys())
                and all(json_equal(a[k], b[k]) for k in a))
    return False


def _type_ok(value: Any, type_name: str) -> bool:
    if type_name == "object":
        return isinstance(value, dict)
    if type_name == "array":
        return isinstance(value, list)
    if type_name == "string":
        return isinstance(value, str)
    if type_name == "boolean":
        return isinstance(value, bool)
    if type_name == "null":
        return value is None
    if type_name == "integer":
        return _is_int(value)
    if type_name == "number":
        return _is_number(value)
    raise InvalidSchema(f"未知 type: {type_name!r}")


def _path(path: str, key: Any) -> str:
    if isinstance(key, int):
        return f"{path}[{key}]"
    if isinstance(key, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key or ""):
        return f"{path}.{key}"
    return f"{path}[{key!r}]"


def _validate(value: Any, schema: Any, path: str, depth: int,
              errors: list[str], max_depth: int, max_errors: int) -> None:
    """把错误收集进 errors（不抛异常，除非 schema 本身非法）。"""
    if len(errors) >= max_errors:
        return
    if depth > max_depth:
        raise InvalidSchema(f"schema/答案嵌套超过最大深度 {max_depth}（在 {path} 处）")
    if not isinstance(schema, dict):
        raise InvalidSchema(f"子 schema 在 {path} 处不是 JSON 对象")
    unsupported = _UNSUPPORTED.intersection(schema)
    if unsupported:
        raise InvalidSchema(f"schema 含不支持的约束关键字: {sorted(unsupported)}（在 {path} 处）")

    def err(msg: str) -> None:
        if len(errors) < max_errors:
            errors.append(f"{path}: {msg}")

    # -- enum / const（与类型无关，先判） ------------------------------
    if "enum" in schema:
        enum = schema["enum"]
        if not isinstance(enum, list):
            raise InvalidSchema(f"enum 必须是数组（在 {path} 处）")
        if not any(json_equal(value, cand) for cand in enum):
            err(f"值 {_short(value)} 不在 enum {_short(enum)} 中")
    if "const" in schema:
        if not json_equal(value, schema["const"]):
            err(f"值 {_short(value)} 不等于 const {_short(schema['const'])}")

    # -- type ----------------------------------------------------------
    if "type" in schema:
        tspec = schema["type"]
        names = tspec if isinstance(tspec, list) else [tspec]
        if not isinstance(tspec, (str, list)) or not all(isinstance(x, str) for x in names):
            raise InvalidSchema(f"type 必须是字符串或字符串数组（在 {path} 处）")
        if not any(_type_ok(value, name) for name in names):
            err(f"类型应为 {'/'.join(names)}，实际 {type(value).__name__}")

    # -- 数值约束（仅对数字生效） --------------------------------------
    if _is_number(value):
        if "minimum" in schema:
            bound = schema["minimum"]
            if not _is_number(bound):
                raise InvalidSchema(f"minimum 必须是数字（在 {path} 处）")
            if value < bound:
                err(f"值 {value} 小于 minimum {bound}")
        if "maximum" in schema:
            bound = schema["maximum"]
            if not _is_number(bound):
                raise InvalidSchema(f"maximum 必须是数字（在 {path} 处）")
            if value > bound:
                err(f"值 {value} 大于 maximum {bound}")
        if "exclusiveMinimum" in schema:
            bound = schema["exclusiveMinimum"]
            if not _is_number(bound):
                raise InvalidSchema(f"exclusiveMinimum 必须是数字（在 {path} 处）")
            if value <= bound:
                err(f"值 {value} 必须大于 {bound}")
        if "exclusiveMaximum" in schema:
            bound = schema["exclusiveMaximum"]
            if not _is_number(bound):
                raise InvalidSchema(f"exclusiveMaximum 必须是数字（在 {path} 处）")
            if value >= bound:
                err(f"值 {value} 必须小于 {bound}")
        if "multipleOf" in schema:
            step = schema["multipleOf"]
            if not _is_number(step) or step <= 0:
                raise InvalidSchema(f"multipleOf 必须是正数（在 {path} 处）")
            quotient = value / step
            if abs(quotient - round(quotient)) > 1e-9:
                err(f"值 {value} 不是 {step} 的整数倍")

    # -- 字符串约束 ----------------------------------------------------
    if isinstance(value, str):
        if "minLength" in schema and _is_int(schema["minLength"]):
            if len(value) < schema["minLength"]:
                err(f"字符串长度 {len(value)} 小于 minLength {schema['minLength']}")
        elif "minLength" in schema:
            raise InvalidSchema(f"minLength 必须是整数（在 {path} 处）")
        if "maxLength" in schema and _is_int(schema["maxLength"]):
            if len(value) > schema["maxLength"]:
                err(f"字符串长度 {len(value)} 大于 maxLength {schema['maxLength']}")
        elif "maxLength" in schema:
            raise InvalidSchema(f"maxLength 必须是整数（在 {path} 处）")
        if "pattern" in schema:
            pattern = schema["pattern"]
            if not isinstance(pattern, str):
                raise InvalidSchema(f"pattern 必须是字符串（在 {path} 处）")
            try:
                matched = re.search(pattern, value) is not None
            except re.error as exc:
                raise InvalidSchema(f"pattern 不是合法正则: {exc}") from None
            if not matched:
                err(f"值 {_short(value)} 不匹配 pattern {pattern!r}")

    # -- 数组约束 ------------------------------------------------------
    if isinstance(value, list):
        if "minItems" in schema:
            if not _is_int(schema["minItems"]):
                raise InvalidSchema(f"minItems 必须是整数（在 {path} 处）")
            if len(value) < schema["minItems"]:
                err(f"数组长度 {len(value)} 小于 minItems {schema['minItems']}")
        if "maxItems" in schema:
            if not _is_int(schema["maxItems"]):
                raise InvalidSchema(f"maxItems 必须是整数（在 {path} 处）")
            if len(value) > schema["maxItems"]:
                err(f"数组长度 {len(value)} 大于 maxItems {schema['maxItems']}")
        if "uniqueItems" in schema:
            flag = schema["uniqueItems"]
            if not isinstance(flag, bool):
                raise InvalidSchema(f"uniqueItems 必须是布尔（在 {path} 处）")
            if flag:
                for i in range(len(value)):
                    for j in range(i + 1, len(value)):
                        if json_equal(value[i], value[j]):
                            err(f"数组元素 [{i}] 与 [{j}] 重复（uniqueItems）")
                            break
        if "items" in schema:
            items = schema["items"]
            if isinstance(items, dict):
                for i, elem in enumerate(value):
                    _validate(elem, items, _path(path, i), depth + 1,
                              errors, max_depth, max_errors)
            elif isinstance(items, list):
                for i, sub in enumerate(items):
                    if i < len(value):
                        _validate(value[i], sub, _path(path, i), depth + 1,
                                  errors, max_depth, max_errors)
            else:
                raise InvalidSchema(f"items 必须是对象或数组（在 {path} 处）")

    # -- 对象约束 ------------------------------------------------------
    if isinstance(value, dict):
        if "minProperties" in schema:
            if not _is_int(schema["minProperties"]):
                raise InvalidSchema(f"minProperties 必须是整数（在 {path} 处）")
            if len(value) < schema["minProperties"]:
                err(f"对象字段数 {len(value)} 小于 minProperties {schema['minProperties']}")
        if "maxProperties" in schema:
            if not _is_int(schema["maxProperties"]):
                raise InvalidSchema(f"maxProperties 必须是整数（在 {path} 处）")
            if len(value) > schema["maxProperties"]:
                err(f"对象字段数 {len(value)} 大于 maxProperties {schema['maxProperties']}")
        required = schema.get("required")
        if required is not None:
            if not isinstance(required, list) or not all(isinstance(k, str) for k in required):
                raise InvalidSchema(f"required 必须是字符串数组（在 {path} 处）")
            missing = [k for k in required if k not in value]
            if missing:
                err(f"缺少必需字段: {missing}")
        properties = schema.get("properties")
        if properties is not None and not isinstance(properties, dict):
            raise InvalidSchema(f"properties 必须是对象（在 {path} 处）")
        properties = properties or {}
        for key, sub in properties.items():
            if key in value:
                _validate(value[key], sub, _path(path, key), depth + 1,
                          errors, max_depth, max_errors)
        if "additionalProperties" in schema:
            ap = schema["additionalProperties"]
            extras = [k for k in value if k not in properties]
            if ap is False:
                if extras:
                    err(f"不允许额外字段: {extras}")
            elif ap is True:
                pass
            elif isinstance(ap, dict):
                for key in extras:
                    _validate(value[key], ap, _path(path, key), depth + 1,
                              errors, max_depth, max_errors)
            else:
                raise InvalidSchema(f"additionalProperties 必须是布尔或对象（在 {path} 处）")

    # -- 组合器 --------------------------------------------------------
    if "allOf" in schema:
        subs = schema["allOf"]
        if not isinstance(subs, list):
            raise InvalidSchema(f"allOf 必须是数组（在 {path} 处）")
        for sub in subs:
            _validate(value, sub, path, depth + 1, errors, max_depth, max_errors)
    if "anyOf" in schema:
        subs = schema["anyOf"]
        if not isinstance(subs, list) or not subs:
            raise InvalidSchema(f"anyOf 必须是非空数组（在 {path} 处）")
        ok = False
        for sub in subs:
            sub_errors: list[str] = []
            try:
                _validate(value, sub, path, depth + 1, sub_errors, max_depth, max_errors)
            except InvalidSchema:
                raise
            if not sub_errors:
                ok = True
                break
        if not ok:
            err("anyOf 无一个分支通过")
    if "oneOf" in schema:
        subs = schema["oneOf"]
        if not isinstance(subs, list) or not subs:
            raise InvalidSchema(f"oneOf 必须是非空数组（在 {path} 处）")
        hits = 0
        for sub in subs:
            sub_errors: list[str] = []
            _validate(value, sub, path, depth + 1, sub_errors, max_depth, max_errors)
            if not sub_errors:
                hits += 1
                if hits > 1:
                    break
        if hits != 1:
            err(f"oneOf 应恰好命中 1 个分支，实际 {hits} 个")


def _short(value: Any, limit: int = 60) -> str:
    try:
        text = repr(value)
    except Exception:  # pragma: no cover - 极端对象
        return "<unrepr>"
    return text if len(text) <= limit else text[:limit] + "…"


def validate_schema(obj: Any, schema: Any, *,
                    max_depth: int = MAX_SCHEMA_DEPTH,
                    max_errors: int = MAX_ERRORS) -> CheckerResult:
    """对解析后的对象做 JSON Schema 子集校验。

    obj 可以是 NOT_FOUND（答案里没有 JSON），此时结论为"不通过"：
    有结构契约却抽不出结构，本身就是失败。
    """
    if not is_found(obj) or obj is NOT_FOUND:
        return CheckerResult(name="schema", ok=False, score=0.0,
                             notes=["schema: 答案中未找到可校验的 JSON 值（无法验证结构契约）"],
                             detail={"checked": False})
    if schema is None:
        return nota("schema", "未提供 schema")
    if not isinstance(schema, dict):
        return nota("schema", f"schema 必须是 JSON 对象（实际 {type(schema).__name__}）")
    errors: list[str] = []
    try:
        _validate(obj, schema, "$", 0, errors, max_depth=max_depth,
                  max_errors=max_errors)
    except InvalidSchema as exc:
        return nota("schema", f"schema 无法用于发证：{exc}", invalid=True)
    except RecursionError:
        return nota("schema", f"schema/答案嵌套超过 Python 递归上限（>{max_depth} 层），拒绝发证")
    except MemoryError:
        return nota("schema", "schema/答案过大，拒绝发证")
    except Exception as exc:  # 兜底：校验器自身绝不能把异常抛给上层
        return nota("schema", f"schema 校验内部异常（已捕获）：{type(exc).__name__}: {exc}")

    if errors:
        notes = [f"schema: 不通过，共 {len(errors)} 处不符"]
        notes += [f"schema: {e}" for e in errors]
        return CheckerResult(name="schema", ok=False, score=0.0,
                             notes=notes, detail={"errors": errors})
    return CheckerResult(name="schema", ok=True, score=1.0,
                         notes=["schema: 通过（结构契约满足）"],
                         detail={"errors": []})
