"""能力面与不变量：进程级限制的代数模型。

这是"深度控制"（dsh-ago `docs/DEEP-CONTROL.md`）在 HELIX-SCA 里的**类型化落点**。

## 为什么单独一层，不塞进 `Cost`

`Cost` 的四维（tokens / local_ms / cloud_calls / risk）都是"**消耗**"，越小越好，
由**贪心**在预算内优化。而能力暴露度是"**约束**"：

    σ_tier(Capability(tools)) ⊆ Capability_allowed

这是**子集关系**，不是数值优化。而且它的算法也不同：不是贪心选收益，
是**最大覆盖**（在可行域内尽量多砍）。硬塞进 `Cost` 会让两种算法互相污染。

## 语义

* `Capability`：一个工具/计划**能触及的世界**（可读路径、可写路径、可连 host、
  可执行 bin、可用的系统调用、能否 fork）。
* `Invariant`：一条**限制**，语义是"**允许集合**"（allow-list），外加资源上限。
* 组合是**交集**：选了多条不变量，允许集合收窄。
* 因此**约束是"需求 ⊆ 允许"**：任何一条不变量若禁掉了工具必需的某项，该组合不可行。

## 选择问题（这是与 `compose.py` 不同的算法）

```
maximize   exposure_reduction(S)               砍掉多少能力面
s.t.       demand ⊆ ∩_{i∈S} allow_i            绝不禁掉必需项（可行性过滤）
           Σ cost_i ≤ 预算
```

这是**带可行性过滤的预算最大覆盖**：贪心给 `(1−1/e)/2`。
**注意它和 `compose.py` 的 token 贪心是两条独立路径** —— 一个优化开销，一个收窄能力。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Sequence

# ---------------------------------------------------------------- 能力面


@dataclass(frozen=True)
class Capability:
    """一个工具/计划需要的（或环境提供的）能力面。

    路径用**前缀**语义：`/data/` 允许 `/data/x/y`。
    host 用 `host:port`，`*` 表示任意端口。
    """

    read_paths: frozenset[str] = frozenset()
    write_paths: frozenset[str] = frozenset()
    hosts: frozenset[str] = frozenset()
    exec_bins: frozenset[str] = frozenset()
    syscalls: frozenset[str] = frozenset()
    fork: bool = False

    def __or__(self, o: "Capability") -> "Capability":
        return Capability(
            read_paths=self.read_paths | o.read_paths,
            write_paths=self.write_paths | o.write_paths,
            hosts=self.hosts | o.hosts,
            exec_bins=self.exec_bins | o.exec_bins,
            syscalls=self.syscalls | o.syscalls,
            fork=self.fork or o.fork,
        )

    def items(self) -> list[tuple[str, str]]:
        """摊平成 (维度, 值) 列表，供集合运算与报告用。"""
        out: list[tuple[str, str]] = []
        out += [("read", p) for p in sorted(self.read_paths)]
        out += [("write", p) for p in sorted(self.write_paths)]
        out += [("host", h) for h in sorted(self.hosts)]
        out += [("exec", b) for b in sorted(self.exec_bins)]
        out += [("syscall", s) for s in sorted(self.syscalls)]
        if self.fork:
            out.append(("fork", "*"))
        return out

    def to_dict(self) -> dict[str, list[str]]:
        return {"read": sorted(self.read_paths), "write": sorted(self.write_paths),
                "hosts": sorted(self.hosts), "exec": sorted(self.exec_bins),
                "syscalls": sorted(self.syscalls),
                "fork": ["*"] if self.fork else []}


#: 空能力面（什么都不需要）
EMPTY = Capability()


# ---------------------------------------------------------------- 不变量（限制）


@dataclass(frozen=True)
class Invariant:
    """一条限制。语义是**允许集合** + 资源上限。

    空白集合表示"该维度不限制"（而不是"什么都不允许"）——这是刻意的：
    手机上的默认策略是**宽松默认**（dsh-ago §7.3：读全放行、写只拒几个系统目录），
    用"不限制"来表达默认，比列出所有允许项更实际。
    """

    name: str
    #: 允许的路径前缀（空 = 不限制）
    read_allow: frozenset[str] = frozenset()
    write_allow: frozenset[str] = frozenset()
    #: 允许的 host（空 = 不限制）
    host_allow: frozenset[str] = frozenset()
    #: 允许执行的 bin（空 = 不限制）
    exec_allow: frozenset[str] = frozenset()
    #: 明确拒绝的路径前缀（黑名单优先于白名单）
    read_deny: frozenset[str] = frozenset()
    write_deny: frozenset[str] = frozenset()
    #: 明确拒绝的可执行文件（危险命令：mkfs/reboot 一类）
    exec_deny: frozenset[str] = frozenset()
    #: 拒绝的系统调用
    syscall_deny: frozenset[str] = frozenset()
    #: 资源上限（0 / None = 不限）
    max_nofile: int = 0
    max_nproc: int = 0
    max_mem_mb: int = 0
    pids_max: int = 0
    allow_fork: bool = True
    #: 收窄的能力面（用于"暴露度"计算）：这条不变量能覆盖多少能力项
    covers_items: frozenset[tuple[str, str]] = frozenset()
    note: str = ""

    # -- 判断 ----------------------------------------------------------
    def forbids(self, dim: str, value: str) -> bool:
        """这条不变量是否**禁止**某个能力项。"""
        if dim == "read":
            if any(value.startswith(d) for d in self.read_deny):
                return True
            if self.read_allow and not any(value.startswith(a) for a in self.read_allow):
                return True
            return False
        if dim == "write":
            if any(value.startswith(d) for d in self.write_deny):
                return True
            if self.write_allow and not any(value.startswith(a) for a in self.write_allow):
                return True
            return False
        if dim == "host":
            if not self.host_allow:
                return False
            return not any(_host_match(value, a) for a in self.host_allow)
        if dim == "exec":
            if value in self.exec_deny:
                return True
            if not self.exec_allow:
                return False
            return value not in self.exec_allow
        if dim == "syscall":
            return value in self.syscall_deny
        if dim == "fork":
            return not self.allow_fork
        return False

    def violations(self, cap: Capability) -> list[str]:
        """把这条不变量作用到能力面上，返回被禁掉的项（"读:/etc" 这种）。"""
        bad: list[str] = []
        for dim, value in cap.items():
            if self.forbids(dim, value):
                bad.append(f"{dim}:{value}")
        return bad

    def to_dict(self) -> dict[str, object]:
        return {"name": self.name,
                "read_allow": sorted(self.read_allow),
                "write_allow": sorted(self.write_allow),
                "host_allow": sorted(self.host_allow),
                "read_deny": sorted(self.read_deny),
                "write_deny": sorted(self.write_deny),
                "exec_deny": sorted(self.exec_deny),
                "syscall_deny": sorted(self.syscall_deny),
                "max_nofile": self.max_nofile, "max_nproc": self.max_nproc,
                "max_mem_mb": self.max_mem_mb, "pids_max": self.pids_max,
                "allow_fork": self.allow_fork, "note": self.note}


def _host_match(value: str, pattern: str) -> bool:
    if pattern == "*" or value == pattern:
        return True
    if pattern.endswith(":*"):
        return value.split(":")[0] == pattern[:-2]
    return False


# ---------------------------------------------------------------- 可行性


def violations(invariants: Sequence[Invariant], cap: Capability) -> list[str]:
    """整套限制对能力面的违规列表（空 = 可行）。"""
    bad: list[str] = []
    for inv in invariants:
        bad += [f"{inv.name} 禁止 {v}" for v in inv.violations(cap)]
    return bad


def feasible(invariants: Sequence[Invariant], cap: Capability) -> bool:
    return not violations(invariants, cap)


# ---------------------------------------------------------------- 暴露度


def exposure(invariants: Sequence[Invariant], universe: Capability) -> float:
    """能力暴露度 = 仍被允许的能力项 / 全部能力项 ∈ [0,1]。越小越安全。"""
    items = universe.items()
    if not items:
        return 0.0
    allowed = 0
    for dim, value in items:
        if not any(inv.forbids(dim, value) for inv in invariants):
            allowed += 1
    return allowed / len(items)


# ---------------------------------------------------------------- 选择


@dataclass
class GuardSelection:
    names: list[str]
    exposure: float
    reduction: float
    infeasible: list[tuple[str, list[str]]]     # (不变量名, 违规项)
    reasons: list[tuple[str, str]]

    def to_dict(self) -> dict[str, object]:
        return {"names": self.names, "exposure": round(self.exposure, 4),
                "reduction": round(self.reduction, 4),
                "infeasible": [{"name": n, "violations": v} for n, v in self.infeasible],
                "reasons": self.reasons}


def select_guards(invariants: Sequence[Invariant], *,
                  demand: Capability,
                  universe: Capability | None = None,
                  max_cost: int | None = None,
                  cost_of=lambda inv: 1) -> GuardSelection:
    """**带可行性过滤的最大覆盖**：在"绝不禁掉必需项"的前提下，尽量多砍能力面。

    与 `compose.py` 的区别：那里优化 token 开销，这里收窄能力边界。两条独立路径。

    贪心：每轮选"新增砍掉的能力项 / 代价"最高的不变量，跳过会违规的。
    最大覆盖贪心给 `1−1/e`；带预算时降到约 `(1−1/e)/2`。
    """
    universe = universe or demand
    base = universe.items()
    total = len(base) or 1
    chosen: list[Invariant] = []
    infeasible: list[tuple[str, list[str]]] = []
    reasons: list[tuple[str, str]] = []
    budget = float("inf") if max_cost is None else float(max_cost)
    used = 0.0
    remaining = set(base)

    candidates = []
    for inv in invariants:
        viol = inv.violations(demand)
        if viol:
            infeasible.append((inv.name, viol))
            reasons.append((inv.name, f"跳过：会禁掉必需项 {viol[:3]}"))
            continue
        candidates.append(inv)

    while True:
        best = None
        best_val = 0.0
        best_new = set()
        for inv in candidates:
            if inv in chosen:
                continue
            cut = {it for it in remaining if inv.forbids(*it)}
            if not cut:
                continue
            c = max(1e-9, float(cost_of(inv)))
            if used + c > budget:
                continue
            val = len(cut) / c
            if val > best_val:
                best, best_val, best_new = inv, val, cut
        if best is None:
            break
        chosen.append(best)
        remaining -= best_new
        used += max(1e-9, float(cost_of(best)))
        reasons.append((best.name, f"选中：新砍 {len(best_new)} 项，单位代价 {best_val:.2f}"))

    for inv in candidates:
        if inv not in chosen:
            reasons.append((inv.name, "跳过：没有新增覆盖或超预算"))

    red = 1.0 - len(remaining) / total
    return GuardSelection(names=[i.name for i in chosen], exposure=1.0 - red,
                          reduction=red, infeasible=infeasible, reasons=reasons)
