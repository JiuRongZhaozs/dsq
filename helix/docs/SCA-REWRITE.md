# HELIX-SCA 重写实施记录

把网关的瓦片系统按**共享上下文代数**重写。代码在 `helix/gateway/sca/`。

## 一、为什么重写

dsh-ago 的 `applyTiles` 把一个 `List<String>` 顺序执行，**默认所有瓦片同质**。但它们不同质：

| 瓦片 | 幂等？ | 可交换？ | 有副作用？ |
|---|---|---|---|
| `middle`（压缩） | ✅ | ❌ 顺序敏感 | ❌ |
| `facts`（取事实） | ✅ | ✅ | ❌ |
| `cache`（短路） | ✅ | — | 读到就返回 |
| `set_memory`（写记忆） | ❌ **写两次≠一次** | ❌ | ✅ |

把"写记忆"和"压缩历史"塞进同一个顺序列表，等于假设可以任意排序 —— 一旦调换就静默错。

## 二、五类瓦片（态射）

`kinds.py::TileKind`：

| κ | 语义 | 可交换 | 位置 |
|---|---|---|---|
| `OBSERVE` | 把本轮输入写入状态 | ✅ | 最前 |
| `FETCH` | 从状态取信息进上下文 | ✅ | OBSERVE 后 |
| `DECIDE` | 短路 / 降级 / 节流 | ❌ | FETCH 后 |
| `CONTROL` | 改变执行器 | ✅ | FORM 前 |
| `FORM` | 重构上下文 | **❌ 永不** | CONTROL 后 |
| `PERSIST` | 写回状态 | ❌ | 响应后 |

**`FORM` 永远不可交换** —— 这是 `FORM_ORDER_CONSTRAINTS` 存在的真正原因，不是个人偏好。

## 三、两相位 + I/O 屏障

```
Phase A（发请求前）: OBSERVE → FETCH → DECIDE → CONTROL → FORM
                          ═══════ Ⅰ/Ο 屏障 ═══════
Phase B（响应后）  : VERIFY → PERSIST
```

**为什么要有屏障**：Phase B 需要响应；跨过屏障就付了钱不可回滚，所以 Phase A 的 DECIDE 必须宁可保守。

## 四、20 个瓦片的声明（`adapters.py::METAS`）

| 瓦片 | 类型 | gain | cost(tokens/ms) | 互斥组 | 破前缀 |
|---|---|---|---|---|---|
| `prefix` | DECIDE | 0 | 0 | | |
| `cache` | DECIDE | 300 | 0 | | |
| `artifact` | DECIDE | 0 | 0 | | |
| `sprt` | DECIDE | 150 | 0 / 2000 | | |
| `supervisor` | CONTROL | 0 | 50 | | |
| `throttle` | CONTROL | 200 | 0 | | |
| `facts` | FETCH | 0 | 20 | | |
| `plan` | FETCH | 0 | 17 | | |
| `memory` | FETCH | 120 | 120 | `context_protocol` | |
| `scp` | FORM | **800** | 0 | `context_protocol` | |
| `tools` | FORM | 300 | 0 | `tools_mode` | |
| `tools_off` | FORM | 371 | 0 | `tools_mode` | **✅** |
| `shrink_tools` | FORM | 11 | 0 | | |
| `shrink_sys` | FORM | 5 | 0 | | |
| `tool_dedupe` | FORM | **400** | 0 | | |
| `middle` | FORM | 400 | 0 | `middle_compressor` | |
| `local` | FORM | 600 | 0 / 30000 | `middle_compressor` | |
| `cloudsum` | FORM | 500 | 0 / 2 calls | `middle_compressor` | |
| `persist_cache` | PERSIST | 500 | 0 | | |
| `persist_memory` | PERSIST | 200 | 0 | | |

**代价口径**：`Cost.tokens` 是**资源消耗**（≥0），收益记在 `TileMeta.gain`。
省 token 的瓦片应该是"cost=0, gain=省下的量"——否则 `gain/cost` 出现负分母，贪心排序失效。

**数字来源**：dsh-ago 真机实测（`docs/MODES.md` / `docs/PROTOCOL-SCP.md`）+ 本机实测（SCP −87%、工具去重 −46%）。**必须按真机流量重标定**，现在只是可算的先验。

