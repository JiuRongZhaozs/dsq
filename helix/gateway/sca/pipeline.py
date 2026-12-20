"""两相位瓦片管线：正规化 → 拓扑纠正 → 执行 → 不变量检查与归因。

## I/O 屏障在哪

    Phase A（发请求前）: OBSERVE → FETCH → DECIDE → CONTROL → FORM
    ═══════════════ Ⅰ/Ο 屏障：网络 / 本地推理 ═══════════════
    Phase B（拿到响应后）: VERIFY → PERSIST

屏障不是一个注释，是一个**对象 + 一个回调点**：

    session = start_run(ir, names, registry)
    session.run_phase_a(ctx)               # 屏障之前
    boundary = session.boundary()          # ← SendBoundary：此刻的唯一快照
    response = call_model(boundary.ir)     # ← I/O 真的发生在这里（调用方的事）
    session.run_phase_b({**ctx, "response": response})
    result = session.finish()

`run()` 就是上面五行的封装，中途可以插一个 `after_send` 回调（拿到
`SendBoundary`，可返回 dict 合并进 Phase B 的 ctx）。不需要自己发请求就
`run(...)` 一把跑完；要在屏障上做"两套瓦片对照"或自己发请求，就用
`start_run` 手动驱动两个相位。**为什么这样切**：Phase B 的瓦片需要响应，
而一旦跨过屏障钱就花了、不可回滚，所以 Phase A 的 DECIDE 必须宁可保守 ——
这个语义只有在类型上分得开相位才守得住。

## 三条不变量（逐瓦片检查，不是事后总结）

1. **前缀归因**：每跑完一个瓦片立刻重算 `ir.prefix_hash()`，与开工时的哈希比；
   第一次真的变化时记下那个瓦片的名字 → `prefix_broken_by`。这是"哪个瓦片
   悄悄打破了前缀缓存"的唯一答案。声明 `breaks_prefix_cache=False` 却真打破了，
   额外记一条 warning（声明与实际不符，配置该改）。
2. **pinned 相对顺序不动**：瓦片改变了 pinned 单元的相对顺序 → 视为不变量违反，
   **回滚这个瓦片的效果**并记进 `errors`，绝不让坏 IR 继续往下流。
3. **单瓦片失败不中断**：抛异常 / 返回非 `ContextIR` → 记进 `errors`，下一个
   瓦片照跑；依赖它的瓦片被跳过并写明原因（`skipped`）。只捕获 `Exception`：
   `KeyboardInterrupt` / `SystemExit` 照常上抛 —— 那是不该被"记一笔然后继续"的东西。

`normalize` 对 FORM 内部顺序做**拓扑纠正**：`KIND_ORDER` 只能保证"FORM 在
CONTROL 之后"，管不了 FORM 之间（`middle` 必须先于 `facts`/`plan`/`memory`
这类硬约束）。纠正**不抛异常**，一律通过第三个返回值告警：静默重排是另一种
静默出错。
"""

from __future__ import annotations

import heapq
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Callable

from .ir import ContextIR
from .kinds import (
    FORM_ORDER_CONSTRAINTS,
    Phase,
    TileKind,
    TileMeta,
    violates_form_order,
)
from .registry import TileRegistry, preconditions_unmet

#: 屏障回调签名：拿到屏障快照，可返回要并入 Phase B ctx 的键值
AfterSend = Callable[["SendBoundary"], Mapping[str, Any] | None]


# ---------------------------------------------------------------- 正规化


def _resolve(metas: Any, registry: TileRegistry | None,
             warnings: list[str]) -> list[TileMeta]:
    """把 `names` 或 `TileMeta` 混着的一串东西解析成声明列表（去重、丢未知）。"""
    resolved: list[TileMeta] = []
    seen: set[str] = set()
    for item in metas or ():
        if isinstance(item, TileMeta):
            meta = item
        else:
            name = str(item)
            if registry is None:
                warnings.append(f"未注册的瓦片 {name}（没有注册表可查，已跳过）")
                continue
            tile = registry.get(name)
            if tile is None:
                warnings.append(f"未注册的瓦片 {name}，已跳过")
                continue
            meta = tile.meta
        if meta.name in seen:
            warnings.append(f"瓦片 {meta.name} 重复选中，已去重")
            continue
        seen.add(meta.name)
        resolved.append(meta)
    return resolved


