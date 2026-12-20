# DSH-SCP 协议：实现与实测

规范来源：dsh-ago `docs/PROTOCOL-SCP.md`（200 行）+ 插件 `plugin/dshago-context-curator/index.js`（269 行）。
本仓库实现：`helix/gateway/scp.py`（协议帧）+ `helix/gateway/server.py`（接线）。

## 协议是什么（一句话）

**一次云端调用只发两条消息**：稳定前缀（system + 工具名 + 事实表）+ 增量包（历史要点 + 当前任务）。

```json
{"scp": 1,
 "messages": [{"role":"system","content":"<稳定前缀>"},
              {"role":"user",  "content":"<增量包>"}],
 "tools": [...原样透传...]}
```

## 关键设计（三处，缺一不可）

1. **事实表按 key 排序、最多 40 条**
   这是字节级稳定的前提。稳定前缀不变 → 云端 prefix cache 命中 → 命中部分按 1/10 计价。
2. **`facts_only` 模式不跑摘要**
   只发「稳定前缀 + 当前任务」。这是能到 8× 的原因：**不是压得更狠，是直接丢掉叙述、只留结构化事实**。
3. **稳定前缀的判别键只看 system + 首条 user 的头部 128 字符**
   （插件 `_stableKey` 的做法）。不能把整段历史算进去，否则任何历史变动都会误判"前缀变了"。

## 实测（本机，真实云端 usage）

### 端到端（网关内部，27 条消息的 agent 会话）

| 模式 | prompt_tokens | 省 | 答案 |
|---|---|---|---|
| `direct`（纯云端，全量历史） | **895** | — | — |
| **`scp`（facts_only）** | **119** | **87%** | `AURORA-7731,5000美元,8核` ✅ |

### 三位置记忆追回（短/长 × 多模式，纯云端为基线）

| 任务 | 模式 | token | 省 | 准确率 | 头/中/尾 |
|---|---|---|---|---|---|
| 短(≈0.3KB) | 纯云端 | 154 | 0% | 100% | 100/100/100 |
| 短 | **scp-facts** | **145** | **6%** | 100% | 100/100/100 |
| 长(≈10KB) | 纯云端 | 2197 | 0% | 100% | 100/100/100 |
| 长 | **scp-facts** | **318** | **86%** | 100% | 100/100/100 |
| 长 | frugal（规则压缩） | 582 | 74% | 100% | 100/100/100 |
| 长 | lean（规则压缩） | 582 | 74% | 100% | 100/100/100 |
| 长 | hybrid（facts+plan） | 662 | 70% | 100% | 100/100/100 |

**两个结论**：

1. **SCP 比"压缩历史"更省**（86% vs 74%），因为它换了路线：不是把历史压短，是**把历史换成事实表**。
2. **SCP 不会像 hybrid 那样在短对话上净增 token**（145 vs 154，−6%；hybrid 是 +42%）。
   原因是 SCP 只做重排 + 事实抽取，不额外注入长块。

### 与 dsh-ago 原始记录对比

| 指标 | dsh-ago 记录 | 本实现 |
|---|---|---|
| facts-only 降幅 | 763 → 95（8.0×） | 895 → 119（**7.5×**） |
| 本地事实保留 | ✓ | ✓ 3/3 |
| 短对话回归 | 未提 | 145 vs 154（**不倒退**） |

数量级一致。差异来自测试语料不同（他们的 763 基线是 30 轮、我的 895 是 27 条含 1.4KB 工具输出）。

## 实现清单

| 函数/类 | 对应规范 |
|---|---|
| `extract_facts()` | 五类事实：路径 / 标识 / 数值 / 约束 / 决策；标识支持数字前缀 `X9-ALPHA` |
| `merge_facts()` | 按 key 排序 + 上限 40（缓存命中的前提） |
| `render_facts()` | `- key = kind` 格式 |
| `ScpFrame` | 帧对象：2 条消息 + `scp` 版本 + `tools` 透传 |
| `stable_key()` | system + 首条 user 头 128 字符（插件 `_stableKey` 同口径） |
| `stable_prefix_check()` | 返回 `stable / prefix_chars / changedAt`（**能指到首个分歧字符**） |
| `cache_aware_order()` | system 前置、user 沉底（Lost in the Middle） |
| `ScpBuilder` | 跨轮累积事实 + 组装帧 + `facts_only` / summary 两模式 |
| `estimate_savings()` | 前缀缓存可省字符估算（token ≈ chars/4） |

`GatewayConfig` 新增 `context_mode`（`auto`/`direct`/`scp`）与 `scp_facts_only`；
`auto` 与 dsh-ago 同口径：**>8 条消息或 >2000 字符 → 走 SCP**，否则直发。

## 踩到的两个真 bug（都修了）

### ① 工件层会劫持普通对话

工件层是**确定性分类器**（键值规则）。它一开始对**所有请求**生效，于是一段包含"延迟"二字的技术讨论
被直接判成"投诉"并短路返回，云端一次都没调。

**修法**：加分类任务门禁——只有 `skill=classify`，或 system prompt 里明确出现
「分类/归类/哪类/classify/label」，或"极短输入 + system 要求只输出"时才允许短路。

### ② 工件层被检查了两次

server 里加了门禁，但**路由器内部还有一份无门禁的检查**。结果是
`decision.target = "artifact"`，server 把它当"非 local"去调了云端，却把 `routed` 标成了 `artifact`
——**标称与事实不符，会让所有路由统计失效**。

**修法**：工件层只由 server 拥有，路由器构造时传 `artifact_layer=None`；
并加双保险：路由层若返回非 local/cloud 的目标，一律视为 cloud 并记录。

## 待办

- **`scp-summary` 模式没有真正接本地压缩**（实测与 `scp-facts` 同 token，因为 summary 传空）。
  要验证 2.9× 那档需要把本地压缩接进 SCP 的 delta 生成。
- 事实表**只在会话内累积**，没有持久化；dsh-ago 存 SharedPreferences。
- v0.2 规划（原文档）：增量事实用 JSON delta 只发新增 key、支持事实撤销。
