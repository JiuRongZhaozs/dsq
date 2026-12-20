"""监督者协议（Supervisor Protocol）：云端深度控制本地小模型。

规范来源：dsh-ago `docs/SUPERVISOR.md`（61 行）+ `LlmGateway.kt` 的
`LocalControl`（212-347）/ `runSupervisor`（1890-1916）/ `ControlAudit`（1837-1862）。

## 机制

网关在每次云端请求里注入一个**隐藏工具**：

    local_model_control(action, text?, prompt?, name?, value?, items?, names?, args?)

云端在对话中直接 `tool_calls` 调它 → 网关在本地执行 → 结果作为 `role:"tool"` 回填
→ 再请求云端，**最多 4 轮**。于是云端能读/写本地模型的记忆、提示词、参数、工具链，
还能远程启停并**直接把本地当工具调**（`invoke`）。

## 17 个动作（与 dsh-ago 的 enum 逐字对齐）

status / set_system / add_memory / set_memory / set_temperature / set_max_tokens /
set_model / start_model / stop_model / invoke / set_tools / tool_exec /
plan_add / plan_get / plan_clear / rollback / reset

## 安全（原文档 §3 的四条，全部落实）

1. **动作白名单**：未知 action 返回 error 而不执行；
2. **`set_model` 只接受 `^[A-Za-z0-9_.-]+\\.gguf$`**；
3. **控制调用计入统计**（`controlCalls`），不绕过预算记账；
4. **限流 60 次/分** + **状态快照与 rollback**（改动前自动快照，最多留 5 份）。

## 与 SCP 的联动

SCP 的稳定前缀里每轮带 `## 本地模型状态`（model/running/temperature/memory 条数），
云端无需额外工具调用就能看到本地状态；云端用 `set_system`/`add_memory` 改写后，
下一轮 SCP 包自动体现变化。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

#: 白名单：17 个动作（与 dsh-ago 的 enum 逐字一致）
ACTIONS: tuple[str, ...] = (
    "status", "set_system", "add_memory", "set_memory",
    "set_temperature", "set_max_tokens",
    "set_model", "start_model", "stop_model", "invoke",
    "set_tools", "tool_exec",
    "plan_add", "plan_get", "plan_clear",
    "rollback", "reset",
)

#: 只读动作不产生快照（快照是给"可回滚的写"用的）
READONLY_ACTIONS = frozenset({"status", "plan_get", "rollback"})

#: 本地模型名白名单（防路径穿越）
_MODEL_RE = re.compile(r"^[A-Za-z0-9_.-]+\.gguf$")

#: 本地工具（与 dsh-ago `LocalTools.names` 一致）
LOCAL_TOOL_NAMES: tuple[str, ...] = ("time_now", "calc", "echo", "memory_dump")

DEFAULT_SYSTEM = "你是本地小助手，回答简洁。"
MAX_MEMORY = 50


# ---------------------------------------------------------------- 状态

@dataclass
class LocalState:
    system_prompt: str = DEFAULT_SYSTEM
    temperature: float = 0.0
    max_tokens: int = 256
    model: str = "model.gguf"
    memory: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "LocalState":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in (d or {}).items() if k in known})


# ---------------------------------------------------------------- 审计

@dataclass
class AuditEntry:
    ts: float
    action: str
    ok: bool


class ControlAudit:
    """限流 + 审计环 + 快照回滚（对应 dsh-ago `ControlAudit`）。"""

    RATE_LIMIT_PER_MIN = 60
    RING = 40
    SNAPSHOTS = 5

    def __init__(self) -> None:
        self._ring: list[AuditEntry] = []
        self._snapshots: list[str] = []
        self._window_start = time.time()
        self._window_count = 0

    def allow(self) -> bool:
        now = time.time()
        if now - self._window_start > 60:
            self._window_start = now
            self._window_count = 0
        self._window_count += 1
        return self._window_count <= self.RATE_LIMIT_PER_MIN

    def record(self, action: str, ok: bool) -> None:
        self._ring.append(AuditEntry(time.time(), action, ok))
        while len(self._ring) > self.RING:
            self._ring.pop(0)

    def snapshot(self, state: dict[str, Any]) -> None:
        self._snapshots.append(json.dumps(state, ensure_ascii=False))
        while len(self._snapshots) > self.SNAPSHOTS:
            self._snapshots.pop(0)

    def previous(self) -> str | None:
        """取"上一份"快照（并弹出当前这份），供 rollback 用。"""
        if len(self._snapshots) >= 2:
            self._snapshots.pop()
            return self._snapshots[-1]
        return None

    def recent(self) -> list[AuditEntry]:
        return list(self._ring)

    def count(self) -> int:
        return len(self._ring)


# ---------------------------------------------------------------- 本地工具

class CalcParser:
    """递归下降计算器：只认 + - * / 括号与数字（与 dsh-ago 的 Parser 同构）。"""

    def __init__(self, s: str) -> None:
        self.s = s
        self.i = 0

    def parse(self) -> float:
        v = self.expr()
        if self.i != len(self.s):
            raise ValueError(f"多余字符: {self.s[self.i:]!r}")
        return v

    def expr(self) -> float:
        v = self.term()
        while self.i < len(self.s) and self.s[self.i] in "+-":
            op = self.s[self.i]
            self.i += 1
            r = self.term()
            v = v + r if op == "+" else v - r
        return v

    def term(self) -> float:
        v = self.factor()
        while self.i < len(self.s) and self.s[self.i] in "*/":
            op = self.s[self.i]
            self.i += 1
            r = self.factor()
            if op == "/" and r == 0:
                raise ValueError("除以零")
            v = v * r if op == "*" else v / r
        return v

    def factor(self) -> float:
        if self.i >= len(self.s):
            raise ValueError("表达式意外结束")
        ch = self.s[self.i]
        if ch == "(":
            self.i += 1
            v = self.expr()
            if self.i >= len(self.s) or self.s[self.i] != ")":
                raise ValueError("括号不匹配")
            self.i += 1
            return v
        if ch == "-":
            self.i += 1
            return -self.factor()
        if ch == "+":
            self.i += 1
            return self.factor()
        start = self.i
        while self.i < len(self.s) and (self.s[self.i].isdigit() or self.s[self.i] == "."):
            self.i += 1
        if start == self.i:
            raise ValueError(f"非法字符 {ch!r}")
        return float(self.s[start:self.i])


def run_local_tool(name: str, args: dict[str, Any], *, memory: Sequence[str] = ()) -> dict[str, Any]:
    """执行本地工具。白名单固定，未知工具返回 error（不抛异常）。"""
    if name == "time_now":
        return {"ok": True, "output": time.strftime("%Y-%m-%d %H:%M:%S")}
    if name == "echo":
        return {"ok": True, "output": str(args.get("text") or "")}
    if name == "memory_dump":
        return {"ok": True, "output": list(memory)}
    if name == "calc":
        e = str(args.get("expr") or "").replace(" ", "")
        if not re.fullmatch(r"[0-9+\-*/().]{1,64}", e):
            return {"ok": False, "error": "非法表达式"}
        try:
            return {"ok": True, "output": CalcParser(e).parse()}
        except (ValueError, ZeroDivisionError) as exc:
            return {"ok": False, "error": str(exc)}
    return {"ok": False, "error": f"未知工具: {name}"}


# ---------------------------------------------------------------- 控制面

class LocalControl:
    """云端可深度控制的本地模型状态。"""

    def __init__(self, *, engine: Any | None = None,
                 plan: Any | None = None,
                 system_prompt: str = DEFAULT_SYSTEM) -> None:
        self.engine = engine
        self.plan = plan
        self.state = LocalState(system_prompt=system_prompt)
        self.audit = ControlAudit()
        self.control_calls = 0

    # -- 查询 ---------------------------------------------------------
    def status(self) -> dict[str, Any]:
        running = False
        model = self.state.model
        if self.engine is not None:
            try:
                st = self.engine.status()
                running = bool(getattr(st, "running", False))
                model = getattr(st, "model", "") or model
            except Exception:  # noqa: BLE001
                pass
        return {
            "running": running,
            "model": model,
            "systemPrompt": self.state.system_prompt,
            "temperature": self.state.temperature,
            "maxTokens": self.state.max_tokens,
            "memory": list(self.state.memory),
            "tools": list(self.state.tools),
            "toolCount": len(self.state.tools),
            "controlCalls": self.control_calls,
        }

    # -- 执行 ---------------------------------------------------------
    def apply(self, action: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = args or {}
        self.control_calls += 1
        if not self.audit.allow():
            return {"ok": False, "error": "control rate limit (60/min)"}
        if action not in ACTIONS:
            self.audit.record(action, False)
            return {"ok": False, "error": f"unknown action: {action}"}

        # 写动作先快照（可回滚）
        if action not in READONLY_ACTIONS:
            self.audit.snapshot(self.state.to_dict())

        try:
            res = self._dispatch(action, args)
        except Exception as exc:  # noqa: BLE001 - 控制面绝不能把异常抛给云端
            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        self.audit.record(action, bool(res.get("ok")))
        return res

    def _dispatch(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        st = self.state
        if action == "status":
            return {"ok": True, "state": self.status()}

        if action == "set_system":
            st.system_prompt = str(args.get("text") or st.system_prompt)[:4000]
            return {"ok": True, "systemPrompt": st.system_prompt}

        if action == "add_memory":
            t = str(args.get("text") or "").strip()
            if t:
                st.memory.append(t[:500])
                while len(st.memory) > MAX_MEMORY:
                    st.memory.pop(0)
            return {"ok": True, "memorySize": len(st.memory)}

        if action == "set_memory":
            items = args.get("items")
            st.memory = [str(x)[:500] for x in (items or [])][:MAX_MEMORY]
            return {"ok": True, "memorySize": len(st.memory)}

        if action == "set_temperature":
            v = float(args.get("value", st.temperature))
            st.temperature = max(0.0, min(2.0, v))
            return {"ok": True, "temperature": st.temperature}

        if action == "set_max_tokens":
            v = int(args.get("value", st.max_tokens))
            st.max_tokens = max(8, min(2048, v))
            return {"ok": True, "maxTokens": st.max_tokens}

        if action == "set_model":
            name = str(args.get("name") or "")
            if not _MODEL_RE.fullmatch(name):
                return {"ok": False, "error": "非法模型名（需 ^[A-Za-z0-9_.-]+\\.gguf$）"}
            st.model = name
            return {"ok": True, "model": name}

        if action in ("start_model", "stop_model"):
            if self.engine is None:
                return {"ok": False, "error": "引擎未挂载"}
            if action == "start_model":
                ok = self.engine.start(args.get("name") or st.model)
                return {"ok": bool(ok), "port": getattr(self.engine, "port", 0),
                        "error": "" if ok else getattr(self.engine.status(), "error", "")}
            self.engine.stop()
            return {"ok": True}

        if action == "invoke":
            prompt = str(args.get("prompt") or "")
            if not prompt:
                return {"ok": False, "error": "prompt 不能为空"}
            if self.engine is None or not getattr(self.engine.status(), "running", False):
                return {"ok": False, "error": "本地模型未运行"}
            sys_txt = st.system_prompt
            if self.plan is not None and getattr(self.plan, "text", None):
                pt = self.plan.text()
                if pt:
                    sys_txt += "\n共享计划：\n" + pt
            if st.memory:
                sys_txt += "\n已知事实：\n" + "\n".join(st.memory)
            out = self.engine.complete_text(prompt, max_tokens=st.max_tokens,
                                            system=sys_txt)
            return {"ok": bool(out), "output": out or "",
                    "error": "" if out else "本地推理失败"}

        if action == "set_tools":
            names = [str(x) for x in (args.get("names") or [])]
            st.tools = [n for n in names if n in LOCAL_TOOL_NAMES]
            return {"ok": True, "tools": list(st.tools)}

        if action == "tool_exec":
            name = str(args.get("name") or "")
            if name not in st.tools:
                return {"ok": False, "error": f"工具未启用: {name}（先 set_tools）"}
            return run_local_tool(name, args.get("args") or {}, memory=st.memory)

        if action == "plan_add":
            if self.plan is None:
                return {"ok": False, "error": "计划模块未挂载"}
            self.plan.add(str(args.get("kind") or ""), str(args.get("text") or ""))
            return {"ok": True, "plan": self.plan.list()}

        if action == "plan_get":
            return {"ok": True, "plan": self.plan.list() if self.plan is not None else []}

        if action == "plan_clear":
            if self.plan is not None:
                self.plan.clear()
            return {"ok": True, "plan": []}

        if action == "rollback":
            prev = self.audit.previous()
            if prev is None:
                return {"ok": False, "error": "no snapshot"}
            self.state = LocalState.from_dict(json.loads(prev))
            return {"ok": True, "rolledBack": True, "state": self.state.to_dict()}

        if action == "reset":
            self.state = LocalState()
            return {"ok": True}

        return {"ok": False, "error": f"unhandled action: {action}"}

    # -- 持久化 -------------------------------------------------------
    def save(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(self.state.to_dict(), ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(p)
        return p

    def load(self, path: str | Path) -> bool:
        p = Path(path)
        if not p.exists():
            return False
        try:
            self.state = LocalState.from_dict(json.loads(p.read_text(encoding="utf-8")))
            return True
        except (json.JSONDecodeError, OSError, TypeError):
            return False


# ---------------------------------------------------------------- 云端工具定义

CONTROL_TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "local_model_control",
        "description": ("深度控制本地小模型：查看状态、改提示词、读写记忆、调参数、"
                        "换模型、启停、调用本地推理。云端为主脑，本地为执行体。"),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(ACTIONS)},
                "text": {"type": "string"},
                "kind": {"type": "string"},
                "prompt": {"type": "string"},
                "name": {"type": "string"},
                "value": {"type": "number"},
                "items": {"type": "array", "items": {"type": "string"}},
                "names": {"type": "array", "items": {"type": "string"}},
                "args": {"type": "object"},
            },
            "required": ["action"],
        },
    },
}


# ---------------------------------------------------------------- 监督者循环

@dataclass
class SupervisorResult:
    ok: bool
    rounds: int = 0
    control_calls: int = 0
    body: dict[str, Any] | None = None
    error: str = ""


def run_supervisor(cloud: Any, payload: dict[str, Any], control: LocalControl, *,
                   max_rounds: int = 4) -> SupervisorResult:
    """发云端 → 若返回 local_model_control 调用则在本地执行 → 回填 → 再发（≤max_rounds）。

    与 dsh-ago `runSupervisor` 同构。**只处理** `local_model_control` 的调用，
    其它 tool_calls 原样返回给调用方（不吞掉）。
    """
    work = dict(payload)
    tools = list(work.get("tools") or [])
    if not any(((t or {}).get("function") or {}).get("name") == "local_model_control"
               for t in tools):
        tools.append(CONTROL_TOOL_SPEC)
    work["tools"] = tools

    calls = 0
    for rnd in range(1, max_rounds + 1):
        r = cloud.chat(work)
        if not r.ok or not r.body:
            return SupervisorResult(ok=False, rounds=rnd, control_calls=calls,
                                    error=getattr(r, "error", "cloud failed"))
        try:
            choice = r.body["choices"][0]
            msg = choice.get("message") or {}
        except (KeyError, IndexError, TypeError):
            return SupervisorResult(ok=True, rounds=rnd, control_calls=calls, body=r.body)

        tcs = msg.get("tool_calls") or []
        control_calls_list = [
            tc for tc in tcs
            if ((tc or {}).get("function") or {}).get("name") == "local_model_control"
        ]
        if not control_calls_list:
            return SupervisorResult(ok=True, rounds=rnd, control_calls=calls, body=r.body)

        msgs = list(work.get("messages") or [])
        msgs.append(msg)
        for tc in control_calls_list:
            args = {}
            raw_args = ((tc.get("function") or {}).get("arguments") or "{}")
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except (json.JSONDecodeError, TypeError, ValueError):
                args = {}
            res = control.apply(str(args.get("action") or ""), args)
            calls += 1
            msgs.append({"role": "tool", "tool_call_id": tc.get("id") or "",
                         "content": json.dumps(res, ensure_ascii=False)})
        work["messages"] = msgs

    # 撞上限时不要直接失败：**去掉工具再要一次最终答案**。
    # 否则云端可能正好在第 N 轮还想调工具，我们就丢掉了一个本可以拿到的回答。
    final = dict(work)
    final.pop("tools", None)
    final["messages"] = list(work.get("messages") or []) + [{
        "role": "user",
        "content": "（系统提示）工具调用已达上限。请**不要再调用任何工具**，"
                   "根据已有信息直接给出最终回答。",
    }]
    r = cloud.chat(final)
    if r.ok and r.body:
        # 校验它确实停手了：还在要求调控制工具 → 视为未收敛，不能当成功
        try:
            still = (r.body["choices"][0]["message"].get("tool_calls") or [])
        except (KeyError, IndexError, TypeError):
            still = []
        if not any(((tc or {}).get("function") or {}).get("name") == "local_model_control"
                   for tc in still):
            return SupervisorResult(ok=True, rounds=max_rounds + 1,
                                    control_calls=calls, body=r.body)
        return SupervisorResult(ok=False, rounds=max_rounds, control_calls=calls,
                                error=f"supervisor: 超过 {max_rounds} 轮且仍在请求工具")
    return SupervisorResult(ok=False, rounds=max_rounds, control_calls=calls,
                            error=f"supervisor: 超过 {max_rounds} 轮且最终回答失败")