def _order_form(form_metas: Sequence[TileMeta]) -> tuple[list[TileMeta], list[str]]:
    """按 `FORM_ORDER_CONSTRAINTS` 对 FORM 做稳定拓扑排序，违反只告警。"""
    warnings: list[str] = []
    form_metas = list(form_metas)
    if len(form_metas) < 2:
        return form_metas, warnings

    by_name = {m.name: m for m in form_metas}
    #: 名称序（调用方已按 order_key 排好）作为等待队列的 tie-break → 结果确定
    base_rank = {m.name: i for i, m in enumerate(form_metas)}

    for problem in violates_form_order(form_metas):
        warnings.append(f"FORM 硬约束违反（将纠正）: {problem}")

    succ: dict[str, list[str]] = {name: [] for name in by_name}
    indeg: dict[str, int] = {name: 0 for name in by_name}
    for before, after, _why in FORM_ORDER_CONSTRAINTS:
        if before not in by_name or after not in by_name or before == after:
            continue
        if after in succ[before]:
            continue
        succ[before].append(after)
        indeg[after] += 1

    ready = [(base_rank[name], name) for name in by_name if indeg[name] == 0]
    heapq.heapify(ready)
    ordered: list[str] = []
    while ready:
        _, name = heapq.heappop(ready)
        ordered.append(name)
        for nxt in succ[name]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                heapq.heappush(ready, (base_rank[nxt], nxt))

    if len(ordered) != len(by_name):
        stuck = ", ".join(sorted(n for n in by_name if indeg[n] > 0))
        warnings.append(f"FORM 顺序约束存在环（{stuck}），退回名称序")
        return form_metas, warnings

    result = [by_name[name] for name in ordered]
    before_names = [m.name for m in form_metas]
    after_names = [m.name for m in result]
    if after_names != before_names:
        warnings.append("FORM 顺序已按硬约束纠正: "
                        + " → ".join(before_names) + " ⇒ " + " → ".join(after_names))
    return result, warnings


def normalize(metas: Any, registry: TileRegistry | None = None
              ) -> tuple[list[TileMeta], list[TileMeta], list[str]]:
    """正规化：返回 `(phase_a, phase_b, warnings)`。

    * 相位切分走 `TileMeta.phase`（PERSIST 默认在 B，其余在 A）；
    * 相位内按 `KIND_ORDER` + 名称**稳定**排序；
    * FORM 内部再做拓扑纠正（`FORM_ORDER_CONSTRAINTS`），违反/环只告警；
    * `metas` 里可以是瓦片名（用 registry 解析）或 `TileMeta`，混着也行；
      未注册名丢进 warnings 而不是崩。

    返回的两个列表只描述**计划**，不代表都跑成功了（那是 `RunResult.executed`）。
    """
    warnings: list[str] = []
    resolved = _resolve(metas, registry, warnings)

    plain_a = sorted(
        (m for m in resolved if m.phase is Phase.A and m.kind is not TileKind.FORM),
        key=lambda m: m.order_key,
    )
    form_metas, form_warnings = _order_form(
        sorted((m for m in resolved if m.kind is TileKind.FORM), key=lambda m: m.order_key)
    )
    warnings.extend(form_warnings)
    phase_a = plain_a + form_metas
    phase_b = sorted((m for m in resolved if m.phase is Phase.B),
                     key=lambda m: m.order_key)
    return phase_a, phase_b, warnings


# ---------------------------------------------------------------- 结果


@dataclass(frozen=True)
class SendBoundary:
    """I/O 屏障处的快照：Phase A 跑完、请求还没发/响应还没回来。

    `ir` 是**发给模型的那个上下文**（Phase B 的瓦片不在里面），`executed`
    只含 Phase A 跑成功的瓦片 —— 想在屏障上做决策（降级、短路、对照实验），
    需要的全部信息都在这里，不需要回头翻日志。
    """

    ir: ContextIR
    prefix_hash: str
    tokens: int
    executed: tuple[str, ...]
    skipped: tuple[tuple[str, str], ...]
    errors: tuple[tuple[str, str], ...]


