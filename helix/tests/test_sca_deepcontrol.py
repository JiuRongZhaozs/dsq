"""能力面 + 不变量 + 深控落地测试。

核心验收点：
  1. **不变量语义**：allow-list 与 deny-list，deny 优先；host 通配；exec 危险命令拦截。
  2. **可行性**：任何一条不变量禁掉工具必需项 → 整套不可行。
  3. **暴露度**：必须**有梯度**（不能因为世界太抽象而恒为 1.0）。
  4. **名义 vs 生效**：机制被 skip 的守卫是"虚拟守卫"，`effective_exposure` 不算它们。
     **这是本模块最重要的诚实**——推荐一个保护全被跳过的档位是自欺。
  5. **fail-open**：任何机制失败只记录，不抛异常、不阻塞。
"""

from __future__ import annotations

import unittest

from helix.gateway.sca.capability import (
    Capability,
    Invariant,
    feasible,
    exposure,
    select_guards,
    violations,
)
from helix.gateway.sca import deepcontrol as dc


class TestCapability(unittest.TestCase):
    def test_union(self):
        a = Capability(read_paths=frozenset({"/a"}), fork=False)
        b = Capability(read_paths=frozenset({"/b"}), fork=True)
        u = a | b
        self.assertEqual(u.read_paths, frozenset({"/a", "/b"}))
        self.assertTrue(u.fork)

    def test_items_flatten(self):
        c = Capability(read_paths=frozenset({"/a"}), hosts=frozenset({"h:1"}),
                       fork=True)
        items = c.items()
        self.assertIn(("read", "/a"), items)
        self.assertIn(("host", "h:1"), items)
        self.assertIn(("fork", "*"), items)

    def test_empty_safe(self):
        self.assertEqual(Capability().items(), [])


class TestInvariant(unittest.TestCase):
    def test_write_deny_prefix(self):
        inv = Invariant("pm", write_deny=frozenset({"/system"}))
        self.assertTrue(inv.forbids("write", "/system/bin/x"))
        self.assertFalse(inv.forbids("write", "/data/local/tmp/x"))

    def test_write_allow_list(self):
        inv = Invariant("pm", write_allow=frozenset({"/tmp"}))
        self.assertFalse(inv.forbids("write", "/tmp/a"))
        self.assertTrue(inv.forbids("write", "/sdcard/a"))

    def test_deny_wins_over_allow(self):
        inv = Invariant("pm", write_allow=frozenset({"/data"}),
                        write_deny=frozenset({"/data/data"}))
        self.assertTrue(inv.forbids("write", "/data/data/x"))
        self.assertFalse(inv.forbids("write", "/data/local/tmp/x"))

    def test_host_wildcard(self):
        inv = Invariant("pm", host_allow=frozenset({"127.0.0.1:*"}))
        self.assertFalse(inv.forbids("host", "127.0.0.1:8080"))
        self.assertTrue(inv.forbids("host", "api.deepseek.com:443"))

    def test_empty_allow_means_unrestricted(self):
        inv = Invariant("noop")
        for dim, val in (("read", "/etc/passwd"), ("write", "/system/x"),
                         ("host", "any:1"), ("exec", "sh"), ("syscall", "mount")):
            self.assertFalse(inv.forbids(dim, val), f"{dim} 空 allow 应不限制")

    def test_exec_deny(self):
        inv = Invariant("pm", exec_deny=frozenset({"mkfs", "reboot"}))
        self.assertTrue(inv.forbids("exec", "mkfs"))
        self.assertFalse(inv.forbids("exec", "sh"))

    def test_syscall_deny(self):
        inv = Invariant("sc", syscall_deny=frozenset({"mount"}))
        self.assertTrue(inv.forbids("syscall", "mount"))
        self.assertFalse(inv.forbids("syscall", "read"))

    def test_fork(self):
        self.assertTrue(Invariant("x", allow_fork=False).forbids("fork", "*"))
        self.assertFalse(Invariant("x").forbids("fork", "*"))


class TestFeasibility(unittest.TestCase):
    def test_violations_reported(self):
        demand = Capability(write_paths=frozenset({"/system/bin/x"}))
        inv = Invariant("pm", write_deny=frozenset({"/system"}))
        self.assertEqual(len(violations([inv], demand)), 1)
        self.assertFalse(feasible([inv], demand))

    def test_feasible_when_nothing_required_forbidden(self):
        demand = Capability(write_paths=frozenset({"/tmp/a"}))
        inv = Invariant("pm", write_deny=frozenset({"/system"}))
        self.assertTrue(feasible([inv], demand))


class TestExposure(unittest.TestCase):
    def test_graded_not_constant(self):
        """暴露度必须有梯度——之前用 `/` 当世界代表，导致恒为 1.0。"""
        uni = dc.CAPABILITY_UNIVERSE
        vals = [exposure(dc.tier_invariants(t), uni)
                for t in ("instant", "thinking", "pro", "deep-research")]
        self.assertEqual(vals[0], 1.0)
        self.assertLess(vals[1], vals[0])
        self.assertLessEqual(vals[2], vals[1])
        self.assertLessEqual(vals[3], vals[2])
        self.assertGreater(len(set(vals)), 1, "暴露度不能是常数")

    def test_empty_universe(self):
        self.assertEqual(exposure([Invariant("x")], Capability()), 0.0)


