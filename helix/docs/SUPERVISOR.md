# 监督者协议：云端深度控制本地小模型

规范来源：dsh-ago `docs/SUPERVISOR.md`（61 行）+ `LlmGateway.kt` 的
`LocalControl`(212-347) / `runSupervisor`(1890-1916) / `ControlAudit`(1837-1862)。
本仓库实现：`helix/gateway/control.py`（581 行）。

## 机制

网关在每次云端请求里注入一个**隐藏工具**：

```
local_model_control(action, text?, prompt?, name?, value?, items?, names?, args?)
```

云端 `tool_calls` → 网关在本地执行 → 结果作为 `role:"tool"` 回填 → 再请求云端（≤N 轮）。

**于是云端能读/写本地模型的记忆、提示词、参数、工具链，还能远程启停并把本地当工具调。**

## 17 个动作（与 dsh-ago 的 enum 逐字对齐）

| 类别 | 动作 |
|---|---|
| 读 | `status`、`plan_get` |
| 提示词/记忆 | `set_system`、`add_memory`、`set_memory`、`reset` |
| 采样参数 | `set_temperature`、`set_max_tokens` |
| 模型生命周期 | `set_model`、`start_model`、`stop_model` |
| **远程推理** | `invoke`（把本地当工具用） |
| 工具链 | `set_tools`、`tool_exec` |
| 共享计划 | `plan_add`、`plan_clear` |
| 安全 | `rollback` |

## 端到端实测（真实 DeepSeek API + 本地 Qwen1.5B）

给云端一个三件事的任务，要求它**必须调用工具、不许猜**：

| 项 | 结果 |
|---|---|
| 云端调用 | `status` → `set_temperature(0.7)` → `invoke("2+2")` 共 **3 次** |
| 监督者轮次 | **4 轮** / 12.0 秒 |
| 本地温度（独立核实） | **0.0 → 0.7** ✅ 真改了 |
| 本地推理结果 | `4` ✅ 真算了 |
| 云端汇总 | "本地正在运行…温度已设为 0.7（调用前为 0.0）…模型输出 4"，且主动补了一句"0.7 已带随机性，确定性任务建议调回 0.0–0.2" |

**关键**：云端说的是**工具的返回值**，不是它自己编的状态。这是"绝对掌控"成立与否的分水岭。

## 安全（原文档 §3 四条，全部落实）

| 约束 | 实现 |
|---|---|
| 动作白名单 | 未知 action 返回 `error` 且**不执行**（有测试） |
| 模型名白名单 | `^[A-Za-z0-9_.-]+\.gguf$`，`../../etc/passwd` 被拒 |
| 限流 | 60 次/分（有测试：第 61 次返回 rate limit） |
| 快照/回滚 | 写动作前自动快照，最多 5 份；`rollback` 回到上一份 |
| 异常不上抛 | 控制面任何异常都转成 `{ok:false,error}` 回给云端 |

另外两条本实现新增的：

- **只读动作不产生快照**（`status`/`plan_get`/`rollback`），避免快照被查询刷掉；
- **`set_temperature`/`set_max_tokens` 夹紧**到 [0,2] / [8,2048]，防止云端把本地调成不可用。

## 轮次上限的处理（比参考实现更稳）

dsh-ago 用 4 轮，超了就 `return null`。本实现：

1. 默认 6 轮（真实模型常比预期多调一轮）；
2. **撞上限时去掉工具再要一次最终回答**，而不是直接丢弃；
3. 并**校验它确实停手了**——若最终回答里仍在请求 `local_model_control`，判为未收敛。

这三步解决了实测里出现的 502：云端在第 4 轮还想调工具，参考实现会直接失败。

## 与 SCP 的联动

SCP 的稳定前缀里每轮带 `## 本地模型状态`（model/running/temperature/memory 条数），
云端**无需额外工具调用**就能看到本地状态；用 `set_system`/`add_memory` 改写后，
下一轮 SCP 包自动体现变化。

## 手动入口（调试/脚本）

```
GET  /llm/local/status
POST /llm/local/control  {"action":"set_temperature","value":0.7}
POST /llm/local/control  {"action":"invoke","prompt":"2+2=?"}
POST /llm/local/control  {"action":"rollback"}
```

`/stats` 暴露 `supervisor: {enabled, rounds, controlCalls, audit}`。

## 一个集成层面的发现

**本地可用时，多数请求会被路由到本地**（SPRT 判定），于是云端**根本没有机会**去控制本地。
端到端测试里第一次就是 `routed=local`、`controlCalls=0`。

这不是 bug，是设计张力：**"云端掌控"只在请求真的走云端时才成立**。
所以要么显式 `force=cloud`，要么在需要云端编排时把 `route_policy` 设为 `off`。
长期看，监督者应该和路由打通：**当云端需要控制本地时，路由应主动把请求送上去**。