@dataclass
class RunResult:
    """一次管线执行的全部事实（失败也算事实：`errors` / `skipped` 都留着）。"""

    ir: ContextIR
    executed: list[str]
    #: (瓦片名, 原因)：依赖没跑成 / 前提不满足 / 未注册
    skipped: list[tuple[str, str]]
    #: 瓦片名 -> 异常描述（抛异常、返回类型错、破坏 pinned 顺序被回滚）
    errors: dict[str, str]
    tokens_before: int
    tokens_after: int
    prefix_before: str
    prefix_after: str
    #: 第一次打破稳定前缀的瓦片名（"" = 没被打破 / 无法归因）
    prefix_broken_by: str
    #: 正规化后的相位计划（含后来被跳过的瓦片）
    phase_a: list[str]
    phase_b: list[str]
    #: 整个请求体的哈希（含历史）。仅用于日志/归因。
    full_before: str = ""
    full_after: str = ""
    #: 旧请求体是否仍是新请求体的前缀（= 云端缓存能否复用）。
    #: **注意不是"哈希相等"**：尾部追加不动旧前缀，缓存照样命中。
    cache_reusable: bool = True
    #: 跑完后 `ir.validate()` + 选择层 `registry.validate()` 的问题
    problems: list[str] = field(default_factory=list)
    #: 正规化告警 + 声明与实际不符的告警
    warnings: list[str] = field(default_factory=list)

    @property
    def prefix_preserved(self) -> bool:
        return self.prefix_before == self.prefix_after

    @property
    def cache_preserved(self) -> bool:
        """云端缓存是否还能复用（旧请求体仍是新请求体的前缀）。

        注意与 `prefix_preserved` 的区别：
          * 尾部**追加**（`facts`/`plan`/`memory`）：头部没变、旧前缀完整 →
            `cache_preserved=True`，缓存照命中；
          * **改写历史**（`middle`/`tools`）：头部没变（`prefix_preserved=True`）
            但旧前缀被换掉了 → `cache_preserved=False`，尾部缓存全废。
        """
        return bool(self.cache_reusable)

    @property
    def ok(self) -> bool:
        return not self.errors and not self.problems


# ---------------------------------------------------------------- 执行


def _pinned_order_problem(before: Sequence[str], after: Sequence[str]) -> str:
    """pinned 单元的**相对顺序**是否被改变（只比两边都在的单元）。"""
    common = set(before) & set(after)
    kept_before = [uid for uid in before if uid in common]
    kept_after = [uid for uid in after if uid in common]
    if kept_before == kept_after:
        return ""
    return f"pinned 相对顺序 {kept_before} → {kept_after}"