## 五、三个互斥组（划分拟阵）

按方案约定（用户未反对，按推荐执行）：

| 组 | 成员 | 为什么互斥 |
|---|---|---|
| `middle_compressor` | `middle` / `local` / `cloudsum` | 三者都在同一位置压 middle，串联收益递减且不可解释 |
| `context_protocol` | `scp` / `memory` | SCP 说"只要事实"，检索说"还要原文片段"，会互相稀释 |
| `tools_mode` | `tools` / `tools_off` | 一个是裁结果、一个是剥 schema，策略不同 |

## 六、选择问题

```
maximize   gain(S)
s.t.       cost(S)·tokens ≤ B,  local_ms ≤ L,  risk ≤ α
           |S ∩ 互斥组| ≤ 1
```

**分阶段贪心**（不是全局）：FORM 的收益依赖 FETCH 取了什么，全局贪心会选出 FORM 组合后才发现 FETCH 预算不够。

**影子价格**：`θ` 随预算消耗上升，在线判决 `gain ≥ θ·等效tokens + μ·local_ms` 是 O(1)。

**近似保证要诚实**：每阶段 `(1−1/e)`，组合是**各阶段保证的乘积**。所以**每相位候选必须 ≤4**，否则界失去意义。

## 七、风险：组合不能相加

`Σ per-tile risk` 常常 >1（真空话）。必须对**整个组合**做保形风险控制：

- split conformal：边际覆盖，需要可交换性
- ACI：`α_{t+1} = α_t + γ(α − err_t)`，只保证**长期均值**
- 组合的 α 是**整体标定**出来的，不是各瓦片 α 相加

## 八、归因：瓦片值不值

- **位集覆盖**：`bitmasks[name]` 记录该瓦片能救哪些历史轨迹；`POPCNT` 求值，O(N/64)
- **Shapley**：≤4 个瓦片精确枚举，更多用采样；必须满足效率性 `Σφ = v(N) − v(∅)`
- **ROI** = Δ(风险内覆盖率) / 等效成本 —— **分母必须是等效成本**，否则 `tools_off` 会被误选

## 九、迁移路径（不炸的六步）

| 步 | 做什么 | 判据 |
|---|---|---|
| 1 | 给瓦片打类型标签（`kinds.py` + `adapters.py`） | ✅ 已完成，20 瓦片 |
| 2 | 相位正规化 + 两相位执行（`pipeline.py`） | 同一请求产出与现在逐字节一致 |
| 3 | 6 个硬连能力包成瓦片（`adapters.py`） | ✅ 声明完成；效果待接线 |
| 4 | 天际线 + 分阶段贪心替换 `auto` | 不劣于最优预设 |
| 5 | 影子模式 + 归因矩阵 | 能算出每个瓦片的 ROI |
| 6 | 保形风险控制 | α=5% 下长期错误率 ≤5% |

**第 2 步是关键门禁**：相位正规化后产出若与现在不一致，说明模型漏了东西，**必须停下来修模型**。

## 十、预置别名（预设降级为名字）

```python
PRESET_ALIASES = {
    "cache":    (prefix, cache),
    "memory":   (prefix, cache, plan, memory),
    "compress": (prefix, cache, middle),
    "frugal":   (prefix, cache, tools, middle),
    "lean":     (prefix, cache, tools, tool_dedupe, shrink_tools, shrink_sys, middle),
    "chat":     (prefix, cache, tools_off, shrink_sys, middle),
    "hybrid":   (prefix, cache, tools, tool_dedupe, facts, plan, middle, cloudsum),
    "local":    (prefix, middle, local),
    "scp":      (prefix, cache, scp),
}
```

dsh-ago 里预设和自定义是**两条代码路径**（`presetTiles(m)` vs `tiles`），这是它最容易出不一致的地方。
重写后**只有一条路径**：预设就是一个有名字的瓦片集。

---

# 十一、第五维：能力暴露度（深控的落点）

读完 dsh-ago `docs/DEEP-CONTROL.md`（358 行）后的补建。**深控不是我原来以为的 CONTROL 瓦片收益**，
它是一条**正交的约束轴**。

## 为什么不能塞进 `Cost`

`Cost` 的四维都是"消耗"，由**贪心**在预算内优化。能力暴露度是"**约束**"：