class TestSelectGuards(unittest.TestCase):
    def test_skips_infeasible(self):
        demand = Capability(write_paths=frozenset({"/system/x"}))
        guards = [Invariant("bad", write_deny=frozenset({"/system"})),
                  Invariant("ok", write_deny=frozenset({"/data/system"}))]
        sel = select_guards(guards, demand=demand, universe=dc.CAPABILITY_UNIVERSE)
        self.assertNotIn("bad", sel.names)
        self.assertIn("bad", [n for n, _ in sel.infeasible])

    def test_reduction_positive(self):
        demand = Capability(read_paths=frozenset({"/system/bin/sh"}))
        guards = [Invariant("pm", write_deny=dc.WRITE_DENY_SYSTEM,
                            exec_deny=dc.DANGER_BINS)]
        sel = select_guards(guards, demand=demand,
                            universe=dc.CAPABILITY_UNIVERSE)
        self.assertGreater(sel.reduction, 0.0)

    def test_budget_zero_selects_none(self):
        sel = select_guards([Invariant("a", write_deny=frozenset({"/system"}))],
                            demand=Capability(),
                            universe=dc.CAPABILITY_UNIVERSE, max_cost=0)
        self.assertEqual(sel.names, [])

    def test_reasons_cover_every_guard(self):
        guards = [Invariant("a", write_deny=frozenset({"/system"})),
                  Invariant("b", exec_deny=frozenset({"mkfs"}))]
        sel = select_guards(guards, demand=Capability(), universe=dc.CAPABILITY_UNIVERSE)
        names = {n for n, _ in sel.reasons}
        self.assertEqual(names, {"a", "b"}, "每条守卫都要有理由")


class TestDeepControl(unittest.TestCase):
    def test_four_tiers(self):
        for t in ("instant", "thinking", "pro", "deep-research"):
            p = dc.plan_for(t)
            self.assertEqual(p.tier, t)
            for m in ("rlimit", "cgroup", "seccomp", "ptrace", "fuse"):
                self.assertIn(m, p.mechanisms)

    def test_root_state_defaults_unknown(self):
        import os
        old = os.environ.pop("DSHAGO_ROOT_STATE", None)
        try:
            self.assertEqual(dc.root_state(), "UNKNOWN")
            os.environ["DSHAGO_ROOT_STATE"] = "GRANTED"
            self.assertEqual(dc.root_state(), "GRANTED")
        finally:
            os.environ.pop("DSHAGO_ROOT_STATE", None)
            if old is not None:
                os.environ["DSHAGO_ROOT_STATE"] = old

    def test_fuse_always_skip(self):
        for t in ("instant", "pro", "deep-research"):
            self.assertTrue(dc.plan_for(t).mechanisms["fuse"].startswith("skip"))

    def test_deep_guards_are_virtual_without_mechanisms(self):
        """本机无 root/无 ptrace 二进制/seccomp 默认关 → deep 的额外守卫是虚拟的。"""
        p = dc.plan_for("deep-research")
        v = dc.virtual_guards(p)
        self.assertIn("seccomp_deny", v)
        self.assertIn("cgroup_limits", v)
        self.assertIn("ptrace_guard", v)

    def test_effective_exposure_not_better_than_pro(self):
        uni = dc.CAPABILITY_UNIVERSE
        deep = dc.effective_exposure(dc.plan_for("deep-research"), uni)
        pro = dc.effective_exposure(dc.plan_for("pro"), uni)
        self.assertGreaterEqual(deep, pro - 1e-9,
                                "deep 的生效保护不该优于 pro（机制全 skip）")

    def test_choose_tier_not_deep_on_this_device(self):
        """保护全被跳过时不能推荐 deep —— 那是安全剧场。"""
        _, tier = dc.choose_tier(tools=["read", "grep"])
        self.assertNotEqual(tier, "deep-research")
        self.assertEqual(tier, "pro")

    def test_preexec_none_without_limits(self):
        self.assertIsNone(dc.preexec_for(dc.plan_for("instant")))

    def test_preexec_callable_with_limits(self):
        fn = dc.preexec_for(dc.plan_for("pro"))
        self.assertTrue(callable(fn))

    def test_enforce_fail_open(self):
        res = dc.enforce(dc.plan_for("deep-research"))
        self.assertIsInstance(res.applied, dict)
        self.assertIn("rlimit", res.applied)

    def test_demand_for_tools(self):
        cap = dc.demand_for(["web_fetch"])
        self.assertIn(("host", "*"), cap.items())
        self.assertEqual(dc.demand_for([]).items(), [])

    def test_unknown_tier_falls_back(self):
        self.assertEqual(len(dc.tier_invariants("不存在的档位")),
                         len(dc.tier_invariants("thinking")))


if __name__ == "__main__":
    unittest.main()
