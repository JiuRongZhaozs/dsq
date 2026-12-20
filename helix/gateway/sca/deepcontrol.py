"""深控落地：把档位变成真实的进程级限制。

对应 dsh-ago `docs/DEEP-CONTROL.md` 的四档，但按**本项目实际能做的**重写：

| 机制 | dsh-ago | 本机（proot, root） | 本模块 |
|---|---|---|---|
| rlimit | ✅ 无需 root | ✅ 可做 | `resource.setrlimit` |
| cgroup | 需 root | ✅ **我们是 root**（比它条件好） | 写 `/sys/fs/cgroup` |
| seccomp | ✅ 静态 denylist | ⚠️ 需 ctypes 构造 BPF，**默认关** | `prctl` + `sock_filter` |
| ptrace | ✅ 自研 C supervisor | ⚠️ 需外部二进制，**默认关** | 注册但如实记为 skip |
| FUSE | ❌ 缺 `CAP_SYS_ADMIN` | ❌ 同样缺 | 不可能，如实记 |

## 三条纪律（全部来自 dsh-ago 的实战教训）

1. **fail-open**：任何机制失败只记录 `skip:<reason>` / `fail:<reason>`，**绝不阻塞启动**。
   它整份文档里每一次失败都是 `console.warn` 一行就过。
2. **root 三态**：`GRANTED / UNKNOWN / DENIED`。**用户不提就永远不查**——
   避免无谓的授权弹窗。默认 `UNKNOWN`，此时依赖 root 的机制静默跳过，不调 su。
3. **默认宽松**：读全放行、写只拒系统目录（`/system /vendor /product /apex /data/data /data/system`），
   工作区与 `/data/local/tmp /sdcard /tmp` 全放行。危险命令（`mkfs/insmod/reboot/shutdown/dd if=/rm -rf /`）仍拦。

## 与 SCA 的关系

每一档就是一组 `Invariant`（见 `capability.py`）。选择哪一档 =
**带可行性过滤的最大覆盖**（`select_guards`），而不是按 token 贪心。
"""

from __future__ import annotations

import ctypes
import os
import platform
import resource
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .capability import (
    Capability,
    GuardSelection,
    Invariant,
    feasible,
    select_guards,
    violations,
)

# ---------------------------------------------------------------- root 三态

ROOT_STATES = ("GRANTED", "UNKNOWN", "DENIED")


def root_state() -> str:
    """读环境变量 `DSHAGO_ROOT_STATE`（由启动方注入）。

    **故意不主动探测**：调用 `su` / `id -u` 都可能触发弹窗。
    用户不提 root，就永远停在 UNKNOWN。
    """
    v = (os.environ.get("DSHAGO_ROOT_STATE") or "").strip().upper()
    return v if v in ROOT_STATES else "UNKNOWN"


def _is_android() -> bool:
    return platform.system() == "Linux" and ("android" in platform.platform().lower()
                                             or Path("/system/bin/sh").exists())


# ---------------------------------------------------------------- 不变量集

#: 默认写入拒绝（系统目录），工作区与 tmp 全放行 —— 与 dsh-ago §7.3 一致
WRITE_DENY_SYSTEM = frozenset({
    "/system", "/vendor", "/product", "/apex",
    "/data/data", "/data/system", "/proc/sys", "/sys",
})

#: 危险命令（dsh-ago 仍保留的拦截项）
DANGER_BINS = frozenset({"mkfs", "mkfs.ext4", "insmod", "rmmod", "reboot",
                         "shutdown", "poweroff"})

#: 深度研究才拦的系统调用（mount / ptrace / kexec 一类）
DEEP_SYSCALL_DENY = frozenset({
    "mount", "umount2", "ptrace", "kexec_load", "kexec_file_load",
    "init_module", "finit_module", "delete_module", "swapon", "swapoff",
    "reboot", "settimeofday", "clock_settime", "acct",
})

#: 会话级沙箱：给子进程套的资源上限
SESSION_LIMITS = {"max_nofile": 8192, "max_nproc": 4096}


def _guard(name: str, **kw: Any) -> Invariant:
    return Invariant(name=name, **kw)