```
σ_tier(Capability(tools)) ⊆ Capability_allowed
```

这是子集关系，算法也不同——不是贪心选收益，是**带可行性过滤的最大覆盖**。
硬塞进 `Cost` 会让两种算法互相污染。所以独立成 `capability.py`。

## 数据结构

* `Capability`：能力面（可读/可写路径前缀、host、可执行 bin、syscall、能否 fork）
* `Invariant`：一条限制，语义是 **allow-list + 资源上限**，`deny` 优先于 `allow`
* `exposure(invariants, universe)`：仍被允许的能力项占比 ∈ [0,1]

**踩过的建模错误**：一开始把能力面写成 `read_paths={"/"}`，结果 deny-list 没有可咬的对象，
**四档暴露度全是 1.00**。改成带具体路径的代表性世界（`/system/bin/x`、`/data/data/x`、
`mkfs`、`mount` 等）后才有梯度。

## 实测：四档暴露度（本机）

| 档位 | 名义暴露度 | **生效暴露度** | 虚拟守卫 |
|---|---|---|---|
| instant | 1.00 | 1.00 | 无 |
| thinking | 0.83 | 0.83 | 无 |
| pro | 0.74 | 0.74 | 无 |
| deep-research | **0.63** | **0.74** | seccomp_deny / cgroup_limits / ptrace_guard |

### 这条是本轮最重要的发现

**`deep-research` 在本机是安全剧场。**

它的三项额外保护（seccomp / cgroup / ptrace）在本机**全部被跳过**：
- cgroup 需要 root（`DSHAGO_ROOT_STATE=UNKNOWN`，且 cgroupfs 不可写）
- seccomp 默认关（一旦装错无法撤销，会让子进程直接死）
- ptrace 需要外部 C supervisor，本项目没有

所以 `effective_exposure(deep) = 0.74 = pro`。**它看起来更强，实际等价。**

因此 `choose_tier` 改成**只用真正生效的守卫**算暴露度，结果是：

```
工具=['read','grep'] → 推荐 pro（不是 deep）
工具=['bash']        → 推荐 pro
工具=['web_fetch']   → 推荐 pro
```

**推荐一个保护全被跳过的档位是自欺。** 这条修正比多实现三个机制更有价值。

## 可行的与不可行的（诚实边界）

| 机制 | 本机（proot, root） | 状态 |
|---|---|---|
| rlimit | ✅ 可做 | `resource.setrlimit`，`preexec_for()` 给子进程 |
| cgroup | ⚠️ root 三态 = UNKNOWN | `plan_for` 记 `skip(root=UNKNOWN)`，不调 su |
| seccomp | ⚠️ 默认关 | 需 ctypes 构造 BPF；装错不可撤销 → `HELIX_SECCOMP=1` 才开 |
| ptrace | ❌ 无二进制 | dsh-ago 有 42KB arm64 自研 supervisor，**未借入** |
| FUSE | ❌ 缺 `CAP_SYS_ADMIN` | proot 拿不到，如实记 skip |

## 三条纪律（全部照搬 dsh-ago 的实战教训）

1. **fail-open**：任何机制失败只记 `skip:<reason>` / `fail:<reason>`，绝不阻塞启动
2. **root 三态**：`GRANTED / UNKNOWN / DENIED`，**用户不提就永远不查**（避免无谓弹窗）
3. **默认宽松**：读全放行、写只拒系统目录，工作区与 `/tmp /sdcard` 全放行

## 与瓦片代数的接口

CONTROL 类瓦片**不参与 token 优化**（`compose` 跳过它们是正确行为）。
它们由 `deepcontrol.choose_tier` / `capability.select_guards` 选择——
**两个独立的选择器，各自优化各自的维度**：

| 选择器 | 优化 | 约束 | 算法 |
|---|---|---|---|
| `compose.compose` | 省 token | `tokens ≤ B` | 分阶段贪心 |
| `deepcontrol.choose_tier` | 降暴露度 | `demand ⊆ allow` | 最大覆盖 + 可行性过滤 |

---

# 十二、本轮修掉的三处设计错误（子智能体指出）

