"""答案侧 JSON 抽取 + 只读包装。

任务约定支持三种答案形态：
  1. 纯 JSON          '{"amount": 100}'
  2. ```json 代码块    '```json\\n{"amount": 100}\\n```'
  3. 首个平衡 {} 片段  '计算结果是 {"amount": 100}，请核对'

安全约束（本模块是证书引擎的输入边界，绝不能成为逃逸入口）：
  * 只做解析，绝不执行；不用 eval；
  * 输入长度/片段长度/扫描尝试次数都有上限（防内存与 CPU 放大）；
  * 超深嵌套、超长输入由调用方捕获 RecursionError / MemoryError 后降级为
    "抽取失败"，而不是抛给上层。

`RODict`/`ROList` 是给 assert 求值器用的只读包装：
  * 支持 x.amount / x["amount"] / x.tags[0] 这类自然写法；
  * 不继承 Mapping/Sequence —— 否则 keys()/items()/count() 等方法名会与
    JSON 字段名冲突（JSON 里完全可能出现 "items" / "count" 键）；
  * 属性访问在求值器里走显式 `_get_attr`，并且拒绝任何下划线开头的名字，
    因此 __class__/__globals__/__subclasses__ 这类逃逸链不可能被触发。
"""

from __future__ import annotations

import ast
import json
import re
import warnings
from dataclasses import dataclass
from typing import Any

#: 单条答案文本的最大长度（字符）。超出直接判失败，不做解析（防 DoS）。
MAX_TEXT_CHARS = 200_000
#: 平衡片段的最大长度（字符）。
MAX_FRAGMENT_CHARS = 100_000
#: 最多尝试多少个 '{' 起点去找平衡片段（病态输入时限制最坏扫描量）。
MAX_SCAN_ATTEMPTS = 4
#: 只对不超过这个长度的片段尝试 ast.literal_eval 宽松解析
#: （宽松模式是给小模型短输出兜底的，大答案必须走严格 JSON，避免构建巨大容器）。
MAX_LITERAL_CHARS = 20_000


class _NotFound:
    """哨兵：答案里没有可抽取的 JSON 值。"""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return "<NO_JSON>"


NOT_FOUND = _NotFound()


def is_found(x: Any) -> bool:
    return x is not NOT_FOUND


@dataclass
class Extract:
    """抽取结果。kind ∈ raw/fenced/balanced/literal/already/empty/none。"""

    obj: Any = NOT_FOUND
    kind: str = "none"
    note: str = ""

    @property
    def ok(self) -> bool:
        return is_found(self.obj)


_FENCE_RE = re.compile(r"```[ \t]*(?:json|JSON|Json)?[ \t]*\r?\n?(.*?)```", re.S)


def _json_loads(fragment: str) -> tuple[Any, str]:
    """返回 (obj, err)；err 为空字符串表示成功。"""
    try:
        return json.loads(fragment), ""
    except (json.JSONDecodeError, ValueError, TypeError, RecursionError, MemoryError) as exc:
        return NOT_FOUND, f"{type(exc).__name__}: {exc}"[:160]


def _literal_loads(fragment: str) -> tuple[Any, str]:
    """宽松模式：解析 Python 字面量（单引号 dict 等，小模型常见输出）。

    ast.literal_eval 只构造常量/容器，不调用任何函数，不会被用来执行代码；
    长度上限已在调用处控制。
    """
    try:
        # 样本/答案里可能出现 "\d" 这类非法转义，Python 会发 SyntaxWarning；
        # 那是调用方数据的问题，不是我们的告警，这里静音（只影响本次解析）。
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            return ast.literal_eval(fragment), ""
    except (ValueError, SyntaxError, TypeError, RecursionError, MemoryError) as exc:
        return NOT_FOUND, f"{type(exc).__name__}: {exc}"[:160]