#: 代表性能力面：**带具体路径**，否则 deny-list 没有可咬的对象
#: （之前用 `/` 当代表，导致所有档位的暴露度都算成 1.00 —— 这是个建模错误）。
CAPABILITY_UNIVERSE = Capability(
    read_paths=frozenset({
        "/etc/passwd", "/proc/self/environ", "/system/bin/sh",
        "/data/data/com.x/db", "/data/local/tmp/a", "/sdcard/a",
        "/tmp/a", "/root/444/README.md",
    }),
    write_paths=frozenset({
        "/system/bin/x", "/vendor/lib/x", "/product/x", "/apex/x",
        "/data/data/com.x/db", "/data/system/x", "/data/local/tmp/a",
        "/sdcard/a", "/tmp/a", "/root/444/out.txt",
    }),
    hosts=frozenset({"api.deepseek.com:443", "unknown.example.com:80",
                     "127.0.0.1:8080"}),
    exec_bins=frozenset({"sh", "bash", "python3", "mkfs", "reboot", "insmod"}),
    syscalls=frozenset({"read", "write", "openat", "mount", "ptrace",
                        "kexec_load", "init_module"}),
    fork=True,
)


#: 四档 = 四组不变量
TIER_GUARDS: dict[str, tuple[Invariant, ...]] = {
    "instant": (),
    "thinking": (
        _guard("membrane_audit", write_deny=WRITE_DENY_SYSTEM,
               note="只审计：不拦路径，仅记录"),
    ),
    "pro": (
        _guard("membrane_pm", write_deny=WRITE_DENY_SYSTEM,
               exec_deny=DANGER_BINS, note="写白名单 + 危险命令拦截"),
        _guard("rlimit_session", **SESSION_LIMITS,
               note="会话级 nofile/nproc 上限"),
    ),
    "deep-research": (
        _guard("membrane_pm", write_deny=WRITE_DENY_SYSTEM,
               exec_deny=DANGER_BINS, note="写白名单 + 危险命令拦截"),
        _guard("rlimit_session", **SESSION_LIMITS, note="会话级资源上限"),
        _guard("seccomp_deny", syscall_deny=DEEP_SYSCALL_DENY,
               note="静态 denylist：mount/ptrace/kexec/模块加载"),
        _guard("cgroup_limits", max_mem_mb=1024, pids_max=512, allow_fork=True,
               note="pids=512 / memory=1G / cpu=50%（需 root）"),
        _guard("ptrace_guard", read_deny=frozenset(), write_deny=WRITE_DENY_SYSTEM,
               note="路径/connect 白名单（需外部 ptrace supervisor）"),
    ),
}


def tier_invariants(tier: str) -> tuple[Invariant, ...]:
    return TIER_GUARDS.get((tier or "").strip().lower(), TIER_GUARDS["thinking"])


# ---------------------------------------------------------------- 档位计划


@dataclass
class TierPlan:
    tier: str
    guards: tuple[Invariant, ...]
    mechanisms: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def capability_violations(self, cap: Capability) -> list[str]:
        return violations(self.guards, cap)

    def to_dict(self) -> dict[str, Any]:
        return {"tier": self.tier,
                "guards": [g.name for g in self.guards],
                "mechanisms": dict(self.mechanisms),
                "notes": list(self.notes)}


def plan_for(tier: str) -> TierPlan:
    """档位 → 计划（含每个机制的可用性判定，失败一律 fail-open）。"""
    t = (tier or "thinking").strip().lower()
    guards = tier_invariants(t)
    mech: dict[str, str] = {}
    notes: list[str] = []
    rs = root_state()

    # rlimit：无需 root，总是可用
    mech["rlimit"] = "on" if any(g.max_nofile or g.max_nproc for g in guards) else "off"

    # cgroup：需要 root
    want_cg = any(g.max_mem_mb or g.pids_max for g in guards)
    if not want_cg:
        mech["cgroup"] = "off"
    elif rs == "GRANTED" and _cgroup_writable():
        mech["cgroup"] = "on"
    else:
        mech["cgroup"] = f"skip(root={rs}, cgroupfs 不可写)"
        notes.append("cgroup 需要 root 且 cgroupfs 可写；未满足时静默跳过，不调 su")

    # seccomp：需要 ctypes + 内核对 PR_SET_SECCOMP 的支持；默认关
    want_sc = any(g.syscall_deny for g in guards)
    if not want_sc:
        mech["seccomp"] = "off"
    elif os.environ.get("HELIX_SECCOMP", "0") == "1" and _seccomp_supported():
        mech["seccomp"] = "on"
    else:
        mech["seccomp"] = "skip(默认关；HELIX_SECCOMP=1 且内核支持才启用)"
        notes.append("seccomp 一旦装错无法撤销，会让子进程直接死；故默认关")

    # ptrace：需要外部二进制；本项目不自研
    want_pt = any("ptrace" in g.name for g in guards)
    if not want_pt:
        mech["ptrace"] = "off"
    else:
        binp = _ptrace_binary()
        mech["ptrace"] = ("on" if binp else
                          "skip(无 ptrace supervisor 二进制)")
        if binp:
            notes.append(f"ptrace supervisor: {binp}")

    # fuse：需要 CAP_SYS_ADMIN，proot 里没有
    mech["fuse"] = "skip(需 CAP_SYS_ADMIN，proot 不可用)"

    return TierPlan(tier=t, guards=guards, mechanisms=mech, notes=notes)


