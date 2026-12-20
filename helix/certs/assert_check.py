"""安全断言（AST 白名单求值）。

用途：把"任务要求"写成一条表达式（如 ``x.amount > 0``），在本地模型交出
答案后立即求值。它必须能做到三件事：
  1. 对合法表达式给出确定的真/假；
  2. 对任何越权表达式**拒绝**并把理由写进 notes；
  3. 对任何畸形输入**不抛异常**（上层是 runner，崩了会拖死整条链路）。

== 白名单（允许的 AST 节点） ==
  Expression / Expr / Module（只允许"单个表达式"）
  BoolOp + And, Or（短路求值）
  UnaryOp + Not, USub, UAdd
  BinOp + Add, Sub, Mult, Div, FloorDiv, Mod（含序列拼接/重复的规模上限）
  Compare + Eq, NotEq, Lt, LtE, Gt, GtE, In, NotIn, Is, IsNot（支持链式比较）
  Name（只读；名字不以 _ 开头）
  Constant（int/float/str/bool/None）
  List / Tuple / Set / Dict（字面量容器）
  Subscript + Slice（只读下标/切片）
  Attribute（只允许**公开名字**，且运行时只允许出现在 JSON 对象上）
  Call（函数必须是 ast.Name 且在白名单内：len/sum/min/max/abs）

== 明确拒绝的节点及原因 ==
  Import / ImportFrom      ：代码执行入口（__import__('os') 的第一步）
  Lambda                   ：延迟求值，可绕过静态检查的直觉
  ListComp/SetComp/DictComp/GeneratorExp：隐式作用域 + 资源放大
  Await/Yield              ：异步/生成器语义，与证书无关
  NamedExpr                ：赋值，破坏"纯表达式"假设
  JoinedStr/FormattedValue ：f-string 可内嵌任意表达式，白名单审计困难
  Pow / LShift / RShift / BitOr / BitAnd / BitXor / MatMult：
                             整数/内存炸弹（2**99999999、'a'*... 的变体）
  Starred                  ：参数展开，隐藏实参个数

== 运行时限制（防 DoS，与静态白名单互补） ==
  表达式长度 ≤ 2000 字符；AST 节点数 ≤ 200；嵌套深度 ≤ 32；
  序列拼接/重复结果 ≤ 100000 元素；不允许多次调用造成超线性放大。

== 逃逸链为什么打不通 ==
  * ``__import__``/``open``/``eval``/``exec``/``getattr``/``globals`` 既不是
    白名单函数，也不是可解析的名字 → 静态拒绝；
  * ``().__class__.__bases__``：Attribute 名以下划线开头 → 静态拒绝
    （``().class`` 本身是语法错误，也走"语法拒绝"分支）；
  * ``"".__class__.__mro__[1].__subclasses__()``：Attribute 带下划线 → 拒绝；
    即使绕过静态检查，求值器对 Attribute 只认 RODict 的公开字段，
    Call 只认 ast.Name 形式，方法调用（ast.Attribute 作 func）直接拒绝；
  * 答案里的字符串只是数据：``{"cmd": "__import__('os')"}`` 不会被执行。
"""

from __future__ import annotations

import ast
import warnings
from typing import Any

from .common import CheckerResult, nota
from .jsonutil import NOT_FOUND, RODict, ROList, is_found, wrap_json

#: 默认允许的函数（只有这五个；权重/行为都写死在文档里，便于审计）。
SAFE_BUILTINS: dict[str, Any] = {
    "len": len,
    "sum": sum,
    "min": min,
    "max": max,
    "abs": abs,
}

DEFAULT_MAX_LENGTH = 2000
DEFAULT_MAX_NODES = 200
DEFAULT_MAX_DEPTH = 32
DEFAULT_MAX_GROWTH = 100_000

_ALLOWED_NODE_TYPES = frozenset({
    ast.Expression, ast.Expr, ast.Module,
    ast.BoolOp, ast.And, ast.Or,
    ast.UnaryOp, ast.Not, ast.USub, ast.UAdd,
    ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
    ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.In, ast.NotIn, ast.Is, ast.IsNot,
    ast.Name, ast.Load,
    ast.Constant,
    ast.List, ast.Tuple, ast.Set, ast.Dict,
    ast.Subscript, ast.Slice,
    ast.Attribute,
    ast.Call,
})