| # | 错误 | 后果 | 修法 |
|---|---|---|---|
| 1 | `FORM_ORDER_CONSTRAINTS` 混进**跨类型**边（`middle→facts/plan/memory`） | 与相位序（FETCH 早于 FORM）自相矛盾，`violates_form_order` 给假告警 | 只保留同类型边；跨类型顺序交给 `KIND_ORDER` |
| 2 | `facts`/`plan` 声明 `gain=0` 却有 token 成本 | 组合器必然跳过（"只花预算不改善目标"） | 给"质量折算" gain：facts=60 / plan=40 |
| 3 | `cache` 未声明 `requires=("prefix",)` | DECIDE 阶段内 `cache` 排在 `prefix` 前 | 补 `requires` |

**第 1 条是我把"执行顺序"和"序列化顺序"混为一谈。** 正确的模型是：
- **执行顺序**由 `KIND_ORDER`（类型）决定
- **落地顺序**（尾部追加）应该是瓦片的 `placement` 属性，不该编码进执行顺序

`placement` 还没做，留作待办。

**873 个测试全绿。**

---

# 十三、接线：SCA 真的在线上跑了

六个 SCA 模块此前只是"存在"，`server.py` 仍走遗留 `tiles.py`。本轮把它接进 `_build_body`。

## 接线方式（带回退）

```
_build_body:
  ① 记忆检索 → ② SCP 或 SCA 管线 → ③ 工具去重
                              ↑
                    失败则回退遗留瓦片
```

- `Gateway.__init__` 里 `adapters.build_registry()` 装 20 个瓦片；失败只记 `sca_error`，不影响启动
- `sca_mode == "auto"` → `compose()` 求解；其它值 → `PRESET_ALIASES` 名字
- `sca_stats` 记录：选中的瓦片、跳过原因、`tokens_before/after`、**`prefix_broken_by`**、`sent_msgs/sent_chars`
- 任何异常 → `sca_applied=False` → 自动回退遗留瓦片（有测试钉住）

## 实测（进程内直连，同一份 2714 字符输入）

| 模式 | 送出 | 估算 token | 上游 `usage.prompt_tokens` |
|---|---|---|---|
| 遗留 `frugal` | 3 条 / 2714 字符 | 688 | **1538** |
| **SCA `auto`** | **2 条 / 28 字符** | **21** | **47** |

**−97%**（这份输入由 300 行重复日志主导，所以压缩极狠；真实 agent 会话在 −87% 量级）。

`compose` 在这份输入上选的是：`facts, plan, artifact, prefix, throttle, scp, shrink_sys,
shrink_tools, tool_dedupe, tools, middle` —— 其中 `scp` 把结构压成两条，
`tool_dedupe` 砍掉重复日志，`middle` 再压一遍中间历史。

## 一个必须记住的测量纪律（踩坑记录）

排查接线时在 HTTP 长驻服务上读到过 `sent_chars=20 但 prompt_tokens=503` 的怪数。
根因是**上游有 prompt cache**：`usage.prompt_tokens_details.cached_tokens` 显示 384/512，
反复用相似前缀打同一端点，`prompt_tokens` 的口径会混入缓存统计。

**纪律：跨方案比较 token 开销，必须用自家 tokenizer 估算（`sca.ir.estimate_tokens`）
或确保前缀全新，不要直接横比上游 `usage`。** 这条已写进本节，因为我自己踩了一次。

## 877 个测试全绿

新增 `TestScaWiring`（4 条）：注册表加载、**SCA 确实压缩**（字符数 < 遗留的 50%）、
前缀不变量被记录、注册表不可用时的回退。

---

# 十四、待办（明确、已排序）

| # | 事项 | 为什么 |
|---|---|---|
| 1 | **借 dsh-ago 的 ptrace supervisor 二进制** | 唯一能在无 root 下做路径级拦截的东西（`openat` 23.4µs）。借来后 `deep-research` 才不是安全剧场 |
| 2 | **`TileMeta.placement`** | 把"执行顺序"与"序列化位置"分开。现在这两件事还混在 `KIND_FORM` 的排序里 |
| 3 | **`select_online` 累计预算** | 当前只做单瓦片 O(1) 判决，累计预算要调用方递减传入 |
| 4 | **`compose` 边际收益递减** | 现在是固定 gain，真正的子模衰减会改变选择（尤其 `tools` + `tool_dedupe` 的重叠） |
| 5 | **真机流量标定 `METAS`** | 现在全是 dsh-ago 的旧记录 + 少量本机实测，必须重标 |