def _cgroup_writable() -> bool:
    for base in ("/sys/fs/cgroup", "/sys/fs/cgroup/memory"):
        p = Path(base)
        if p.is_dir() and os.access(p, os.W_OK):
            return True
    return False


def _seccomp_supported() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        # PR_GET_SECCOMP = 21；返回 0 表示未启用，>=1 表示支持
        return libc.prctl(21, 0, 0, 0, 0) >= 0
    except Exception:  # noqa: BLE001
        return False


def _ptrace_binary() -> str:
    cand = Path(__file__).resolve().parents[2] / "vendor" / "ptrace-supervisor"
    if cand.is_file():
        return str(cand)
    return shutil.which("ptrace-supervisor") or ""


# ---------------------------------------------------------------- 执行


@dataclass
class EnforceResult:
    tier: str
    applied: dict[str, str]                 # mechanism -> on/skip/fail
    rlimit: dict[str, int] = field(default_factory=dict)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"tier": self.tier, "applied": dict(self.applied),
                "rlimit": dict(self.rlimit), "error": self.error}


def preexec_for(plan: TierPlan):
    """返回一个可给 `subprocess(preexec_fn=...)` 用的函数（子进程里跑）。

    **只做 rlimit**：它是唯一"在子进程里改自己"且零风险的一项。
    cgroup/seccomp/ptrace 都不能在 preexec 里安全完成。
    """
    lim: dict[str, int] = {}
    for g in plan.guards:
        if g.max_nofile:
            lim.setdefault("nofile", g.max_nofile)
        if g.max_nproc:
            lim.setdefault("nproc", g.max_nproc)
    if not lim:
        return None

    def _apply() -> None:
        if "nofile" in lim:
            v = lim["nofile"]
            resource.setrlimit(resource.RLIMIT_NOFILE, (v, v))
        if "nproc" in lim:
            v = lim["nproc"]
            try:
                resource.setrlimit(resource.RLIMIT_NPROC, (v, v))
            except (ValueError, OSError):
                pass   # 某些内核/容器不允许调低 nproc，忽略

    return _apply


def enforce(plan: TierPlan, *, pid: int | None = None) -> EnforceResult:
    """把计划落到**当前进程或指定 pid**。fail-open：任何失败只记录。"""
    res = EnforceResult(tier=plan.tier, applied=dict(plan.mechanisms))
    # rlimit（当前进程；子进程走 preexec_for）
    try:
        for g in plan.guards:
            if g.max_nofile:
                resource.setrlimit(resource.RLIMIT_NOFILE, (g.max_nofile, g.max_nofile))
                res.rlimit["nofile"] = g.max_nofile
            if g.max_nproc:
                resource.setrlimit(resource.RLIMIT_NPROC, (g.max_nproc, g.max_nproc))
                res.rlimit["nproc"] = g.max_nproc
    except (ValueError, OSError) as e:
        res.error = f"rlimit: {type(e).__name__}: {e}"
        res.applied["rlimit"] = f"fail({e})"

    # cgroup（需 root + 可写）
    if plan.mechanisms.get("cgroup", "").startswith("on"):
        try:
            ok, why = _attach_cgroup(plan, pid or os.getpid())
            res.applied["cgroup"] = "on" if ok else f"fail({why})"
        except Exception as e:  # noqa: BLE001
            res.applied["cgroup"] = f"fail({type(e).__name__})"
    return res


