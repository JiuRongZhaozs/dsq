"""瓦片注册表：把代数声明（`TileMeta`）绑定到可执行效果（`Effect`）。

注册表是**声明层**，它只回答三个问题，一个都不靠执行：

1. 这个名字存在吗？（`get` / `names`）
2. 这组选择在代数上成立吗？（`validate`：依赖、互斥、FORM 硬约束、前提可判定性）
3. 同一类型下有哪些可选？（`by_kind`）

`validate` 刻意**只做静态判定**：不碰 IR、不执行效果、不抛异常，问题以字符串
列表返回（空 = 成立）。运行时才知道的前提（`ctx:` / `unit:` / `cap:`）由
`pipeline` 逐瓦片判定，不满足就**跳过**而不是崩 —— 静态层管"声明得对不对"，
运行时层管"这一刻能不能跑"。

## 前提条件的语法（两层共用一套）

    ctx:<key>     运行上下文 ctx 里有这个键（且不是 None）
    unit:<kind>   当前 IR 里至少有一个该 kind 的单元（kind ∈ UNIT_KINDS）
    cap:<name>    ctx["capabilities"] 里声明了这个能力

其它写法一律报"无法判定"：这正是"写着需要、但没人能判定它需要什么"的情况
（空串、随手写的中文说明、拼错的键），如果不报，它就会在运行时被静默忽略。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Sequence

from .kinds import Effect, Tile, TileKind, TileMeta, violates_form_order

#: 前提条件的可判定语法前缀（`parse_precondition` 认这些）
PRECONDITION_PREFIXES: tuple[str, ...] = ("ctx:", "unit:", "cap:")


# ---------------------------------------------------------------- 前提条件


def parse_precondition(token: str) -> tuple[str, str] | None:
    """把 `"ctx:tools"` 解析成 `("ctx", "tools")`；不可判定的写法返回 None。"""
    if not isinstance(token, str):
        return None
    text = token.strip()
    for prefix in PRECONDITION_PREFIXES:
        payload = text[len(prefix):].strip()
        if text.startswith(prefix) and payload:
            return prefix[:-1], payload
    return None


def preconditions_syntax_problems(meta: TileMeta) -> list[str]:
    """静态检查：前提条件是否写得能被判定（不执行、不看 IR）。"""
    problems: list[str] = []
    for token in meta.preconditions:
        if parse_precondition(token) is None:
            problems.append(
                f"{meta.name} 的前提条件 {token!r} 无法判定"
                f"（语法：ctx:<key> / unit:<kind> / cap:<name>）"
            )
    return problems


def _has_capability(caps: Any, name: str) -> bool:
    if caps is None:
        return False
    if isinstance(caps, Mapping):
        return bool(caps.get(name, False))
    if isinstance(caps, (set, frozenset, list, tuple)):
        return name in caps
    return False


def preconditions_unmet(meta: TileMeta, ir: Any = None,
                        ctx: Mapping[str, Any] | None = None) -> list[str]:
    """运行时检查：返回**未满足**的前提条件（空 = 可执行）。

    与 `preconditions_syntax_problems` 的分工：那条管"写得对不对"，这条管
    "这一刻能不能跑"。写法本身就不可判定的，这里也算未满足（宁可跳过）。
    """
    unmet: list[str] = []
    context: Mapping[str, Any] = ctx if isinstance(ctx, Mapping) else {}
    caps = context.get("capabilities")
    kinds = {u.kind for u in (ir.units if ir is not None else ())}
    for token in meta.preconditions:
        parsed = parse_precondition(token)
        if parsed is None:
            unmet.append(f"前提条件 {token!r} 无法判定")
            continue
        space, key = parsed
        if space == "ctx":
            if key not in context or context.get(key) is None:
                unmet.append(f"ctx:{key} 缺失")
        elif space == "unit":
            if key not in kinds:
                unmet.append(f"unit:{key} 不存在")
        elif space == "cap":
            if not _has_capability(caps, key):
                unmet.append(f"cap:{key} 不可用")
    return unmet


# ---------------------------------------------------------------- 注册表


class TileRegistry:
    """`TileMeta -> Tile` 的注册表。**同名只能注册一次**（重名是配置 bug）。"""

    def __init__(self) -> None:
        self._tiles: dict[str, Tile] = {}

    # ---------------------------------------------------------------- 写
    def register(self, meta: TileMeta, effect: Effect) -> None:
        """注册一个瓦片（声明 + 效果）。重名 / 空名 / 不可调用效果都直接报错。"""
        if not isinstance(meta, TileMeta):
            raise TypeError(f"meta 必须是 TileMeta，收到 {type(meta).__name__}")
        name = meta.name
        if not isinstance(name, str) or not name.strip():
            raise ValueError("瓦片名不能为空")
        if name in self._tiles:
            raise ValueError(f"瓦片重名: {name}（已注册）")
        if not isinstance(meta.kind, TileKind):
            raise TypeError(f"{name} 的 kind 必须是 TileKind，收到 {meta.kind!r}")
        if not callable(effect):
            raise TypeError(f"{name} 的 effect 必须可调用，收到 {type(effect).__name__}")
        if not isinstance(meta.exclusive_group, str):
            raise TypeError(f"{name}.exclusive_group 必须是 str")
        for field_name in ("requires", "preconditions"):
            values = getattr(meta, field_name)
            if isinstance(values, (str, bytes)) or not hasattr(values, "__iter__"):
                raise TypeError(f"{name}.{field_name} 必须是字符串序列")
            for value in values:
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{name}.{field_name} 含空项: {value!r}")
        self._tiles[name] = Tile(meta=meta, effect=effect)

    # ---------------------------------------------------------------- 读
    def get(self, name: str) -> Tile | None:
        return self._tiles.get(name)

    def all(self) -> list[TileMeta]:
        """所有已注册瓦片的声明，**按注册顺序**（稳定，便于日志复现）。"""
        return [tile.meta for tile in self._tiles.values()]

    def by_kind(self, kind: TileKind) -> list[TileMeta]:
        """同一类型下的全部瓦片（按注册顺序）。"""
        return [tile.meta for tile in self._tiles.values() if tile.meta.kind is kind]

    def names(self) -> list[str]:
        return list(self._tiles)

    def __len__(self) -> int:
        return len(self._tiles)

    def __contains__(self, name: object) -> bool:
        return name in self._tiles

    # ---------------------------------------------------------------- 校验
    def validate(self, names: Sequence[str]) -> list[str]:
        """检查一组瓦片选择是否成立（返回问题列表，空 = 成立）。

        `names` 的**顺序视为执行顺序**，所以 FORM 硬约束能在这里判定；要跑的
        时候用 `pipeline.normalize` 做拓扑纠正，`run` 会拿纠正后的顺序来校验。
        """
        problems: list[str] = []
        seen: set[str] = set()
        ordered: list[TileMeta] = []
        for raw in names or ():
            name = str(raw)
            if name in seen:
                problems.append(f"重复选中: {name}")
                continue
            seen.add(name)
            tile = self._tiles.get(name)
            if tile is None:
                problems.append(f"未注册的瓦片: {name}")
                continue
            ordered.append(tile.meta)
        selected = {m.name for m in ordered}

        # 1) 依赖：写着的都必须在场，而且自己不能依赖自己
        for meta in ordered:
            for dep in meta.requires:
                if dep == meta.name:
                    problems.append(f"{meta.name} 依赖自身，永远不会满足")
                elif dep not in self._tiles:
                    problems.append(f"{meta.name} 依赖的 {dep} 未注册")
                elif dep not in selected:
                    problems.append(f"{meta.name} 依赖 {dep}，但未选中")

        # 2) 互斥组：同组最多选一个（划分拟阵）
        groups: dict[str, list[str]] = {}
        for meta in ordered:
            if meta.exclusive_group:
                groups.setdefault(meta.exclusive_group, []).append(meta.name)
        for group in sorted(groups):
            members = groups[group]
            if len(members) > 1:
                problems.append(
                    f"互斥组 {group} 同时选中了 {len(members)} 个: {', '.join(members)}"
                )

        # 3) FORM 硬约束（按给定顺序判定）
        form_metas = [m for m in ordered if m.kind is TileKind.FORM]
        for problem in violates_form_order(form_metas):
            problems.append(f"FORM 硬约束违反: {problem}")

        # 4) 前提条件：写得能不能被判定 / 声明是否自相矛盾
        for meta in ordered:
            problems.extend(preconditions_syntax_problems(meta))
            if meta.needs_stable_prefix and meta.breaks_prefix_cache:
                problems.append(
                    f"{meta.name} 同时声明 needs_stable_prefix 与 breaks_prefix_cache"
                    f"（自相矛盾：既要稳前缀，又一定打破它）"
                )
        return problems