---

# 十五、代价标定：一次把"假设"换成"测量"

`adapters.METAS` 里的 gain/cost 原来绝大部分是 dsh-ago 的旧记录。
而 `compose` 的**全部正确性**建立在"等效成本算得准"上——代价表错了，分阶段贪心与
划分拟阵的近似保证就失去意义。

`helix/tools/calibrate_tiles.py`：**单瓦片消融**（原样 vs 只加该瓦片），
4 档真实形状语料（短 3 条 / 中 10 条 / 长 26 条 / 超长 40 条，含 1.4–10KB 工具输出）。

## 实测（4 档平均，等效 token）

| 瓦片 | 实测 | 原声明 | 结论 |
|---|---|---|---|
| `scp` | **+1740** | +800 | 低估一倍以上 |
| `middle` | **+1549** | +400 | 低估近 4 倍（省钱主力） |
| `tools` | +413 | +300 | 略低估 |
| **`facts`** | **−52** | +60 | **符号反了：净增 token** |
| `plan` | 0 | +40 | 无计划内容时为 0（内容依赖） |
| `memory` | 0 | +120 | 无检索结果时为 0（内容依赖） |
| `tools_off` | 0 | +371 | 意图检测未命中时不动（条件依赖） |
| `local` / `cloudsum` | +1549 | +600/+500 | **后端未注入时等价于 `middle`**（安全降级） |
| `cache` / `sprt` / `throttle` / `artifact` / `prefix` | 0 | +300/+150/+200 | **载荷不变**（见下） |

## 标定暴露的三个建模错误

### ① `gain` 混了两种完全不同的收益

- **载荷收益**：确定性、可消融测量（原样 vs 加瓦片 的 token 差）
- **调用规避收益**：`cache`/`artifact` 命中时**整次调用消失**，`sprt` 避免一次错路由

后者是**条件性的**（命中率才有意义），不是瓦片自身属性。混成一个标量，组合器会**错买**：
给 `cache` 记 300 分，但它不改载荷。

**修法**：DECIDE / CONTROL / PERSIST 的 `gain` 一律 0。
- DECIDE 由**结构**保证（缓存开 → 基线必含 `prefix`+`cache`），不参与 token 优化
- CONTROL 由**能力选择器**决定（`deepcontrol.choose_tier`）
- PERSIST 由 server 在响应后处理

### ② `scp` 与 `middle` 被分在两个互斥组 → 收益重复计算

两者都是"**整体重塑上下文**"：标定实测 scp=+1740、middle=+1549，
若同时选中，组合器会加成 **3289**，而实际只有一个生效。

**修法**：`scp` / `middle` / `local` / `cloudsum` 合并进同一个互斥组 `context_reshaper`
—— **一次只允许一个重塑器**。

### ③ 组内等密度时按名字决胜 → 选中收益更小、且在该输入上什么都不做的那个

零成本瓦片密度都是 `∞`，原决胜规则退化成"比名字"。于是 `middle`（字母序在前）
击败 `scp`（gain 更高），而 `middle` 在"**3 条消息 + 一条巨型日志**"上**什么都不做**
（它要求消息数 > keepRecent+1），最终上下文一点没压。

**修法**：`_group_rank_key` 在密度之后立刻比**绝对收益**：

```python
(-density, -gain, cost.tokens, cost.local_ms, cost.cloud_calls, cost.risk, name)
```

## 标定后的端到端（4814 字符 / 一条 3.9KB 日志）

| 模式 | 送出 | 上游 `usage.prompt_tokens` |
|---|---|---|
| 遗留 `frugal` | 3 条 / 4814 字符 | **2438** |
| **SCA `auto`** | **2 条 / 28 字符** | **47** |

**−98%**，且 `prefix_broken_by = 'scp'` —— 归因正确（scp 确实重建了上下文）。

## 结论

**标定不是"调参数"，是"把假设换成测量"。** 一轮标定推翻了我 11 处声明、
暴露 3 个建模错误，其中第 ③ 条**会让整个组合器在最常见的输入形状上静默失效**。

**877 个测试全绿。**