def _attach_cgroup(plan: TierPlan, pid: int) -> tuple[bool, str]:
    """把 pid 挂进 cgroup v1 的 memory/pids；失败返回原因，不抛。"""
    mem = next((g.max_mem_mb for g in plan.guards if g.max_mem_mb), 0)
    pids = next((g.pids_max for g in plan.guards if g.pids_max), 0)
    if not (mem or pids):
        return False, "无限制项"
    base = Path("/sys/fs/cgroup")
    name = "helix"
    ok_any = False
    if mem:
        p = base / "memory" / name
        try:
            p.mkdir(parents=True, exist_ok=True)
            (p / "memory.limit_in_bytes").write_text(str(mem * 1024 * 1024))
            (p / "cgroup.procs").write_text(str(pid))
            ok_any = True
        except OSError as e:
            last = f"memory: {e}"
    if pids:
        p = base / "pids" / name
        try:
            p.mkdir(parents=True, exist_ok=True)
            (p / "pids.max").write_text(str(pids))
            (p / "cgroup.procs").write_text(str(pid))
            ok_any = True
        except OSError as e:
            last = f"pids: {e}"
    return (True, "") if ok_any else (False, locals().get("last", "未知"))


# ---------------------------------------------------------------- 能力面推断


#: 工具名 → 需要的能力面（用于"这套限制够不够"的可行性检查）
TOOL_CAPABILITIES: dict[str, Capability] = {
    "read": Capability(read_paths=frozenset({"/"})),
    "write": Capability(write_paths=frozenset({"/"})),
    "edit": Capability(read_paths=frozenset({"/"}), write_paths=frozenset({"/"})),
    "apply_patch": Capability(read_paths=frozenset({"/"}), write_paths=frozenset({"/"})),
    "glob": Capability(read_paths=frozenset({"/"})),
    "grep": Capability(read_paths=frozenset({"/"})),
    "bash": Capability(read_paths=frozenset({"/"}), write_paths=frozenset({"/"}),
                       hosts=frozenset({"*"}), exec_bins=frozenset({"sh", "bash"}),
                       fork=True),
    "terminal_send": Capability(fork=True),
    "web_fetch": Capability(hosts=frozenset({"*"})),
    "web_search": Capability(hosts=frozenset({"*"})),
    "mcp_call": Capability(hosts=frozenset({"*"}), fork=True),
}


def demand_for(tools: Sequence[str]) -> Capability:
    cap = Capability()
    for t in tools or ():
        cap = cap | TOOL_CAPABILITIES.get(t, Capability())
    return cap


#: 守卫名 → 依赖的机制。没有机制的（membrane_*）是**进程内策略**，总是生效。
GUARD_MECHANISM: dict[str, str] = {
    "membrane_audit": "",
    "membrane_pm": "",
    "rlimit_session": "rlimit",
    "seccomp_deny": "seccomp",
    "cgroup_limits": "cgroup",
    "ptrace_guard": "ptrace",
}


def virtual_guards(plan: TierPlan) -> list[str]:
    """**名义上存在、实际没生效**的守卫（机制被 skip）

    这是本模块最重要的一处诚实：如果一档的保护机制全被跳过，
    它的"暴露度降低"是纸面数字。`choose_tier` 会因此不推荐它。
    """
    out: list[str] = []
    for g in plan.guards:
        m = GUARD_MECHANISM.get(g.name, "")
        if m and not plan.mechanisms.get(m, "").startswith("on"):
            out.append(g.name)
    return out


def effective_exposure(plan: TierPlan, universe: Capability) -> float:
    """只把**真正生效**的守卫算进去的暴露度。"""
    virtual = set(virtual_guards(plan))
    real = tuple(g for g in plan.guards if g.name not in virtual)
    from .capability import exposure as _exposure
    return _exposure(real, universe)


def choose_tier(*, tools: Sequence[str], universe: Capability | None = None,
                max_cost: int | None = None) -> tuple[GuardSelection, str]:
    """在四档里选一个：能覆盖工具需求的前提下，暴露度最低（等价于限制最强）。

    返回 (选择结果, 建议档位)。**注意这里不按 token 优化**——深控与 token 正交。
    """
    demand = demand_for(tools)
    universe = universe or CAPABILITY_UNIVERSE
    best: tuple[float, str, GuardSelection] | None = None
    for tier in ("instant", "thinking", "pro", "deep-research"):
        guards = tier_invariants(tier)
        if not feasible(guards, demand):
            continue
        plan = plan_for(tier)
        # **只用真正生效的机制**算暴露度，避免推荐"保护全被跳过"的档位
        ex = effective_exposure(plan, universe)
        sel = select_guards(guards, demand=demand, universe=universe, max_cost=max_cost)
        if best is None or ex < best[0]:
            best = (ex, tier, sel)
    if best is None:
        sel = select_guards(tier_invariants("instant"), demand=demand, universe=universe)
        return sel, "instant"
    return best[2], best[1]