def _balanced_end(text: str, start: int, open_ch: str, close_ch: str) -> int:
    """从 start（必须是 open_ch）开始扫首个平衡片段，返回结束下标（含），-1 表示没扫到。

    字符串感知：忽略引号内的括号，处理反斜杠转义。纯线性扫描，不递归。
    """
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        elif depth > 0 and i - start > MAX_FRAGMENT_CHARS:
            return -1
    return -1


def _try_candidates(text: str, allow_literal: bool) -> Extract:
    """按 `{'`/`[` 起点找平衡片段，逐个尝试解析。"""
    attempts = 0
    literal_fallback: tuple[str, str] | None = None
    for idx, ch in enumerate(text):
        if ch not in "{[":
            continue
        attempts += 1
        if attempts > MAX_SCAN_ATTEMPTS:
            break
        close_ch = "}" if ch == "{" else "]"
        end = _balanced_end(text, idx, ch, close_ch)
        if end < 0:
            continue
        fragment = text[idx:end + 1]
        obj, err = _json_loads(fragment)
        if is_found(obj):
            return Extract(obj=obj, kind="balanced", note="从文本中抽取首个平衡 JSON 片段")
        if allow_literal and literal_fallback is None and len(fragment) <= MAX_LITERAL_CHARS:
            lit, _lit_err = _literal_loads(fragment)
            if is_found(lit):
                literal_fallback = (fragment, "")
    if allow_literal and literal_fallback is not None:
        obj, _ = _literal_loads(literal_fallback[0])
        return Extract(obj=obj, kind="literal",
                       note="答案使用 Python 字面量（如单引号 dict），已按宽松模式解析")
    return Extract(kind="none", note="答案中未找到可解析的 JSON 片段")


def extract_json(text: Any, *, max_text: int = MAX_TEXT_CHARS,
                 allow_literal: bool = True) -> Extract:
    """从答案文本里抽取一个 JSON 值。永不抛异常。"""
    if text is None:
        return Extract(kind="empty", note="答案为空")
    if isinstance(text, (dict, list, int, float, bool)):
        # 调用方已经给了解析后的对象（int 等标量也可能是合法答案）
        return Extract(obj=text, kind="already", note="答案已是解析后的 JSON 值，跳过抽取")
    if isinstance(text, (bytes, bytearray)):
        try:
            text = bytes(text).decode("utf-8", "replace")
        except Exception:  # pragma: no cover - 理论上不会失败
            return Extract(kind="none", note="答案字节串无法解码")
    if not isinstance(text, str):
        return Extract(kind="none", note=f"答案类型不支持: {type(text).__name__}")
    if len(text) > max_text:
        return Extract(kind="none", note=f"答案过长（{len(text)} 字符 > 上限 {max_text}）")
    stripped = text.strip().lstrip("\ufeff").strip()
    if not stripped:
        return Extract(kind="empty", note="答案为空")

    # 1) 纯 JSON
    obj, _err = _json_loads(stripped)
    if is_found(obj):
        return Extract(obj=obj, kind="raw", note="")

    # 2) ```json 代码块
    for match in _FENCE_RE.finditer(text):
        body = (match.group(1) or "").strip()
        if not body:
            continue
        if len(body) > MAX_FRAGMENT_CHARS:
            continue
        obj, _err = _json_loads(body)
        if is_found(obj):
            return Extract(obj=obj, kind="fenced", note="从 ```json 代码块抽取")
        if allow_literal and len(body) <= MAX_LITERAL_CHARS:
            obj, _err = _literal_loads(body)
            if is_found(obj):
                return Extract(obj=obj, kind="literal",
                               note="代码块内是 Python 字面量，已按宽松模式解析")

    # 3) 首个平衡 {} / [] 片段
    cand = _try_candidates(stripped, allow_literal)
    if cand.ok:
        return cand
    if allow_literal and len(stripped) <= MAX_LITERAL_CHARS:
        lit, _err = _literal_loads(stripped)
        if is_found(lit):
            return Extract(obj=lit, kind="literal",
                           note="整段答案是 Python 字面量，已按宽松模式解析")
    return Extract(kind="none", note="答案中未找到可解析的 JSON 片段")