_SAFE_CONSTANT_TYPES = (int, float, str, bool, type(None))


class AssertViolation(Exception):
    """表达式不安全 / 无法求值。只有本模块内部使用，永不上抛到上层。"""


def _reject(name: str, reason: str, *, expression: str = "", **detail: Any) -> CheckerResult:
    return CheckerResult(
        name=name, ok=False, score=0.0,
        notes=[f"{name}: 拒绝（{reason}）"],
        detail={"expression": expression[:200], **detail},
    )


# ---------------------------------------------------------------- 静态预检


def _precheck(tree: ast.AST, funcs: dict[str, Any], *,
              max_nodes: int, max_depth: int,
              expression: str) -> list[ast.AST]:
    """白名单 + 规模预检。返回遍历到的节点列表（供 detail 统计）。"""
    nodes: list[ast.AST] = []
    stack: list[tuple[ast.AST, int]] = [(tree, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            raise AssertViolation(f"表达式嵌套过深（>{max_depth} 层）")
        nodes.append(node)
        if len(nodes) > max_nodes:
            raise AssertViolation(f"表达式节点数超限（>{max_nodes}）")
        for child in ast.iter_child_nodes(node):
            stack.append((child, depth + 1))

    for node in nodes:
        if type(node) not in _ALLOWED_NODE_TYPES:
            raise AssertViolation(f"禁止的语法节点 {type(node).__name__}（安全白名单外）")
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr.endswith("_"):
                raise AssertViolation(f"禁止访问私有/魔术属性 .{node.attr}")
        if isinstance(node, ast.Name):
            if node.id.startswith("_"):
                raise AssertViolation(f"禁止使用以下划线开头的名字 {node.id!r}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise AssertViolation("只允许调用白名单函数，不允许方法调用/属性调用")
            if node.func.id not in funcs:
                raise AssertViolation(f"函数 {node.func.id}() 不在白名单 {sorted(funcs)}")
            if node.keywords:
                raise AssertViolation("不允许关键字参数")
        if isinstance(node, ast.Constant):
            if not isinstance(node.value, _SAFE_CONSTANT_TYPES):
                raise AssertViolation(f"不允许的常量类型 {type(node.value).__name__}")
        if isinstance(node, ast.Dict):
            for key in node.keys:
                if key is None:
                    raise AssertViolation("不允许 dict 展开（**mapping）")
    return nodes


# ---------------------------------------------------------------- 求值器


class _Evaluator:
    """递归下降求值器。手写而不用 compile/eval：每一步都能查类型和预算。"""

    def __init__(self, ctx: dict[str, Any], funcs: dict[str, Any], *,
                 max_nodes: int, max_depth: int, max_growth: int):
        self.ctx = ctx
        self.funcs = funcs
        self.budget = max_nodes
        self.max_depth = max_depth
        self.growth = max_growth
        self.depth = 0

    def run(self, node: ast.AST) -> Any:
        value = self._eval(node)
        try:
            return bool(value)
        except Exception as exc:
            raise AssertViolation(f"结果无法判断真值：{type(exc).__name__}") from None

    # -- 分发 ----------------------------------------------------------
    def _eval(self, node: ast.AST) -> Any:
        self.budget -= 1
        if self.budget < 0:
            raise AssertViolation("求值节点预算耗尽")
        self.depth += 1
        try:
            if self.depth > self.max_depth:
                raise AssertViolation("求值嵌套过深")
            if isinstance(node, ast.Constant):
                return node.value
            if isinstance(node, ast.Name):
                return wrap_json(self._resolve_name(node.id))
            if isinstance(node, ast.Attribute):
                return self._attr(node)
            if isinstance(node, ast.Subscript):
                return self._subscript(node)
            if isinstance(node, ast.Slice):
                return self._slice(node)
            if isinstance(node, ast.BoolOp):
                return self._boolop(node)
            if isinstance(node, ast.UnaryOp):
                return self._unary(node)
            if isinstance(node, ast.BinOp):
                return self._binop(node)
            if isinstance(node, ast.Compare):
                return self._compare(node)
            if isinstance(node, ast.List):
                return [self._eval(x) for x in node.elts]
            if isinstance(node, ast.Tuple):
                return tuple(self._eval(x) for x in node.elts)
            if isinstance(node, ast.Set):
                return {self._eval(x) for x in node.elts}
            if isinstance(node, ast.Dict):
                out = {}
                for key, val in zip(node.keys, node.values):
                    k = self._eval(key)
                    try:
                        hash(k)
                    except TypeError:
                        raise AssertViolation("dict 字面量的键不可哈希") from None
                    out[k] = self._eval(val)
                return wrap_json(out)
            if isinstance(node, ast.Call):
                return self._call(node)
        finally:
            self.depth -= 1
        raise AssertViolation(f"求值器不支持的节点 {type(node).__name__}")

    # -- 名字 ----------------------------------------------------------
    def _resolve_name(self, name: str) -> Any:
        if name in self.ctx:
            return self.ctx[name]
        x = self.ctx.get("x")
        if isinstance(x, RODict):
            data = object.__getattribute__(x, "_data")
            if name in data:
                return data[name]
            raise AssertViolation(f"答案对象中没有字段 {name!r}")
        raise AssertViolation(f"未定义的名称 {name!r}（可用变量: {sorted(self.ctx)}）")

    # -- 属性/下标 -----------------------------------------------------
    def _attr(self, node: ast.Attribute) -> Any:
        base = self._eval(node.value)
        name = node.attr
        if isinstance(base, RODict):
            data = object.__getattribute__(base, "_data")
            if name in data:
                return wrap_json(data[name])
            raise AssertViolation(f"答案对象中没有字段 {name!r}")
        raise AssertViolation(
            f"不允许在 {type(base).__name__} 上取属性 .{name}（只允许 JSON 对象字段）")

    def _subscript(self, node: ast.Subscript) -> Any:
        base = self._eval(node.value)
        key = self._eval(node.slice)
        if not isinstance(base, (RODict, ROList, list, tuple, str, dict)):
            raise AssertViolation(f"不允许对 {type(base).__name__} 取下标")
        try:
            return wrap_json(base[key])
        except (KeyError, IndexError):
            raise AssertViolation(f"下标/键 {key!r} 不存在") from None
        except ValueError as exc:
            raise AssertViolation(f"下标参数不合法：{exc}") from None
        except TypeError:
            raise AssertViolation(f"下标类型不合法: {type(key).__name__}") from None

    def _slice(self, node: ast.Slice) -> slice:
        def bound(sub: ast.AST | None) -> int | None:
            if sub is None:
                return None
            value = self._eval(sub)
            if value is None:
                return None
            if not isinstance(value, int) or isinstance(value, bool):
                raise AssertViolation("切片参数必须是整数或 None")
            return value

        return slice(bound(node.lower), bound(node.upper), bound(node.step))

    # -- 逻辑/算术 -----------------------------------------------------
    def _boolop(self, node: ast.BoolOp) -> Any:
        if isinstance(node.op, ast.And):
            value: Any = True
            for sub in node.values:
                value = self._eval(sub)
                if not _truthy(value):
                    return value
            return value
        value = False
        for sub in node.values:
            value = self._eval(sub)
            if _truthy(value):
                return value
        return value

    def _unary(self, node: ast.UnaryOp) -> Any:
        value = self._eval(node.operand)
        if isinstance(node.op, ast.Not):
            return not _truthy(value)
        if isinstance(node.op, ast.USub):
            if not _is_number(value):
                raise AssertViolation("一元负号只能用于数字")
            return -value
        if isinstance(node.op, ast.UAdd):
            if not _is_number(value):
                raise AssertViolation("一元正号只能用于数字")
            return +value
        raise AssertViolation("不支持的一元运算")

    def _binop(self, node: ast.BinOp) -> Any:
        left = self._eval(node.left)
        right = self._eval(node.right)
        op = node.op
        try:
            if isinstance(op, ast.Add):
                self._guard_growth(left, right)
                return left + right
            if isinstance(op, ast.Sub):
                return left - right
            if isinstance(op, ast.Mult):
                if isinstance(left, (str, bytes, list, tuple)) or isinstance(right, (str, bytes, list, tuple)):
                    if isinstance(left, (str, bytes, list, tuple)):
                        seq, factor = left, right
                    else:
                        seq, factor = right, left
                    if not isinstance(factor, int) or isinstance(factor, bool):
                        raise AssertViolation("序列重复的倍数必须是整数")
                    if factor < 0:
                        raise AssertViolation("序列重复倍数不能为负")
                    if len(seq) * factor > self.growth:
                        raise AssertViolation(f"序列重复结果过大（>{self.growth} 元素）")
                    return seq * factor
                return left * right
            if isinstance(op, ast.Div):
                return left / right
            if isinstance(op, ast.FloorDiv):
                return left // right
            if isinstance(op, ast.Mod):
                return left % right
        except AssertViolation:
            raise
        except ZeroDivisionError:
            raise AssertViolation("除零") from None
        except (TypeError, OverflowError, ValueError) as exc:
            raise AssertViolation(f"运算类型不匹配：{type(exc).__name__}") from None
        raise AssertViolation("不支持的二元运算")

    def _guard_growth(self, left: Any, right: Any) -> None:
        seq_types = (str, bytes, list, tuple)
        if isinstance(left, seq_types) or isinstance(right, seq_types):
            if type(left) is not type(right):
                raise AssertViolation("字符串/序列不能与其它类型相加")
            if len(left) + len(right) > self.growth:
                raise AssertViolation(f"序列拼接结果过大（>{self.growth} 元素）")

    def _compare(self, node: ast.Compare) -> bool:
        left = self._eval(node.left)
        for op, comp in zip(node.ops, node.comparators):
            right = self._eval(comp)
            ok = self._apply_compare(op, left, right)
            if not ok:
                return False
            left = right
        return True

    def _apply_compare(self, op: ast.cmpop, left: Any, right: Any) -> bool:
        try:
            if isinstance(op, ast.Eq):
                return left == right
            if isinstance(op, ast.NotEq):
                return left != right
            if isinstance(op, ast.Lt):
                return left < right
            if isinstance(op, ast.LtE):
                return left <= right
            if isinstance(op, ast.Gt):
                return left > right
            if isinstance(op, ast.GtE):
                return left >= right
            if isinstance(op, ast.In):
                return left in right
            if isinstance(op, ast.NotIn):
                return left not in right
            if isinstance(op, ast.Is):
                return left is right
            if isinstance(op, ast.IsNot):
                return left is not right
        except TypeError as exc:
            raise AssertViolation(
                f"比较类型不匹配：{type(left).__name__} 与 {type(right).__name__}") from None
        except Exception as exc:  # pragma: no cover - 容器比较的兜底
            raise AssertViolation(f"比较失败：{type(exc).__name__}") from None
        raise AssertViolation("不支持的比较运算")

    # -- 调用 ----------------------------------------------------------
    def _call(self, node: ast.Call) -> Any:
        func_name = node.func.id  # _precheck 已保证是白名单内的 ast.Name
        func = self.funcs[func_name]
        args = [self._eval(arg) for arg in node.args]
        try:
            result = func(*args)
        except (TypeError, ValueError, OverflowError) as exc:
            raise AssertViolation(f"{func_name}() 参数不合法：{type(exc).__name__}") from None
        except AssertViolation:
            raise
        except Exception as exc:  # pragma: no cover - 兜底
            raise AssertViolation(f"{func_name}() 求值异常：{type(exc).__name__}") from None
        return wrap_json(result)


def _truthy(value: Any) -> bool:
    try:
        return bool(value)
    except Exception:
        raise AssertViolation("真值判断失败") from None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# ---------------------------------------------------------------- 对外 API


def evaluate_assertion(expression: Any, *, obj: Any = NOT_FOUND, text: str = "",
                       allowed_funcs: dict[str, Any] | None = None,
                       max_length: int = DEFAULT_MAX_LENGTH,
                       max_nodes: int = DEFAULT_MAX_NODES,
                       max_depth: int = DEFAULT_MAX_DEPTH,
                       max_growth: int = DEFAULT_MAX_GROWTH) -> CheckerResult:
    """求值单条断言。永不抛异常。

    可用变量：``x``（解析后的答案对象，未解析时为 None）、``answer``（同 x）、
    ``text``（任务原文）。答案对象的字段可直接写名字（``amount > 0``）或
    ``x.amount`` / ``x["amount"]``。
    """
    funcs = dict(SAFE_BUILTINS)
    if allowed_funcs:
        funcs.update(allowed_funcs)
    if not isinstance(expression, str):
        return _reject("assert", f"表达式必须是字符串（实际 {type(expression).__name__}）")
    src = expression.strip()
    if not src:
        return _reject("assert", "表达式为空")
    if len(src) > max_length:
        return _reject("assert", f"表达式过长（{len(src)} 字符 > 上限 {max_length}）",
                       expression=src)

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(src, mode="eval")
    except SyntaxError as exc:
        return _reject("assert", f"表达式语法错误：{exc.msg}", expression=src)
    except (ValueError, TypeError, MemoryError, RecursionError, OverflowError) as exc:
        return _reject("assert", f"表达式无法解析：{type(exc).__name__}", expression=src)
    except Exception as exc:  # pragma: no cover - 解析器兜底
        return _reject("assert", f"表达式无法解析：{type(exc).__name__}", expression=src)

    try:
        nodes = _precheck(tree, funcs, max_nodes=max_nodes, max_depth=max_depth,
                          expression=src)
    except AssertViolation as exc:
        return _reject("assert", str(exc), expression=src)
    except RecursionError:
        return _reject("assert", "表达式嵌套过深，拒绝求值", expression=src)

    base = wrap_json(obj) if is_found(obj) else None
    ctx: dict[str, Any] = {"x": base, "answer": base, "text": text if isinstance(text, str) else ""}
    evaluator = _Evaluator(ctx, funcs, max_nodes=max_nodes, max_depth=max_depth,
                           max_growth=max_growth)
    try:
        result = evaluator.run(tree.body)
    except AssertViolation as exc:
        return _reject("assert", str(exc), expression=src, nodes=len(nodes))
    except (RecursionError, MemoryError):
        return _reject("assert", "求值深度/内存超限，拒绝求值", expression=src)
    except Exception as exc:  # 兜底：求值器自身异常也不许上抛
        return _reject("assert", f"求值内部异常（已捕获）：{type(exc).__name__}: {exc}",
                       expression=src)

    if result:
        return CheckerResult(
            name="assert", ok=True, score=1.0,
            notes=[f"assert: 通过（{_short(src)}）"],
            detail={"expression": src[:200], "nodes": len(nodes)},
        )
    return CheckerResult(
        name="assert", ok=False, score=0.0,
        notes=[f"assert: 不通过（{_short(src)} 求值为假）"],
        detail={"expression": src[:200], "nodes": len(nodes)},
    )


def _short(src: str, limit: int = 120) -> str:
    one_line = " ".join(src.split())
    return one_line if len(one_line) <= limit else one_line[:limit] + "…"


def check_assertions(expressions: Any, *, obj: Any = NOT_FOUND, text: str = "",
                     allowed_funcs: dict[str, Any] | None = None,
                     max_length: int = DEFAULT_MAX_LENGTH,
                     max_nodes: int = DEFAULT_MAX_NODES,
                     max_depth: int = DEFAULT_MAX_DEPTH,
                     max_growth: int = DEFAULT_MAX_GROWTH) -> CheckerResult:
    """对一组断言求值（AND 语义）。空/None → 不适用。永不抛异常。"""
    if expressions is None:
        return nota("assert", "未提供 assert 断言")
    if isinstance(expressions, str):
        exprs = [expressions]
    elif isinstance(expressions, (list, tuple)):
        exprs = list(expressions)
    else:
        exprs = [expressions]
    if not exprs:
        return nota("assert", "未提供 assert 断言")

    results: list[CheckerResult] = []
    for expr in exprs:
        results.append(evaluate_assertion(
            expr, obj=obj, text=text, allowed_funcs=allowed_funcs,
            max_length=max_length, max_nodes=max_nodes, max_depth=max_depth,
            max_growth=max_growth))

    passed = sum(1 for r in results if r.ok)
    total = len(results)
    notes: list[str] = []
    for r in results:
        notes.extend(r.notes)
    ok = passed == total
    score = passed / total if total else 0.0
    if ok:
        notes.insert(0, f"assert: 全部通过（{passed}/{total}）")
    else:
        notes.insert(0, f"assert: 未全部通过（{passed}/{total}）")
    return CheckerResult(name="assert", ok=ok, score=score, notes=notes,
                         detail={"results": [r.to_dict() for r in results],
                                 "passed": passed, "total": total})
