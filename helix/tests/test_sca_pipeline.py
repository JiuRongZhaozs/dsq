"""helix.gateway.sca.{registry,pipeline} 单元测试（纯 stdlib unittest，无 pytest）。

跑法（从 /root/444）:
    python3 -m unittest helix.tests.test_sca_pipeline -v

覆盖重点（按"错了会静默烧钱 / 会静默出错"的优先级）:

  * 注册表：重名必须报错（配置 bug 不能拖到运行时）；未注册/坏 effect/坏 kind 全部早失败。
  * `validate` 的四类问题：未注册名、`requires` 不满足（含未注册依赖与自依赖）、
    互斥组同组多选、FORM 硬约束；外加"前提条件写得无法判定"和自相矛盾的声明。
  * `normalize`：相位内 KIND_ORDER + 名称稳定序；FORM 内部拓扑纠正（`middle` 必须
    先于 `facts`/`plan`/`memory`）**纠正 + 告警、不抛异常**；环退回名称序；
    未注册名与重复名只告警。
  * `prefix_broken_by`：必须**指到具体那个瓦片**（第一次真变化者），
    后续瓦片不许抢占；只改非 pinned 单元时不许误报；声明与实际不符要告警。
  * 执行韧性：单瓦片抛异常 / 返回非 ContextIR / 破坏 pinned 相对顺序（回滚 + 记错）
    都不中断管线；依赖失败者的瓦片被跳过并写明原因。
  * 两相位：Phase A / Phase B 的正确切分、`send_boundary` 快照位置、
    `after_send` 回调拿到的 executed 只含 Phase A、返回的 dict 能进 Phase B 的 ctx。
  * 空瓦片集 / 空 IR / 无 pinned 单元 —— 全部不崩。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from helix.gateway.sca import pipeline  # noqa: E402
from helix.gateway.sca.ir import ContextIR, Unit, estimate_tokens  # noqa: E402
from helix.gateway.sca.kinds import TileKind, TileMeta  # noqa: E402
from helix.gateway.sca.registry import (  # noqa: E402
    TileRegistry,
    parse_precondition,
    preconditions_syntax_problems,
    preconditions_unmet,
)

SYSTEM = "你是 HELIX 的网关助手。" + "规则说明。" * 40


# ---------------------------------------------------------------- 工具


def meta(name: str, kind: TileKind, **kw) -> TileMeta:
    return TileMeta(name=name, kind=kind, **kw)


def unit(uid: str, content: str, *, kind: str = "user", pinned: bool = False) -> Unit:
    return Unit(id=uid, kind=kind, content=content, pinned=pinned,
                tokens=estimate_tokens(content))


def make_ir(system: str = SYSTEM, extra: list[dict] | None = None) -> ContextIR:
    messages = [{"role": "system", "content": system}]
    messages.extend(extra or [{"role": "user", "content": "你好"}])
    return ContextIR.from_messages(messages)


def rewrite_pinned(text: str):
    """把第一个 pinned 单元的内容换掉（会打破稳定前缀的典型瓦片）。"""
    def effect(ir: ContextIR, ctx: dict) -> ContextIR:
        targets = ir.pinned_units()
        if not targets:
            return ir
        target = targets[0]
        return ir.replace_unit(target.id, content=text,
                               tokens=estimate_tokens(text))
    return effect


def append_unit(uid: str, content: str = "补充", *, kind: str = "user",
                pinned: bool = False):
    def effect(ir: ContextIR, ctx: dict) -> ContextIR:
        return ir.append(unit(uid, content, kind=kind, pinned=pinned))
    return effect


def boom(ir: ContextIR, ctx: dict) -> ContextIR:
    raise RuntimeError("瓦片内部炸了")


def noop(ir: ContextIR, ctx: dict) -> ContextIR:
    return ir


def build_registry(*specs) -> TileRegistry:
    """specs: (TileMeta, Effect) 二元组。"""
    reg = TileRegistry()
    for m, effect in specs:
        reg.register(m, effect)
    return reg


# ---------------------------------------------------------------- 注册表


class TestRegistry(unittest.TestCase):
    def test_register_and_lookup(self):
        reg = TileRegistry()
        effect = append_unit("x1")
        reg.register(meta("facts", TileKind.FORM), effect)
        tile = reg.get("facts")
        self.assertIsNotNone(tile)
        self.assertEqual(tile.meta.name, "facts")
        self.assertIs(tile.effect, effect)
        self.assertEqual(len(reg), 1)
        self.assertIn("facts", reg)
        self.assertIsNone(reg.get("nope"))

    def test_duplicate_name_rejected(self):
        reg = build_registry((meta("tools", TileKind.FORM), noop))
        with self.assertRaises(ValueError) as ctx:
            reg.register(meta("tools", TileKind.FORM), noop)
        self.assertIn("重名", str(ctx.exception))
        self.assertEqual(reg.names(), ["tools"])

    def test_empty_name_rejected(self):
        reg = TileRegistry()
        with self.assertRaises(ValueError):
            reg.register(meta("   ", TileKind.FORM), noop)

    def test_non_callable_effect_rejected(self):
        reg = TileRegistry()
        with self.assertRaises(TypeError):
            reg.register(meta("tools", TileKind.FORM), "not-callable")  # type: ignore[arg-type]

    def test_bad_kind_rejected(self):
        reg = TileRegistry()
        with self.assertRaises(TypeError):
            reg.register(TileMeta(name="tools", kind="form"), noop)  # type: ignore[arg-type]

    def test_bad_meta_rejected(self):
        reg = TileRegistry()
        with self.assertRaises(TypeError):
            reg.register("tools", noop)  # type: ignore[arg-type]

    def test_blank_requires_rejected(self):
        reg = TileRegistry()
        with self.assertRaises(ValueError):
            reg.register(meta("x", TileKind.FETCH, requires=("",)), noop)
        with self.assertRaises(ValueError):
            reg.register(meta("y", TileKind.FETCH, preconditions=("  ",)), noop)

    def test_all_by_kind_names_are_registration_order(self):
        reg = build_registry(
            (meta("b_form", TileKind.FORM), noop),
            (meta("a_obs", TileKind.OBSERVE), noop),
            (meta("c_form", TileKind.FORM), noop),
        )
        self.assertEqual(reg.names(), ["b_form", "a_obs", "c_form"])
        self.assertEqual([m.name for m in reg.all()], ["b_form", "a_obs", "c_form"])
        self.assertEqual([m.name for m in reg.by_kind(TileKind.FORM)],
                         ["b_form", "c_form"])
        self.assertEqual(reg.by_kind(TileKind.PERSIST), [])


# ---------------------------------------------------------------- validate


class TestValidate(unittest.TestCase):
    def setUp(self):
        self.reg = build_registry(
            (meta("observe_user", TileKind.OBSERVE), noop),
            (meta("fetch_mem", TileKind.FETCH, requires=("observe_user",)), noop),
            (meta("orphan_dep", TileKind.FETCH, requires=("ghost",)), noop),
            (meta("self_dep", TileKind.FETCH, requires=("self_dep",)), noop),
            (meta("compress_a", TileKind.FORM, exclusive_group="compress"), noop),
            (meta("compress_b", TileKind.FORM, exclusive_group="compress"), noop),
            (meta("middle", TileKind.FORM), rewrite_pinned("压")),
            (meta("facts", TileKind.FORM), noop),
            (meta("plan", TileKind.FORM), noop),
            # 真实存在于 FORM_ORDER_CONSTRAINTS 的一对，用来测硬约束机制
            (meta("tools_off", TileKind.FORM), noop),
            (meta("tools", TileKind.FORM), noop),
            (meta("pre_ok", TileKind.FETCH, preconditions=("ctx:tools",)), noop),
            (meta("pre_bad", TileKind.FETCH, preconditions=("需要本地模型",)), noop),
            (meta("contradict", TileKind.FORM,
                  needs_stable_prefix=True, breaks_prefix_cache=True), noop),
        )

    def test_valid_selection_has_no_problems(self):
        self.assertEqual(self.reg.validate(["observe_user", "fetch_mem"]), [])
        self.assertEqual(self.reg.validate(["middle", "facts"]), [])
        self.assertEqual(self.reg.validate([]), [])

    def test_unknown_name(self):
        problems = self.reg.validate(["observe_user", "ghost_tile"])
        self.assertTrue(any("未注册的瓦片: ghost_tile" in p for p in problems),
                        problems)

    def test_requires_not_selected(self):
        problems = self.reg.validate(["fetch_mem"])
        self.assertTrue(any("fetch_mem 依赖 observe_user，但未选中" in p
                            for p in problems), problems)
        self.assertEqual(self.reg.validate(["observe_user", "fetch_mem"]), [])

    def test_requires_not_registered(self):
        problems = self.reg.validate(["orphan_dep"])
        self.assertTrue(any("orphan_dep 依赖的 ghost 未注册" in p for p in problems),
                        problems)

    def test_self_dependency(self):
        problems = self.reg.validate(["self_dep"])
        self.assertTrue(any("依赖自身" in p for p in problems), problems)

    def test_exclusive_group(self):
        problems = self.reg.validate(["compress_a", "compress_b"])
        self.assertTrue(any("互斥组 compress" in p for p in problems), problems)
        self.assertEqual(self.reg.validate(["compress_a"]), [])

    def test_form_hard_constraint_uses_given_order(self):
        # 用真实存在的边 tools_off→tools 测机制。
        # 注意：middle→facts 那类**跨类型**边已从 FORM_ORDER_CONSTRAINTS 移除，
        # 跨类型顺序由 KIND_ORDER 保证（FETCH 早于 FORM），不该写进 FORM 约束表。
        problems = self.reg.validate(["tools", "tools_off"])
        self.assertTrue(any("FORM 硬约束违反" in p and "tools_off 应在 tools 之前" in p
                            for p in problems), problems)
        # 顺序正确时不报
        self.assertEqual(self.reg.validate(["tools_off", "tools"]), [])

    def test_precondition_syntax(self):
        self.assertEqual(self.reg.validate(["pre_ok"]), [])
        problems = self.reg.validate(["pre_bad"])
        self.assertTrue(any("无法判定" in p and "pre_bad" in p for p in problems),
                        problems)

    def test_contradictory_declaration(self):
        problems = self.reg.validate(["contradict"])
        self.assertTrue(any("自相矛盾" in p for p in problems), problems)

    def test_duplicate_selection(self):
        problems = self.reg.validate(["middle", "middle"])
        self.assertTrue(any("重复选中: middle" in p for p in problems), problems)


class TestPreconditions(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_precondition("ctx:tools"), ("ctx", "tools"))
        self.assertEqual(parse_precondition(" unit:memory "), ("unit", "memory"))
        self.assertEqual(parse_precondition("cap:local_model"),
                         ("cap", "local_model"))
        self.assertIsNone(parse_precondition("ctx:"))
        self.assertIsNone(parse_precondition("需要本地模型"))
        self.assertIsNone(parse_precondition(""))
        self.assertIsNone(parse_precondition(None))  # type: ignore[arg-type]

    def test_syntax_problems(self):
        self.assertEqual(preconditions_syntax_problems(
            meta("a", TileKind.FETCH, preconditions=("ctx:x", "unit:memory"))), [])
        self.assertEqual(len(preconditions_syntax_problems(
            meta("b", TileKind.FETCH, preconditions=("随便写的",)))), 1)

    def test_unmet_ctx_unit_cap(self):
        m = meta("a", TileKind.FETCH,
                 preconditions=("ctx:tools", "unit:memory", "cap:local_model"))
        ir = make_ir()
        unmet = preconditions_unmet(m, ir, {})
        self.assertEqual(len(unmet), 3, unmet)
        ir2 = ir.append(unit("m1", "记忆", kind="memory"))
        unmet = preconditions_unmet(
            m, ir2, {"tools": [1], "capabilities": {"local_model": True}})
        self.assertEqual(unmet, [])

    def test_unmet_unparseable_token_counts_as_unmet(self):
        m = meta("a", TileKind.FETCH, preconditions=("需要本地模型",))
        unmet = preconditions_unmet(m, make_ir(), {})
        self.assertEqual(len(unmet), 1)
        self.assertIn("无法判定", unmet[0])


# ---------------------------------------------------------------- normalize


class TestNormalize(unittest.TestCase):
    def test_kind_order_then_name(self):
        reg = build_registry(
            (meta("z_observe", TileKind.OBSERVE), noop),
            (meta("a_fetch", TileKind.FETCH), noop),
            (meta("m_decide", TileKind.DECIDE), noop),
            (meta("b_control", TileKind.CONTROL), noop),
            (meta("a_form", TileKind.FORM), noop),
            (meta("a_persist", TileKind.PERSIST), noop),
            (meta("obs_a", TileKind.OBSERVE), noop),
            (meta("obs_b", TileKind.OBSERVE), noop),
        )
        names = ["a_persist", "a_form", "b_control", "m_decide", "a_fetch",
                 "z_observe", "obs_b", "obs_a"]
        phase_a, phase_b, warnings = pipeline.normalize(names, reg)
        self.assertEqual([m.name for m in phase_a],
                         ["obs_a", "obs_b", "z_observe", "a_fetch", "m_decide",
                          "b_control", "a_form"])
        self.assertEqual([m.name for m in phase_b], ["a_persist"])
        self.assertEqual(warnings, [])

    def test_form_internal_topological_correction(self):
        reg = build_registry(
            (meta("tools", TileKind.FORM), noop),
            (meta("middle", TileKind.FORM), noop),
            (meta("tools_off", TileKind.FORM), noop),
        )
        # 名称序是 middle→tools→tools_off；硬约束要求 tools_off 在 tools 之前
        phase_a, phase_b, warnings = pipeline.normalize(
            ["middle", "tools", "tools_off"], reg)
        self.assertEqual([m.name for m in phase_a],
                         ["tools_off", "tools", "middle"])
        self.assertEqual(phase_b, [])
        self.assertTrue(any("将纠正" in w and "tools_off 应在 tools 之前" in w
                            for w in warnings), warnings)
        self.assertTrue(any("已按硬约束纠正" in w for w in warnings), warnings)

    def test_form_order_warning_when_already_correct(self):
        reg = build_registry(
            (meta("middle", TileKind.FORM), noop),
            (meta("plan", TileKind.FORM), noop),
        )
        phase_a, _b, warnings = pipeline.normalize(["plan", "middle"], reg)
        self.assertEqual([m.name for m in phase_a], ["middle", "plan"])
        self.assertEqual(warnings, [])

    def test_form_cycle_falls_back_to_name_order(self):
        reg = build_registry(
            (meta("a", TileKind.FORM), noop),
            (meta("b", TileKind.FORM), noop),
            (meta("c", TileKind.FORM), noop),
        )
        cyc = (("a", "b", "环"), ("b", "c", "环"), ("c", "a", "环"))
        with mock.patch.object(pipeline, "FORM_ORDER_CONSTRAINTS", cyc):
            phase_a, _b, warnings = pipeline.normalize(["c", "b", "a"], reg)
        self.assertEqual([m.name for m in phase_a], ["a", "b", "c"])
        self.assertTrue(any("环" in w for w in warnings), warnings)

    def test_unknown_name_dropped_with_warning(self):
        reg = build_registry((meta("facts", TileKind.FORM), noop))
        phase_a, phase_b, warnings = pipeline.normalize(["ghost", "facts"], reg)
        self.assertEqual([m.name for m in phase_a], ["facts"])
        self.assertEqual(phase_b, [])
        self.assertTrue(any("未注册的瓦片 ghost" in w for w in warnings), warnings)

    def test_duplicate_deduped_with_warning(self):
        reg = build_registry((meta("facts", TileKind.FORM), noop))
        phase_a, _b, warnings = pipeline.normalize(["facts", "facts"], reg)
        self.assertEqual([m.name for m in phase_a], ["facts"])
        self.assertTrue(any("重复选中" in w for w in warnings), warnings)

    def test_accepts_tile_meta_objects(self):
        m = meta("facts", TileKind.FORM)
        phase_a, phase_b, warnings = pipeline.normalize([m])
        self.assertEqual([x.name for x in phase_a], ["facts"])
        self.assertEqual(phase_b, [])
        self.assertEqual(warnings, [])

    def test_empty(self):
        self.assertEqual(pipeline.normalize([]), ([], [], []))


# ---------------------------------------------------------------- 执行


class TestRunBasics(unittest.TestCase):
    def test_empty_selection(self):
        reg = build_registry((meta("facts", TileKind.FORM), noop))
        ir = make_ir()
        result = pipeline.run(ir, [], reg)
        self.assertEqual(result.executed, [])
        self.assertEqual(result.skipped, [])
        self.assertEqual(result.errors, {})
        self.assertIs(result.ir, ir)
        self.assertEqual(result.tokens_before, ir.total_tokens)
        self.assertEqual(result.tokens_after, ir.total_tokens)
        self.assertEqual(result.prefix_before, ir.prefix_hash())
        self.assertEqual(result.prefix_after, ir.prefix_hash())
        self.assertEqual(result.prefix_broken_by, "")
        self.assertEqual(result.phase_a, [])
        self.assertEqual(result.phase_b, [])
        self.assertEqual(result.problems, [])
        self.assertTrue(result.prefix_preserved)
        self.assertTrue(result.ok)

    def test_no_pinned_units(self):
        reg = build_registry((meta("facts", TileKind.FORM), noop))
        ir = ContextIR.from_messages([{"role": "user", "content": "hi"}])
        self.assertEqual(ir.pinned_units(), [])
        result = pipeline.run(ir, ["facts"], reg)
        self.assertEqual(result.executed, ["facts"])
        self.assertEqual(result.prefix_broken_by, "")
        self.assertTrue(result.prefix_preserved)

    def test_phases_split_and_order(self):
        events: list[str] = []

        def record(name):
            def effect(ir, ctx):
                events.append(name)
                return ir
            return effect

        reg = build_registry(
            (meta("obs", TileKind.OBSERVE), record("obs")),
            (meta("form", TileKind.FORM), record("form")),
            (meta("persist", TileKind.PERSIST), record("persist")),
        )
        result = pipeline.run(make_ir(), ["persist", "form", "obs"], reg)
        self.assertEqual(events, ["obs", "form", "persist"])
        self.assertEqual(result.executed, ["obs", "form", "persist"])
        self.assertEqual(result.phase_a, ["obs", "form"])
        self.assertEqual(result.phase_b, ["persist"])

    def test_tokens_before_after(self):
        reg = build_registry((meta("shrink_sys", TileKind.FORM), rewrite_pinned("短")))
        ir = make_ir()
        result = pipeline.run(ir, ["shrink_sys"], reg)
        self.assertEqual(result.tokens_before, ir.total_tokens)
        self.assertEqual(result.tokens_after, result.ir.total_tokens)
        self.assertLess(result.tokens_after, result.tokens_before)

    def test_effect_receives_ctx(self):
        seen: dict = {}

        def effect(ir, ctx):
            seen.update(ctx)
            return ir

        reg = build_registry((meta("obs", TileKind.OBSERVE), effect))
        pipeline.run(make_ir(), ["obs"], reg, {"turn": 7})
        self.assertEqual(seen["turn"], 7)

    def test_duplicate_names_execute_once(self):
        calls: list[int] = []

        def effect(ir, ctx):
            calls.append(1)
            return ir

        reg = build_registry((meta("persist_mem", TileKind.PERSIST), effect))
        result = pipeline.run(make_ir(), ["persist_mem", "persist_mem"], reg)
        self.assertEqual(calls, [1])
        self.assertEqual(result.executed, ["persist_mem"])
        self.assertTrue(any("重复选中" in w for w in result.warnings), result.warnings)

    def test_unknown_name_warns_and_continues(self):
        reg = build_registry((meta("facts", TileKind.FORM), noop))
        result = pipeline.run(make_ir(), ["ghost", "facts"], reg)
        self.assertEqual(result.executed, ["facts"])
        self.assertTrue(any("ghost" in w for w in result.warnings), result.warnings)

    def test_selection_problems_surface_in_result(self):
        reg = build_registry(
            (meta("observe_user", TileKind.OBSERVE), noop),
            (meta("fetch_mem", TileKind.FETCH, requires=("observe_user",)), noop),
        )
        result = pipeline.run(make_ir(), ["fetch_mem"], reg)
        self.assertTrue(any("依赖 observe_user" in p for p in result.problems),
                        result.problems)
        self.assertTrue(any("依赖未执行" in reason for _n, reason in result.skipped),
                        result.skipped)
        self.assertFalse(result.ok)


class TestRunBarrier(unittest.TestCase):
    def test_send_boundary_and_after_send(self):
        events: list[tuple] = []

        def obs_effect(ir, ctx):
            events.append(("a_obs", "response" in ctx))
            return ir.append(unit("seen", "看到用户消息"))

        def persist_effect(ir, ctx):
            events.append(("b_persist", ctx.get("response")))
            return ir

        reg = build_registry(
            (meta("a_obs", TileKind.OBSERVE), obs_effect),
            (meta("b_persist", TileKind.PERSIST), persist_effect),
        )

        def after_send(boundary):
            events.append(("barrier", boundary.executed, boundary.tokens,
                           boundary.ir.unit("seen") is not None))
            return {"response": "模型回复"}

        result = pipeline.run(make_ir(), ["a_obs", "b_persist"], reg,
                              after_send=after_send)
        self.assertEqual([e[0] for e in events], ["a_obs", "barrier", "b_persist"])
        self.assertFalse(events[0][1])                 # Phase A 看不到响应
        self.assertEqual(events[1][1], ("a_obs",))     # 屏障处 Phase B 还没跑
        self.assertTrue(events[1][3])                  # 屏障 IR 已含 Phase A 的改动
        self.assertEqual(events[2][1], "模型回复")      # Phase B 拿到了响应
        self.assertEqual(result.executed, ["a_obs", "b_persist"])

    def test_boundary_tokens_snapshot(self):
        reg = build_registry(
            (meta("a_obs", TileKind.OBSERVE), append_unit("n1", "新增内容" * 20)),
            (meta("b_persist", TileKind.PERSIST), noop),
        )
        boundary = {}

        def after_send(snap):
            boundary.update(tokens=snap.tokens, prefix=snap.prefix_hash, ir=snap.ir)
            return None

        result = pipeline.run(make_ir(), ["a_obs", "b_persist"], reg,
                              after_send=after_send)
        self.assertEqual(boundary["tokens"], boundary["ir"].total_tokens)
        self.assertEqual(boundary["prefix"], result.prefix_before)  # 屏障前没破前缀
        self.assertEqual(result.tokens_after, result.tokens_before
                         + estimate_tokens("新增内容" * 20))

    def test_manual_session_drives_two_phases(self):
        calls: list[str] = []

        def effect(name):
            def inner(ir, ctx):
                calls.append(name)
                return ir
            return inner

        reg = build_registry(
            (meta("a_obs", TileKind.OBSERVE), effect("a_obs")),
            (meta("b_persist", TileKind.PERSIST), effect("b_persist")),
        )
        session = pipeline.start_run(make_ir(), ["a_obs", "b_persist"], reg)
        self.assertIsInstance(session.boundary(), pipeline.SendBoundary)
        session.run_phase_a()
        boundary = session.boundary()
        self.assertEqual(boundary.executed, ("a_obs",))
        self.assertEqual(calls, ["a_obs"])
        self.assertTrue(session.phase_a_done)
        self.assertFalse(session.phase_b_done)
        session.run_phase_b()
        result = session.finish()
        self.assertEqual(calls, ["a_obs", "b_persist"])
        self.assertTrue(session.phase_b_done)
        self.assertEqual(result.executed, ["a_obs", "b_persist"])


# ---------------------------------------------------------------- 前缀归因


class TestPrefixAttribution(unittest.TestCase):
    def test_points_to_the_breaking_tile(self):
        reg = build_registry(
            (meta("peak", TileKind.OBSERVE), append_unit("n1", "噪声")),
            (meta("shrink_sys", TileKind.FORM,
                  breaks_prefix_cache=True), rewrite_pinned("精简后的系统提示")),
            (meta("tail_note", TileKind.FORM), append_unit("n2", "尾注")),
        )
        result = pipeline.run(make_ir(), ["peak", "shrink_sys", "tail_note"], reg)
        self.assertEqual(result.executed, ["peak", "shrink_sys", "tail_note"])
        self.assertEqual(result.prefix_broken_by, "shrink_sys")
        self.assertNotEqual(result.prefix_before, result.prefix_after)
        self.assertFalse(result.prefix_preserved)
        self.assertEqual(result.warnings, [])  # 已声明，不该再告警

    def test_non_pinned_changes_do_not_break_prefix(self):
        def drop_first_unpinned(ir, ctx):
            target = next((u for u in ir.units if not u.pinned), None)
            return ir if target is None else ir.drop(lambda u: u.id == target.id)

        reg = build_registry(
            (meta("a_obs", TileKind.OBSERVE), append_unit("n1", "噪声")),
            (meta("b_decide", TileKind.DECIDE), drop_first_unpinned),
        )
        result = pipeline.run(make_ir(extra=[
            {"role": "user", "content": "一"},
            {"role": "user", "content": "二"},
        ]), ["a_obs", "b_decide"], reg)
        self.assertEqual(result.prefix_broken_by, "")
        self.assertTrue(result.prefix_preserved)
        self.assertEqual(result.warnings, [])

    def test_undeclared_break_warns(self):
        reg = build_registry(
            (meta("shrink_sys", TileKind.FORM), rewrite_pinned("悄悄地改了")))
        result = pipeline.run(make_ir(), ["shrink_sys"], reg)
        self.assertEqual(result.prefix_broken_by, "shrink_sys")
        self.assertTrue(any("未声明 breaks_prefix_cache" in w
                            for w in result.warnings), result.warnings)

    def test_first_breaker_wins(self):
        reg = build_registry(
            (meta("sys_a", TileKind.FORM, breaks_prefix_cache=True),
             rewrite_pinned("A")),
            (meta("sys_b", TileKind.FORM, breaks_prefix_cache=True),
             rewrite_pinned("B")),
        )
        result = pipeline.run(make_ir(), ["sys_b", "sys_a"], reg)
        self.assertEqual(result.executed, ["sys_a", "sys_b"])
        self.assertEqual(result.prefix_broken_by, "sys_a")

    def test_later_tiles_do_not_steal_attribution(self):
        reg = build_registry(
            (meta("sys_a", TileKind.FORM, breaks_prefix_cache=True),
             rewrite_pinned("A")),
            (meta("sys_b", TileKind.OBSERVE, breaks_prefix_cache=True),
             append_unit("n1", "噪声")),
        )
        result = pipeline.run(make_ir(), ["sys_a", "sys_b"], reg)
        self.assertEqual(result.prefix_broken_by, "sys_a")

    def test_restoring_tile_keeps_first_breaker(self):
        original = SYSTEM

        reg = build_registry(
            (meta("sys_a", TileKind.FORM, breaks_prefix_cache=True),
             rewrite_pinned("临时改写")),
            (meta("sys_b", TileKind.FORM, breaks_prefix_cache=True),
             rewrite_pinned(original)),
        )
        result = pipeline.run(make_ir(original), ["sys_a", "sys_b"], reg)
        self.assertEqual(result.executed, ["sys_a", "sys_b"])
        self.assertEqual(result.prefix_broken_by, "sys_a")
        self.assertTrue(result.prefix_preserved)  # 哈希回原值

    def test_phase_b_tile_can_break_prefix(self):
        reg = build_registry(
            (meta("a_obs", TileKind.OBSERVE), noop),
            (meta("b_persist", TileKind.PERSIST, breaks_prefix_cache=True),
             rewrite_pinned("落库时改了系统提示")),
        )
        result = pipeline.run(make_ir(), ["a_obs", "b_persist"], reg)
        self.assertEqual(result.prefix_broken_by, "b_persist")
        self.assertEqual(result.phase_b, ["b_persist"])


# ---------------------------------------------------------------- 韧性


class TestResilience(unittest.TestCase):
    def test_tile_exception_does_not_stop_pipeline(self):
        reg = build_registry(
            (meta("a_bad", TileKind.OBSERVE), boom),
            (meta("b_good", TileKind.FETCH), append_unit("n1", "还能跑")),
            (meta("c_good", TileKind.FORM), noop),
        )
        result = pipeline.run(make_ir(), ["a_bad", "b_good", "c_good"], reg)
        self.assertEqual(result.executed, ["b_good", "c_good"])
        self.assertIn("a_bad", result.errors)
        self.assertIn("RuntimeError", result.errors["a_bad"])
        self.assertIn("瓦片内部炸了", result.errors["a_bad"])
        self.assertIsNotNone(result.ir.unit("n1"))
        self.assertFalse(result.ok)

    def test_dependents_of_failed_tile_are_skipped_with_reason(self):
        reg = build_registry(
            (meta("a_bad", TileKind.OBSERVE), boom),
            (meta("b_dep", TileKind.FETCH, requires=("a_bad",)), noop),
            (meta("c_good", TileKind.FORM), noop),
        )
        result = pipeline.run(make_ir(), ["a_bad", "b_dep", "c_good"], reg)
        self.assertEqual(result.executed, ["c_good"])
        self.assertEqual([n for n, _ in result.skipped], ["b_dep"])
        self.assertIn("依赖未执行: a_bad", result.skipped[0][1])

    def test_non_contextir_return_is_an_error(self):
        reg = build_registry(
            (meta("a_weird", TileKind.OBSERVE), lambda ir, ctx: {"not": "ir"}),
            (meta("b_good", TileKind.FORM), append_unit("n1", "继续")),
        )
        result = pipeline.run(make_ir(), ["a_weird", "b_good"], reg)
        self.assertEqual(result.executed, ["b_good"])
        self.assertIn("ContextIR", result.errors["a_weird"])

    def test_pinned_order_violation_rolls_back(self):
        def reverse_units(ir, ctx):
            return ir.with_units(tuple(reversed(ir.units)))

        base = ContextIR(units=(
            unit("p1", "alpha", kind="system", pinned=True),
            unit("p2", "beta", kind="system", pinned=True),
            unit("u3", "你好"),
        ))
        reg = build_registry(
            (meta("a_good", TileKind.OBSERVE), append_unit("n1", "加一条")),
            (meta("z_rogue", TileKind.FORM), reverse_units),
        )
        result = pipeline.run(base, ["a_good", "z_rogue"], reg)
        self.assertEqual(result.executed, ["a_good"])
        self.assertIn("z_rogue", result.errors)
        self.assertIn("pinned", result.errors["z_rogue"])
        # 回滚：pinned 相对顺序未被破坏，好瓦片的效果还在
        self.assertEqual([u.id for u in result.ir.pinned_units()], ["p1", "p2"])
        self.assertIsNotNone(result.ir.unit("n1"))
        # 前缀未被破坏（回滚后哈希等于 a_good 之后的哈希）
        self.assertEqual(result.prefix_broken_by, "")

    def test_ir_validate_problems_are_reported(self):
        def dup_id(ir, ctx):
            return ir.append(unit("u1", "重复 id"))

        reg = build_registry((meta("a_obs", TileKind.OBSERVE), dup_id))
        result = pipeline.run(make_ir(), ["a_obs"], reg)
        self.assertTrue(any("重复 unit id" in p for p in result.problems),
                        result.problems)
        self.assertFalse(result.ok)

    def test_precondition_unmet_skips_tile(self):
        reg = build_registry(
            (meta("a_tools", TileKind.FETCH, preconditions=("ctx:tools",)),
             append_unit("n1", "读到工具")),
        )
        skipped = pipeline.run(make_ir(), ["a_tools"], reg)
        self.assertEqual(skipped.executed, [])
        self.assertIn("前提不满足", skipped.skipped[0][1])
        self.assertIn("ctx:tools 缺失", skipped.skipped[0][1])

        ran = pipeline.run(make_ir(), ["a_tools"], reg, {"tools": [{"name": "x"}]})
        self.assertEqual(ran.executed, ["a_tools"])
        self.assertEqual(ran.skipped, [])

    def test_precondition_unit_and_cap(self):
        reg = build_registry(
            (meta("a_unit", TileKind.FETCH, preconditions=("unit:memory",)), noop),
            (meta("b_cap", TileKind.FETCH,
                  preconditions=("cap:local_model",)), noop),
        )
        ir = make_ir()
        result = pipeline.run(ir, ["a_unit", "b_cap"], reg)
        self.assertEqual(result.executed, [])
        self.assertEqual(len(result.skipped), 2)

        ir_mem = ir.append(unit("m1", "记忆片段", kind="memory"))
        result = pipeline.run(ir_mem, ["a_unit", "b_cap"], reg,
                              {"capabilities": {"local_model": True}})
        self.assertEqual(result.executed, ["a_unit", "b_cap"])

    def test_run_accepts_meta_objects(self):
        m = meta("a_obs", TileKind.OBSERVE)
        reg = build_registry((m, append_unit("n1", "x")))
        result = pipeline.run(make_ir(), [m], reg)
        self.assertEqual(result.executed, ["a_obs"])

class TestPinnedInvariant(unittest.TestCase):
    def setUp(self):
        self.base = ContextIR(units=(
            unit("p1", "alpha", kind="system", pinned=True),
            unit("p2", "beta", kind="system", pinned=True),
            unit("u3", "你好"),
        ))

    def test_relative_order_preserved_by_well_behaved_tiles(self):
        reg = build_registry(
            (meta("a_obs", TileKind.OBSERVE), append_unit("n1", "加一条")),
            (meta("b_form", TileKind.FORM, breaks_prefix_cache=True),
             rewrite_pinned("改写后的 alpha")),
        )
        result = pipeline.run(self.base, ["a_obs", "b_form"], reg)
        self.assertEqual([u.id for u in result.ir.pinned_units()], ["p1", "p2"])
        # 内容变了 → 归因到 b_form；顺序没变 → 不算违反不变量
        self.assertEqual(result.prefix_broken_by, "b_form")
        self.assertEqual(result.errors, {})

    def test_layout_change_only_moves_unpinned_units(self):
        def move_tail(ir, ctx):
            pinned = [u for u in ir.units if u.pinned]
            rest = [u for u in ir.units if not u.pinned]
            return ir.with_units(pinned + list(reversed(rest)))

        reg = build_registry((meta("a_obs", TileKind.OBSERVE), move_tail))
        result = pipeline.run(self.base, ["a_obs"], reg)
        self.assertEqual(result.executed, ["a_obs"])
        self.assertEqual([u.id for u in result.ir.pinned_units()], ["p1", "p2"])
        self.assertTrue(result.prefix_preserved)


class TestMisc(unittest.TestCase):
    def test_caller_ctx_not_mutated(self):
        reg = build_registry(
            (meta("a_obs", TileKind.OBSERVE), noop),
            (meta("b_persist", TileKind.PERSIST), noop),
        )
        ctx = {"turn": 1}
        pipeline.run(make_ir(), ["a_obs", "b_persist"], reg, ctx,
                     after_send=lambda boundary: {"response": "x"})
        self.assertEqual(ctx, {"turn": 1})

    def test_finish_is_idempotent(self):
        reg = build_registry((meta("a_obs", TileKind.OBSERVE), noop))
        session = pipeline.start_run(make_ir(), ["a_obs"], reg)
        session.run_phase_a()
        session.run_phase_b()
        first = session.finish()
        second = session.finish()
        self.assertIs(first, second)
        self.assertEqual(first.executed, ["a_obs"])

    def test_boundary_snapshot_before_any_phase(self):
        reg = build_registry((meta("a_obs", TileKind.OBSERVE), noop))
        ir = make_ir()
        boundary = pipeline.start_run(ir, ["a_obs"], reg).boundary()
        self.assertIs(boundary.ir, ir)
        self.assertEqual(boundary.executed, ())
        self.assertEqual(boundary.tokens, ir.total_tokens)
        self.assertEqual(boundary.prefix_hash, ir.prefix_hash())


if __name__ == "__main__":
    unittest.main()