def canonical_json_text(value: Any, *, max_chars: int = 20_000) -> str:
    """把值转成稳定的规范文本（键排序），用于样本间比对。永不抛异常。"""
    try:
        s = json.dumps(value, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":"), default=str)
    except (TypeError, ValueError, RecursionError, MemoryError):
        try:
            s = repr(value)
        except Exception:  # pragma: no cover - 极端对象
            s = ""
    if len(s) > max_chars:
        s = s[:max_chars]
    return s


# ---------------------------------------------------------------- 只读包装


class RODict:
    """JSON 对象的只读视图：支持 obj[key]、obj.key、in、len()、迭代键。"""

    __slots__ = ("_data",)

    def __init__(self, data: dict):
        object.__setattr__(self, "_data", dict(data))

    # -- 容器协议 ------------------------------------------------------
    def __getitem__(self, key: Any) -> Any:
        data = object.__getattribute__(self, "_data")
        try:
            return wrap_json(data[key])
        except (KeyError, TypeError):
            raise KeyError(key) from None

    def __contains__(self, key: Any) -> bool:
        try:
            return key in object.__getattribute__(self, "_data")
        except TypeError:
            return False

    def __iter__(self):
        return iter(object.__getattribute__(self, "_data"))

    def __len__(self) -> int:
        return len(object.__getattribute__(self, "_data"))

    def __eq__(self, other: Any) -> bool:
        data = object.__getattribute__(self, "_data")
        if isinstance(other, RODict):
            return data == object.__getattribute__(other, "_data")
        if isinstance(other, dict):
            return data == other
        return NotImplemented

    __hash__ = None

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"RODict({object.__getattribute__(self, '_data')!r})"

    # -- 属性访问（求值器另有显式路径；这里兜底但拒绝下划线） ----------
    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        data = object.__getattribute__(self, "_data")
        if name in data:
            return wrap_json(data[name])
        raise AttributeError(name)


class ROList:
    """JSON 数组的只读视图：支持 list[i]、切片、in、len()、迭代。"""

    __slots__ = ("_data",)

    def __init__(self, data: list):
        object.__setattr__(self, "_data", list(data))

    def __getitem__(self, key: Any) -> Any:
        data = object.__getattribute__(self, "_data")
        if isinstance(key, slice):
            return [wrap_json(v) for v in data[key]]
        try:
            return wrap_json(data[key])
        except (IndexError, TypeError):
            raise IndexError(key) from None

    def __contains__(self, item: Any) -> bool:
        return item in object.__getattribute__(self, "_data")

    def __iter__(self):
        return (wrap_json(v) for v in object.__getattribute__(self, "_data"))

    def __len__(self) -> int:
        return len(object.__getattribute__(self, "_data"))

    def __eq__(self, other: Any) -> bool:
        data = object.__getattribute__(self, "_data")
        if isinstance(other, ROList):
            return data == object.__getattribute__(other, "_data")
        if isinstance(other, list):
            return data == other
        return NotImplemented

    __hash__ = None

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"ROList({object.__getattribute__(self, '_data')!r})"

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(name)


def wrap_json(value: Any) -> Any:
    """把解析后的 JSON 值包成只读视图（dict -> RODict, list -> ROList）。"""
    if isinstance(value, dict):
        return RODict(value)
    if isinstance(value, list):
        return ROList(value)
    return value


def unwrap_json(value: Any, *, max_depth: int = 64) -> Any:
    """只读视图 -> 普通 dict/list（写日志、比较时用）。深度受限，永不抛异常。"""
    if max_depth <= 0:
        return "<max-depth>"
    if isinstance(value, RODict):
        return {k: unwrap_json(v, max_depth=max_depth - 1)
                for k, v in object.__getattribute__(value, "_data").items()}
    if isinstance(value, ROList):
        return [unwrap_json(v, max_depth=max_depth - 1)
                for v in object.__getattribute__(value, "_data")]
    return value