class RunSession:
    """一次执行的**可延续状态**：相位之间可以停下来（这正是屏障的位置）。

    正常用 `run()` 一把跑完；要在屏障上插手时手动驱动：

        session = start_run(ir, ["shrink_sys", "facts"], reg)
        session.run_phase_a()             # 发请求前
        # ... 这里发请求，钱已经花了 ...
        session.run_phase_b({"response": resp})
        result = session.finish()
    """

    def __init__(self, registry: TileRegistry, ir: ContextIR,
                 phase_a: Sequence[TileMeta], phase_b: Sequence[TileMeta],
                 warnings: Sequence[str] = ()) -> None:
        self.registry = registry
        self.start_ir = ir
        self.ir = ir
        self._metas_a = list(phase_a)
        self._metas_b = list(phase_b)
        self.planned_a = [m.name for m in self._metas_a]
        self.planned_b = [m.name for m in self._metas_b]
        self.executed: list[str] = []
        self.skipped: list[tuple[str, str]] = []
        self.errors: dict[str, str] = {}
        self.warnings: list[str] = list(warnings)
        self.problems: list[str] = []
        self.prefix_before = ir.prefix_hash()
        self.full_before = ir.full_hash()
        self._ir_before = ir
        self.tokens_before = ir.total_tokens
        self.prefix_broken_by = ""
        self.phase_a_done = False
        self.phase_b_done = False
        self._finished: RunResult | None = None

    # -- 相位 ----------------------------------------------------------
    def run_phase_a(self, ctx: Mapping[str, Any] | None = None) -> ContextIR:
        """跑发请求前的相位（OBSERVE/FETCH/DECIDE/CONTROL/FORM）。"""
        self._run(self._metas_a, ctx)
        self.phase_a_done = True
        return self.ir

    def run_phase_b(self, ctx: Mapping[str, Any] | None = None) -> ContextIR:
        """跑拿到响应后的相位（VERIFY/PERSIST）。"""
        self._run(self._metas_b, ctx)
        self.phase_b_done = True
        return self.ir

    def boundary(self) -> SendBoundary:
        """当前 IR 的屏障快照（Phase A 之后调用才有意义）。"""
        return SendBoundary(
            ir=self.ir,
            prefix_hash=self.ir.prefix_hash(),
            tokens=self.ir.total_tokens,
            executed=tuple(self.executed),
            skipped=tuple(self.skipped),
            errors=tuple(self.errors.items()),
        )

    # -- 收尾 ----------------------------------------------------------
    def finish(self) -> RunResult:
        """结算：跑 `ir.validate()`、比对前缀、打包成运行事实（重复调用返回同一份）。"""
        if self._finished is not None:
            return self._finished
        prefix_after = self.ir.prefix_hash()
        full_after = self.ir.full_hash()
        cache_reusable = self._ir_before.is_prefix_of(self.ir)
        problems = list(self.problems)
        problems.extend(self.ir.validate())
        if prefix_after != self.prefix_before and not self.prefix_broken_by:
            self.warnings.append(
                "稳定前缀变了但没有瓦片能归因（IR 可能在管线外被改动过）"
            )
        self._finished = RunResult(
            ir=self.ir,
            executed=list(self.executed),
            skipped=list(self.skipped),
            errors=dict(self.errors),
            tokens_before=self.tokens_before,
            tokens_after=self.ir.total_tokens,
            prefix_before=self.prefix_before,
            prefix_after=prefix_after,
            full_before=self.full_before,
            full_after=full_after,
            cache_reusable=cache_reusable,
            prefix_broken_by=self.prefix_broken_by,
            phase_a=list(self.planned_a),
            phase_b=list(self.planned_b),
            problems=problems,
            warnings=list(self.warnings),
        )
        return self._finished

    # -- 内部 ----------------------------------------------------------
    def _run(self, metas: Sequence[TileMeta],
             ctx: Mapping[str, Any] | None) -> None:
        for meta in metas:
            name = meta.name
            tile = self.registry.get(name)
            if tile is None:
                self.skipped.append((name, "未注册"))
                continue
            missing = [dep for dep in meta.requires if dep not in self.executed]
            if missing:
                self.skipped.append((name, "依赖未执行: " + ", ".join(missing)))
                continue
            unmet = preconditions_unmet(meta, self.ir, ctx)
            if unmet:
                self.skipped.append((name, "前提不满足: " + "; ".join(unmet)))
                continue
            self._apply(tile, ctx)

    def _apply(self, tile: Tile, ctx: Mapping[str, Any] | None) -> None:
        meta = tile.meta
        ir = self.ir
        prefix_before_tile = ir.prefix_hash()
        pinned_before = [u.id for u in ir.pinned_units()]

        try:
            produced = tile.apply(ir, dict(ctx) if isinstance(ctx, Mapping) else ctx)
        except Exception as exc:  # noqa: BLE001 —— 单瓦片失败绝不中断管线
            self.errors[meta.name] = f"{type(exc).__name__}: {exc}"
            return

        if not isinstance(produced, ContextIR):
            self.errors[meta.name] = (
                f"effect 返回 {type(produced).__name__}，必须是 ContextIR"
            )
            return

        violation = _pinned_order_problem(
            pinned_before, [u.id for u in produced.pinned_units()])
        if violation:
            self.errors[meta.name] = f"违反 pinned 顺序不变量（已回滚）: {violation}"
            return

        self.ir = produced
        self.executed.append(meta.name)

        prefix_after_tile = produced.prefix_hash()
        if prefix_after_tile == prefix_before_tile:
            return
        # 与**开工时**的哈希比：第一次变化才算"打破"，且必须真由这个瓦片造成
        if not self.prefix_broken_by and prefix_after_tile != self.prefix_before:
            self.prefix_broken_by = meta.name
        if not meta.breaks_prefix_cache:
            self.warnings.append(
                f"{meta.name} 未声明 breaks_prefix_cache，却把稳定前缀从 "
                f"{prefix_before_tile} 改成了 {prefix_after_tile}"
            )


# ---------------------------------------------------------------- 入口


def start_run(ir: ContextIR, names: Any, registry: TileRegistry) -> RunSession:
    """正规化 + 静态校验，返回一个停在 Phase A 之前的 session。"""
    phase_a, phase_b, warnings = normalize(names, registry)
    session = RunSession(registry, ir, phase_a, phase_b, warnings)
    selection = [m.name for m in phase_a] + [m.name for m in phase_b]
    for problem in registry.validate(selection):
        session.problems.append(f"瓦片选择: {problem}")
    return session


def run(ir: ContextIR, names: Any, registry: TileRegistry,
        ctx: Mapping[str, Any] | None = None, *,
        after_send: AfterSend | None = None) -> RunResult:
    """跑完整管线（Phase A → 屏障 → Phase B），返回运行事实。

    `after_send(boundary)`：屏障回调，返回的 dict 会并进 Phase B 的 ctx
    （典型用法是在这里真发请求，然后把 `{"response": ...}` 交下去）。
    """
    session = start_run(ir, names, registry)
    session.run_phase_a(ctx)
    if after_send is not None:
        update = after_send(session.boundary())
        if isinstance(update, Mapping):
            ctx = {**dict(ctx or {}), **update}
    session.run_phase_b(ctx)
    return session.finish()
