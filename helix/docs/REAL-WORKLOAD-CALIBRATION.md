# 真实载荷标定：瓦片代价表的第三版（实测）

> 一句话结论：**旧代价表错得不是一点，是量纲级的错。** `middle` 的真实净省是声明值的
> 75 倍，`shrink_tools` 是 900 倍，而其中最要命的一条——破前缀缓存的代价被当成
> "每轮都付"，把两类本来该选的瓦片永久判死。本轮把语料、IR 表达力、代价量纲三处
> 一起修掉，877 个测试全绿。

## 1. 语料：从"拼装"到"重放真实请求"

早期语料是 `[debug] step=...` 重复 300 行——**过度可压缩**，测出的收益必然虚高。
这一版直接用真实会话事件流重建请求。

### 1.1 事件流的真实结构（踩过的坑）

| 事件 | 内容在哪 | 备注 |
|---|---|---|
| `tool/result` | **`data.message.content[]`** | 不是 `data.result`/`data.content`/`data.output`；`data.message.toolCallId` 指回 `tool-call.id` |
| `user/message` | `data.content[]` | `data.source.kind` 区分人类输入与 harness 注入 |
| `assistant/message` | `data.message.content[]` | 含 `reasoning`/`text`/`tool-call`；`reasoning` 不回放，丢弃 |
| `request/header` | `data.header.tools` | **72 个工具 schema / 53,885 字符**，每次请求都带 |

按前三者取值时只抽到 assistant、工具段数为 0——因为字段名全猜错了。
按后者取值之前，整份语料里根本没有工具 schema。

### 1.2 重建方法

一次请求的输入 = **该条 assistant 消息之前的完整历史**（agent 会话每轮重发全史）。
把事件流按 seq 重建成 messages 序列后，每个 assistant 边界就是一个真实请求前缀。
实测 55 条会话共 **2,601 个真实请求**：

```
字符数  p10=47,897  p25=98,305  中位=259,985  p75=518,453  p90=777,958  max=1,193,856
token   （中位 ≈ 12.7 万 token，含工具 schema）
```

之前"50 条消息窗口"只有 2.7 万字符——**小了一个数量级**，完全不像真实请求。

### 1.3 抽样

从前缀集合里**均匀**抽 24 条，等权（权重 1/24），因此加权均值就是真实请求分布下的
期望收益。不做分位挑档：分位挑档会让"某一条样本"主导均值（重载档曾占 87% token）。

## 2. 三处结构性缺陷（真问题不在数字，在表达力）

### 2.1 `ContextIR` 没有 `tools` → 瓦片对工具的修改被静默丢弃

`_legacy_apply` 是 `IR → ChatRequest → 瓦片 → IR`。但 `request_to_ir()` 只转
messages，`ir_to_request(ir, base=req)` 又从 base 把**原来的** tools 装回去。
于是 `shrink_tools` / `tools_off` 做的任何修改在回转时蒸发，标定永远是 0。

修法：`ContextIR.tools` 成为一等字段（不可变 tuple）：

* 参与 `prefix_hash` 且**排在最前**——线上请求体里 tools 就在 messages 之前，
  所以 schema 一变，缓存从头失效；
* `to_dict`/`from_dict` 往返保持；
* `ir_to_request` 以 IR 的 tools 为准，不再用 base 覆盖；
* 新增 `tools_tokens` / `context_tokens`（= 消息 + 工具），预算与节省量都该用后者。

### 2.2 工具 schema 是**扁平**的，遗留实现只认嵌套

真实 schema：`{"name":..., "description":..., "parameters":{...}}`
遗留代码要求：`t["function"]` 是 dict，否则 `continue`。

所以 `shrink_tools` 在真实请求上恒返回"工具描述都足够短"。加 `_fn_schema()` 兼容两种写法后，
真实收益立刻出现：schema 53.9KB → 21.6KB（−60%），结构与 `required` 全保留。

### 2.3 破前缀的代价量纲错了

`effective_cost` 原来按 `prefix_tokens × (1 − 1/cache_weight)` **每轮全额**计罚。
但破前缀是**一次性**代价：这一轮缓存冷掉，下一轮起新前缀又能命中；而收益是**每轮**的。
把一次性成本当重复成本，任何破前缀瓦片都会被永久判死。

修法两层：

1. `horizon` 摊薄：`penalty / max(1, horizon)`，`horizon` = 预期剩余轮数
   （`GatewayConfig.sca_prefix_horizon`，默认 8）。`horizon=1` 保留原最保守语义。
2. `gain` 按输入规模缩放：`TileMeta.gain_ref_tokens`（标定时的规模）+ `gain_at()`。
   实测收益是在 12.7 万 token 请求上测的，直接套到 2000 token 的短请求上会凭空
   多出一个"省 11 万"的假收益，把预算全吸到**在短请求上什么也压不掉**的瓦片上。
   `min_context_tokens` 再给一个硬下限（`middle` 要求消息数 > keep+1）。

另外把 `sca_prefix_tokens` 从固定 1000 改成从 IR 实测（`tools_tokens + pinned`）：
真实前缀 ≈ 1.6–13 万 token，用 1000 等于宣布"破前缀不要钱"，差两个数量级。

## 3. 实测结果（24 条真实请求，中位 12.7 万 token）

| 瓦片 | 类型 | 声明 | 实测 | 破前缀 | 耗时 ms |
|---|---|---|---|---|---|
| scp | form | 1,740 | **116,812** | YES | 47.5 |
| middle | form | 1,549 | **116,644** | – | 77.3 |
| local | form | 1,549 | 116,644 | – | 71.0 |
| cloudsum | form | 1,549 | 116,644 | – | 76.7 |
| tools | form | 413 | **26,810** | – | 41.8 |
| tool_dedupe | form | 400 | **10,647** | **YES** | 58.1 |
| shrink_tools | form | 11 | **9,859** | **YES** | 57.2 |
| tools_off | form | 0 | **9,248** | **YES** | 47.1 |
| facts | fetch | −52 | −164 | – | 81.7 |
| prefix/cache/artifact/sprt/supervisor/throttle/plan/memory/shrink_sys | – | 0 | 0 | – | 6–52 |

读法：

* **`middle` 是主力**：净省 11.66 万 token（≈91%），且不破前缀。
* **`scp` 只比 `middle` 多 168 token 却破前缀** → 同组比较时密度 ∞ vs 有限值，
  `middle` 必胜。SCP 的正确用途是交接/压缩（handoff），不是逐轮优化。
* **`tools` 是性价比之王**：省 2.68 万（≈9%）、不破前缀、41.8ms。
* **`tool_dedupe` 实测破前缀**（改写历史）：旧声明说它不破，是错的。
* `local`/`cloudsum` 收益与 `middle` **完全相同**（都是压中间历史），却慢 30s / 多 2 次云调用
  → 同组时 `middle` 必胜。这两个瓦片的代价从来不该是 token。

## 4. 组合器现在的行为（真实请求，12.7 万 token）

```
prefix_tokens = 15,853（工具 schema + pinned）

horizon= 1  选中: …, tool_dedupe(成本 14,268 含破前缀罚), shrink_tools(14,268), tools(0), middle(0)
horizon= 8  选中: …, tool_dedupe(1,783), shrink_tools(1,783), tools(0), middle(0)
horizon=32  选中: …, tool_dedupe(446),  shrink_tools(446),  tools(0), middle(0)
scp: 跳过（互斥组 context_reshaper 选 middle，密度 ∞ vs 有限值）
tools_off: 跳过（互斥组 tools_mode 选 tools，密度 ∞ vs 有限值）
```

也就是说：无脑破前缀的两类瓦片现在能被**按会话长度正确估价**，而不是被一票否决。

## 5. 无 root 下的路径级拦截：能力边界（实测）

这是"深控档位"能不能真深的前提，结论是**窄**：

| 机制 | 结果 |
|---|---|
| ptrace `TRACEME` / `PTRACE_SYSCALL` | **可用**。真实捕获 32 次 `openat` 路径（含 `/etc/hostname`） |
| ptrace 代价 | **638µs/停点**（读寄存器 1.2ms），全量追踪不可行 |
| seccomp 过滤器（按系统调用号 ERRNO） | **可用**，`openat` 精确拦住 |
| seccomp `RET_TRACE` + `PTRACE_O_TRACESECCOMP` | **不交付事件**（0 事件），窄化路径不可用 |
| Landlock | **不可用**（`ENOSYS`，需内核 5.13+；本机 4.19） |
| CAP_SYS_ADMIN / mount ns / fanotify / chroot | 不可用（`CapEff=0`，proot 假 root） |

推论：深控档位只能做"**窄目标的 PTRACE_SYSCALL 守卫**"（例如拦住对凭据文件的读取），
接受 ~1ms/次 openat 的代价；做不到"全量文件系统沙箱"。
另外查证：`dsh-ago` 仓库里**没有** `native/ptrace-supervisor`，那条待办的前提不存在。

## 6. 复现

```bash
python3 -m helix.tools.build_calib_corpus                  # 24 条真实请求 → helix/data/raw/calib_real.jsonl
python3 -m helix.tools.calibrate_tiles --corpus helix/data/raw/calib_real.jsonl \
        --json helix/data/reports/tiles.cost.real.json     # 约 10 分钟
python3 -m unittest discover -s helix/tests -t .           # 877 全绿
```

## 7. 还没做的

* `TileMeta.placement`（执行序 ≠ 序列化位置）：目前两者仍混在 `order_key` 里；
  收益是能把"破前缀"从**事后检测**变成**事前静态判定**。
* `compose` 的边际收益递减：`middle` 压完 91% 后，`tools` 省下的 2.68 万其实不可能叠加满。
  现在按加性记账，会高估组合收益。
* `select_online` 的累计预算（现在只做单瓦片价格判决）。

---

# 第二轮：收益不可加（次模覆盖模型）

上一轮把**单个瓦片**的收益测准了，但组合器把它们**直接相加**。这一轮解决叠加问题。

## 8. 为什么必须解决

组合器的目标函数是"在预算下最大化总收益"。如果收益按加性记账，那么：

* `frugal`（tools + middle）：预测 143,454，实测 **116,637** → 高估 **23%**
* `lean`（middle + tools + shrink_tools + shrink_sys）：预测 163,965，实测 **130,497** → 高估 **26%**
* `hybrid`（含 middle/local/cloudsum 三个同组压缩器）：预测 270,581，实测 **116,528**
  → 高估 **132%**

原因是显然的：`middle` 把历史去掉 99.4% 之后，`tools` 再"从工具结果里省 2.68 万"
根本不可能——那段内容已经被删掉了。**同一条内容不能被两个瓦片各记一次省。**

加性假设在这里尤其危险，因为组合器的全部决策（阶段贪心、互斥组排序、
`select_online` 的价格判决）都建立在这个目标函数上。目标函数错了，
"最优"就没有意义。

## 9. 模型：载荷桶上的次模覆盖

### 9.1 载荷桶（互不重叠的划分）

| 桶 | 内容 | 标定均值 token |
|---|---|---|
| `history_other` | 消息里除 system / 工具结果之外的部分 | 66,111 |
| `tool_results` | 工具结果（`history` 的子集，单列才能算 `tools` 的边际） | 51,237 |
| `system` | 系统提示 | 0（语料无） |
| `tools_channel` | 工具 schema（不在 messages 里） | 15,853 |

`mass_of(ir)` 从 IR 现算这四个桶；因为是**划分**，按桶求和不重复计数。

### 9.2 从"收益"换成"去除率"

```
rate(t) = gain(t) / Σ_{b ∈ targets(t)} REF_MASS[b]
```

换算出的率：

| 瓦片 | targets | 去除率 |
|---|---|---|
| `middle`/`local`/`cloudsum`/`scp` | `history` | **0.994** |
| `shrink_tools` | `tools_channel` | 0.622 |
| `tools` | `tool_results` | 0.523 |
| `tool_dedupe` | `tool_results` | 0.208 |

用**率**而不是绝对值，是因为"组合收益里与规模无关的那部分"就在率里：
大请求被压掉的比例和小请求差不多，绝对收益却差几十倍。
（上一轮用 `gain × ctx/ref` 缩放，本质是在近似这件事；换成率之后缩放变成自动的。）

### 9.3 目标函数

```
f(S) = Σ_b  mass[b] · max_{t ∈ S, b ∈ targets(t)} rate(t)
```

取 `max` 而不是求和，正是"同一条内容只记一次省"。`f` 是**单调次模**函数，
所以按 `gain/等效成本` 贪心有 `(1 − 1/e)` 近似保证（Nemhauser–Wolsey–Fisher 1978）——
这是"分阶段贪心 + 划分拟阵"这套结构第一次有了对得上的理论界。
反过来，加性记账没有任何可用的近似界，因为目标函数本身就不是次模的。

`_expand("history") = (history_other, tool_results)`：压整段历史时工具结果**同时**被吃掉，
所以 `middle` 的率也作用于 `tool_results` 桶。

## 10. 校验：预测 vs 实测（24 条真实请求）

`helix/tools/verify_gain_model.py` 对每个预设同时算加性 / 次模预测，并真跑管线取实测：

| 预设 | 加性预测 | 次模预测 | 实测 | 加性误差 | 次模误差 |
|---|---|---|---|---|---|
| compress | 116,644 | 116,644 | 116,644 | −0.0% | **−0.0%** |
| lean | 163,965 | 126,503 | 130,497 | +25.6% | **−3.1%** |
| chat | 125,897 | 125,892 | 125,892 | +5.5% | **+0.0%** |
| hybrid | 270,581 | 116,480 | 116,528 | +132.2% | **−0.0%** |
| frugal | 143,454 | 116,644 | 116,637 | +23.0% | **+0.0%** |

**最大相对误差 132.2% → 3.1%。** 剩下 3.1% 来自 `lean` 里 `shrink_sys` 的固定小收益
（语料没有 system 消息，率按防除零的 1 token 算），属于已知口径差。

真实请求上的逐步记账（比中位请求）：

```
载荷桶: history_other 79,299 / tool_results 32,431 / tools_channel 15,853
tools        边际 10,230   ← (0.523 − 0.208) × 32,431（tool_dedupe 已吃掉 0.208）
tool_dedupe  边际  6,739   ← 0.208 × 32,431
middle       边际 94,090   ← 0.994 × 79,299 + (0.994 − 0.523) × 32,431
shrink_tools 边际  9,859   ← 0.622 × 15,853
组合收益 120,919
```

三个瓦片叠在同一个桶上，互不重复计数——这才是真实发生的物理过程。

## 11. 校验工具抓到的真 bug（顺序泄漏）

`chat` 预设（`tools_off` + `middle`）预测比实测高 5.5%。追下去发现：

`middle` 与 `tools_off` 都是 FORM，按名字排序时 `middle` 先执行；而 `middle` 会把历史
压成一小段、**改写最后一条消息**。`tools_off` 的"这一轮是不是纯问答"判定正是看最后
一条消息，于是判定翻转 → 15,853 token 的 schema 没被剥掉，**收益凭空消失**。

修法：加硬约束 `("tools_off", "middle")`——**判定类瓦片必须看到原始请求**，
不能让上游改写污染下游决策。修完后 `chat` 误差从 +5.5% 变成 +0.0%。

这类 bug 只有"预测-实测对账"能发现：单瓦片消融看不出来，
组合跑起来也只会表现为"某些请求上效果差一点"。

## 12. 新增测试（10 条，总 887）

`helix/tests/test_sca_compose.py::SubmodularGainTest` / `FormOrderDecisionFirstTest`：

* 率 = 收益 / 参考质量，且被夹在 [0,1]
* `middle` 饱和后 `tools` 的边际收益 → ~0
* 组合收益与瓦片声明顺序**无关**（次模性）
* 载荷桶是划分（三桶之和 = 消息总量）
* 短请求上 `middle` 报 0 收益（`min_context_tokens` 在次模路径上也必须守住）
* 组合收益随请求规模增长
* `tools_off` 在 `normalize` 后的执行序里排在 `middle` 之前，且有纠正告警
* 压缩类瓦片零收益时必须跳过（不能被"免费"救活——那会选中一个什么都不做的瓦片）

## 13. 复现

```bash
python3 -m helix.tools.verify_gain_model            # 预测 vs 实测对账（24 条真实请求）
```

---

# 第三轮：落地位与两级前缀缓存（`Placement`）

第二轮把"收益可不可加"修好了，但**代价**那一侧还有同类问题：`breaks_prefix_cache`
是个手写布尔，而"破前缀"其实是三种完全不同的事。

## 14. 问题：`prefix_hash` 只能看见头部

`prefix_hash` 只哈希 `tools + pinned/system`。于是 `middle`（改写整段历史）在标定里
被算成**"不破前缀"**——可它把 11 万 token 的历史换成 1.6 万的新内容之后，
云端从**第一个历史 token** 起缓存就全失效了。代价侧被系统性低估。

反过来 `facts`/`plan`/`memory` 只在尾部追加，旧前缀原样不动，缓存**照样命中**，
却被"整段哈希变了"判成破缓存。两头都错。

## 15. 模型：`placement` + 两级缓存判定

### 15.1 落地位（与执行序正交）

| `Placement` | 含义 | 破头 | 破缓存 |
|---|---|---|---|
| `NONE` | 不改内容（DECIDE 标记类） | – | – |
| `APPEND` | 只在尾部追加 | – | **–** |
| `HISTORY` | 改写/删除历史单元 | – | **YES** |
| `HEAD` | 改 tools / system | **YES** | YES |

**这一列才是"破不破缓存"的结构依据**，手写布尔 `breaks_prefix_cache` 只作兜底。
执行序（`order_key`）负责"谁先跑"，落地位负责"缓存还能不能用"——两件事正交，
之前混在同一个排序键里。

实测声明：

```
middle / local / cloudsum / tools / tool_dedupe   → HISTORY（破头否，破缓存是）
scp / tools_off / shrink_tools / shrink_sys       → HEAD   （破头是）
facts / plan / memory                             → APPEND （两级都不破）
prefix / cache / artifact / …                     → NONE
```

### 15.2 缓存能否复用 = "旧请求体是否仍是新请求体的前缀"

不是"哈希相等"。`ContextIR.is_prefix_of()` 用 `body_key()`（tools 头 + 各单元
`(kind, content)`）做序列比较：

* 尾部追加 → 旧前缀完整保留 → **缓存命中**（`facts` 从"破缓存"翻正为"不破"）；
* 中段改写 → 旧前缀被换掉 → 缓存全废（`middle` 被正确地判成"破缓存"）。

### 15.3 罚分基数是分段算的

```python
base = prefix_tokens                                   # HEAD：只毁头部
if placement is Placement.HISTORY:
    base += history_tokens                             # HISTORY：连历史一起毁
penalty = base × (1 − 1/cache_weight) / horizon        # horizon 仍按一次性代价摊薄
cache_weight = 1 ⇒ penalty = 0                         # 没有前缀折扣就没有损失
```

这一条让"**改写历史**"和"**只改头部**"的代价差了一个量级，而这正好对应
云端前缀缓存的物理行为：改 tools 是从第 0 个 token 起失效，改历史只毁历史那段。

## 16. 校验工具又抓到一个真 bug：`tool_dedupe` 静默删掉所有工具

`tool_dedupe` 用 `ContextIR.from_messages(out)` 重建 IR——**漏传 `tools`**。
后果是 72 个 schema（≈1.6 万 token）被删干净，模型当场失去全部工具，
而账面反而显得"省了 1 万 token"。

暴露方式很偶然：它的 `prefix_after` 等于 `e3b0c44298fc1c14`，**空字符串的 SHA-256**。

修好后实测：`tool_dedupe` 的真实收益是 **+79 token**（此前记的 10,647 全是假账），
而且它破缓存 → 实际上永远不该选。这条已写进 `METAS` 的 note 里。

## 17. 修正后的完整实测（第二轮的两级判定）

| 瓦片 | 类型 | 净省 token | 破头 | 破缓存 | 耗时 ms |
|---|---|---|---|---|---|
| scp | form | 116,812 | YES | YES | 76.5 |
| middle | form | 116,644 | – | **YES** | 114.4 |
| local | form | 116,644 | – | YES | 110.7 |
| cloudsum | form | 116,644 | – | YES | 114.6 |
| tools | form | 26,810 | – | **YES** | 55.5 |
| shrink_tools | form | 9,859 | YES | YES | 46.7 |
| tools_off | form | 9,248 | YES | YES | 44.2 |
| tool_dedupe | form | **79** | – | YES | 71.1 |
| facts | fetch | −164 | – | – | 78.6 |
| plan / memory / shrink_sys / prefix / cache / … | – | 0 | – | – | 16–45 |

## 18. 模型校验：预测 vs 实测（24 条真实请求）

| 预设 | 加性预测 | 次模预测 | 实测 | 加性误差 | 次模误差 |
|---|---|---|---|---|---|
| compress | 116,644 | 116,644 | 116,644 | −0.0% | **−0.0%** |
| lean | 153,397 | 126,503 | 126,501 | +21.3% | **+0.0%** |
| chat | 125,897 | 125,892 | 125,892 | +0.0% | **+0.0%** |
| hybrid | 260,013 | 116,480 | 116,528 | +123.1% | **−0.0%** |
| frugal | 143,454 | 116,644 | 116,637 | +23.0% | **+0.0%** |

**五个预设全部吻合到 0.0%。** 这是这套模型第一次做到"预测即实测"。

## 19. 一个必须说清的结论：压缩与前缀缓存是互斥的

把落地位和缓存折扣放在一起，会得到一个反直觉但重要的结论：

在 `cache_weight=10`（命中按 1/10 计价）下，**改写历史等于用"放弃缓存折扣"
换"少发 token"**。两者量级相同（历史规模 × 0.9 的罚分 vs 省下的 token 数），
所以：

* **冷请求**（缓存必然 miss）：`middle` 压倒性划算（省 91%）；
* **热请求**（长会话、缓存稳定命中）：`middle` 几乎只是把折扣换成了等量的 token 节省；
  真正稳赚的是 `APPEND` 类（`facts`/`plan`/`memory`：零破前缀）与 `shrink_tools`
  （一次性冷启动后摊薄）。

也就是说：`compose` 在"这会话还能跑几轮"（`prefix_horizon`）与
"缓存命中率"（`cache_weight`）两个参数下会给出**不同的答案**，而现在的模型
能把这两件事分开表达。这也是接入期最该先量的两个数。

## 20. 新增测试（14 条，总 901）

`helix/tests/test_sca_placement.py`：

* `NONE`/`APPEND` 前缀安全，`HISTORY`/`HEAD` 破前缀；手写布尔仍可兜底
* 每个内置瓦片都必须声明 `placement`（不允许"没声明 = 默认不破"）
* 声明必须与实测一致（会破缓存的瓦片不能声明成 `APPEND`）
* `middle` 的指纹是 `(prefix_preserved=True, cache_preserved=False)`
* `full_hash` 对中段改动敏感，`prefix_hash` 对 tools 敏感
* **回归**：`tool_dedupe` 不得清空 tools（`prefix_after != 空串哈希`）
* 罚分：`HISTORY` > `HEAD`；`cache_weight=1` 时零罚分；`APPEND` 永不付前缀罚

## 21. 复现

```bash
python3 -m helix.tools.verify_gain_model     # 预测 vs 实测：五个预设 0.0% 误差
python3 -m unittest discover -s helix/tests -t .   # 901 全绿
```

---

# 第四轮：量那两个"整个决策都压在上面"的参数

第三轮结束时留了两个配置常数：`sca_prefix_horizon = 8`、`cache_weight = 10`。
组合器的每一个决定都压在这两个数上，而它们都是拍的。这一轮把它们量出来，
并且发现"单一常数"这个形式本身就是错的。

## 22. `prefix_horizon`：从真实会话的生存曲线估

破前缀是**一次性**代价，所以摊薄轮数应该是"破一次之后还能受益几轮"。
从 34 条真实会话（2,770 个真实请求）估 `E[剩余轮数 | 已跑 t 轮]`：

| 已跑 t 轮 | 存活率 S(t) | 期望剩余 |
|---|---|---|
| 0 | 1.00 | 81.5 |
| 5 | 0.59 | 132.0 |
| 20 | 0.59 | 117.0 |
| 40 | 0.47 | 122.8 |
| 80 | 0.21 | 213.1 |
| 150 | 0.12 | 283.3 |
| 300 | 0.06 | 376.5 |

两个结论：

1. **越跑越长的会话占请求量的大头**：请求加权均值 198.6，会话级均值只有 40.2，
   中位 94。分布是双峰的——日常对话 ~35 轮，自治长跑 200–826 轮。
   任何单一常数都只能对一头。
2. **但对非幂等改写，这个数一点都用不上。**

## 23. 只有"幂等改写"才配摊薄（`TileMeta.amortizes`）

| 瓦片 | 第二轮应用的结果 | 新前缀是否稳定 | 摊薄轮数 |
|---|---|---|---|
| `shrink_tools` | 描述已截到 80 字 → 不再变化 | **稳定** | 96（会话剩余） |
| `shrink_sys` | 空白已归一 → 不再变化 | **稳定** | 96 |
| `tools_off` | 每轮都一致地剥 → 稳定 | **稳定** | 96 |
| `middle`/`scp`/`tools`/`tool_dedupe` | 压的是"整段历史"，历史每轮都在长 | **永不稳定** | **1** |

这条把第三轮的定性结论（压缩与前缀缓存互斥）变成了定量：非幂等改写的
一次性代价，实际上**每轮都在付**。

## 24. 净亏拒绝：收益与等效成本同单位，就不该买亏的

`gain` 与 `Cost.tokens` 都是等效 token，所以净收益 = `gain − cost`。
买一个净亏的瓦片只会消耗预算并减少净收益——严格劣于不买。

新增规则（**只对 FORM 生效**）：

```
跳过: 净亏（收益 9859 < 等效成本 14267.7 token；其中破前缀罚 14267.7）
```

为什么只对 FORM：

* DECIDE/CONTROL 的 `gain` 是**覆盖率/概率**（0..1），与 token 不可比；
* FETCH（`facts`/`plan`/`memory`）花 token 换的是**质量**（记忆召回、计划可见性），
  那笔账必须由覆盖率层（`capability`）算，不能拿 token 净收益判死。

顺手修掉两处**量纲错误**：

1. `penalty = max(731, base×lost)` 里的魔法下限 731（来自某次大前缀实测的
   经验常数）会让 400 token 的小请求付比整个提示还贵的罚分 →
   改为**纯比例** `base × lost`；罚分永远不该超过提示本身的价值。
2. `scp` 原来标成 `HEAD`（只罚头部），但它是**整段替换**（含 system）→
   新增 `Placement.ALL`，罚分基数 = 前缀 + 历史。修之前 `scp` 比 `middle`
   便宜 8 倍，靠低估成本赢下同一个互斥组。

## 25. 临界点：压缩到底在什么价格下才划算

`break_even_cache_weight(meta, ...)` 解出临界折扣倍数：

```
gain = base · (1 − 1/w) / H   ⇒   w* = 1 / (1 − gain·H / base)
```

真实中位请求（ctx 127,583 / 前缀 15,853 / 历史 111,730）上：

| 瓦片 | 收益 | 临界 `w*` | `w=10` 时 |
|---|---|---|---|
| `middle` | 111,060 | **7.72** | 净亏 |
| `scp` | 111,220 | **7.80** | 净亏 |
| `shrink_tools` | 9,859 | ∞（摊薄后） | **划算** |
| `tools_off` | 9,248 | ∞（摊薄后） | **划算** |

**DeepSeek 的 w 正好是 10 > 7.8，所以在热缓存上压缩历史是净亏的**；
换成一个缓存不打折的 provider（w=1）则是纯赚 11 万。

## 26. 冷热必须分开算：命中率折算

同一个请求，命中率不同，正确答案相反：

| 命中率 | 有效折扣 `w_eff` | 选中的业务瓦片 | 组合收益 |
|---|---|---|---|
| 0% | 1.0 | scp, shrink_tools | **121,079** |
| 30% | 3.7 | tools_off, scp, shrink_tools | 121,079 |
| 50% | 5.5 | tools_off, scp, shrink_tools | 121,079 |
| 70% | 7.3 | tools_off, scp, shrink_tools | 121,079 |
| **80%** | **8.2** | tools_off, shrink_tools | **9,859** |
| 100% | 10.0 | tools_off, shrink_tools | 9,859 |

翻转点落在 70%–80% 之间，与 `w* = 7.72`（对应命中率 74.7%）完全吻合。
**两侧收益差 12 倍**——所以 `sca_cache_hit_rate` 是接入期最该先量的数，
比任何瓦片的 gain 都重要。

实现：`w_eff = 1 + (w − 1) · 命中率`（`NOMINAL_CACHE_WEIGHT = 10`，
`GatewayConfig.sca_cache_hit_rate` 默认 0.8）。

## 27. 当前 901 个测试全绿；三处被修正的旧测试

旧测试里有三条断言的是"预算够就买"，即使净亏——那是旧模型（只有预算约束、
没有净收益比较）。已按修正后的口径重写，并在 docstring 里写明为什么：

* `test_zero_gain_paid_tile_is_pure_loss_and_skipped`：理由由"只花预算"改为"净亏"
* `test_book_free_but_effectively_expensive_tile_is_skipped`：陪衬瓦片改成净正
* `test_big_prefix_makes_breaking_tile_unaffordable`：罚 1800 > 收益 371 →
  预算再宽也跳过
* `test_prefix_break_penalty_uses_prefix_size`：不再断言 731 下限，改为纯比例

## 28. 下一步（明确的空白）

1. **实测命中率**：`sca_cache_hit_rate` 现在是 0.8 的估计值，而决策对它极度敏感。
   做法：对上游同一个 prompt 连发两次，看 usage 里有没有
   `prompt_cache_hit_tokens` / `cache_read_input_tokens`；若有，就能直接量。
2. **质量轴**：`facts`/`plan`/`memory` 现在被 token 目标判死。需要一个
   "覆盖价值 vs token"的双目标（`capability.select_guards` 已有覆盖度模型，
   但还没和 compose 的目标函数接起来）。

---

# 第五轮：命中率不是估的，是量的

第四轮把命中率留成 0.8 的估计值，而它两侧收益差 12 倍。这一轮直接问上游。

上游（`chat.duoyuanx.com/codex/v1`，`deepseek-v4.1-flash`）的响应里带
`usage.prompt_tokens_details.cached_tokens`，所以命中率可以**直接读**。

工具：`helix/tools/probe_cache.py`（**必须每次换 nonce**，见下面的坑）。

## 29. 实测（干净一轮，nonce 在 system 开头保证冷启动）

| 场景 | prompt | cached | 命中率 | 尾巴 |
|---|---|---|---|---|
| 冷启动（首轮） | 2,058 | 0 | 0.0% | 2,058 |
| 正常多轮（尾部长长） | 2,237 | 2,048 | 91.6% | 189 |
| 再下一轮 | 2,249 | 2,176 | 96.8% | 73 |
| 同一 prompt 再来 | 2,249 | 2,176 | 96.8% | 73 |
| **只在尾部追加记忆块** | 2,258 | 2,176 | **96.4%** | 82 |
| **历史压成一句摘要** | 1,957 | 0 | **0.0%** | 1,957 |
| 摘要版再发一次 | 1,957 | 1,920 | 98.1% | 37 |

### 三条结论

1. **尾部追加不打断缓存**：追加记忆块时 `cached` **一个都没掉**（2,176 保持）。
   `facts`/`plan`/`memory` 的 `APPEND` 落地位是对的，它们真的免费。
2. **改写历史必然打断缓存**：把历史压成一句摘要后 `cached` **归零**。
   `middle`/`scp` 每轮重新压缩 → 新前缀永不稳定 → 一次性代价每轮都在付。
   这正是第三、四轮"压缩与前缀缓存互斥"的实证。
3. **命中率有天花板**：稳定多轮收敛到 **≈96.8%**，因为尾部恒定有 63–82 token
   未命中（与 **64 token 块粒度**一致）。所以上限是 `1 − 64/prompt_tokens`：
   中位请求（12.7 万 token）≈ **99.95%**，小请求（2 千 token）≈ 96.8%。

所以 `sca_cache_hit_rate` 默认改为 **0.97**（实测；对长 prompt 偏保守）。

## 30. 一个实验方法的坑（值得记下来）

第一次跑时 `turn6`（改写历史）显示 **98.6% 命中**——看起来"改写历史也不破缓存"，
与第一轮的 0% 完全矛盾。原因是：**上一次跑已经发过一模一样的摘要 prompt**，
它还在云端缓存里。

修法：每次运行把随机 `nonce` 放进 **system 开头**，让整段前缀全新。
这也是为什么这个实验必须做成工具而不是手敲——顺序与历史依赖太容易出错。

## 31. 对决策的实际影响

命中率 0.97 → `w_eff = 1 + 9×0.97 = 9.73`，仍高于 `middle` 的临界点 `w* = 7.72`。
所以在这个 provider + 这个工作负载上：

**不要压缩历史；只做「幂等 schema 改写」（摊薄后成本 148.6）+「尾部追加」。**

换成缓存不打折的 provider（`w = 1`）则相反：压缩历史纯赚 11 万 token。
同一个请求，两个 provider 的正确答案相反——这就是为什么这个参数必须实测。

## 32. 复现

```bash
set -a; . /root/.helix_cloud.env; set +a
python3 -m helix.tools.probe_cache            # 每次自动换 nonce
python3 -m helix.tools.verify_gain_model      # 预测 vs 实测（五预设 0.0%）
python3 -m unittest discover -s helix/tests -t .   # 901 全绿
```

---

# 第六轮：质量瓦片的正确位置（词法序双目标）

到第五轮为止，`facts` / `plan` / `memory` 是**一个都选不上**的：

| 瓦片 | gain | 成本 | token 口径 |
|---|---|---|---|
| `facts` | −164 | 20 | 净亏 |
| `plan` | 0 | 17 | 净亏 |
| `memory` | 0 | 120 | 净亏 |

它们花 token 换的是**质量**（事实在场、计划可见、记忆召回），在 token 目标下
永远净亏。这是模型的表达力问题，不是这些瓦片没用——实测证据：只问"代号"时，
不带记忆历史的本地模型能答出 `AURORA-7731`，靠的就是这类瓦片。

## 33. 为什么不给质量编一个 token 汇率

最容易想到的做法是给 `TileMeta` 加一个 `quality_value`，再把
"1 单位覆盖率 = X token"当成系数塞进同一个标量目标。**这是错的**：

* X 谁答都是拍。硬编之后，所有"该不该花这 120 token 换记忆"的结论
  都建立在这个拍出来的数上，而这个数从来没被测量过；
* 更糟的是它会把两种不可比的量混成一个数，之后**无法单独检验任一边**。

## 34. 做法：词法序（lexicographic）双目标

```
第一目标：满足 required 覆盖率下限        ← 新增 `sca/assurance.py`
第二目标：在**剩余**预算下最大化 token 净收益  ← `compose`（不变）
```

字典序处理多目标的直接好处：**不需要汇率**，两级各用本来的单位
（覆盖率 / 等效 token），而且"为保证肯花多少 token"变成一个**显式的预算切分**
（`sca_assurance_budget`），不再是藏起来的系数。

与 `capability.select_guards` 的分工（那模块 docstring 早就写明是"两条独立路径"）：

| 层 | 管什么 | 单位 |
|---|---|---|
| `capability.select_guards` | 收窄**能力边界**（哪些操作允许） | 能力项数 |
| `assurance.select_assurance` | 补**上下文覆盖**（哪些信息必须在提示里） | 覆盖率 |
| `compose` | 压 **token** | 等效 token |

覆盖率是单调次模（每个能力取已选集合里的最大覆盖率），所以按
`覆盖率增量 / token` 贪心得 `(1−1/e)`，带预算的基数版本约 `(1−1/e)/2`
（Khuller–Moss–Naor 1999）。

## 35. 声明

| 瓦片 | 保证的能力 | 覆盖率（可靠性） | 成本 |
|---|---|---|---|
| `facts` | `facts_present` | 0.6 | 20 |
| `plan` | `plan_visible` | 0.5 | 17 |
| `memory` | `recall` | 0.7 | 120 |

覆盖取 **max 不相加**：两个瓦片都保证同一能力时，覆盖率不能叠成 1.2。

## 36. 真实中位请求上的两级切分

预算 512 token、命中率 0.97（`w_eff = 9.73`）：

```
第一层（token）：用掉 296/512，选中 tools_off + shrink_tools
                facts/plan/memory 没有（token 口径下确实净亏）
第二层（覆盖）：剩余 216 → 选中 facts(20) + plan(17) + memory(120) = 157
                覆盖 recall 70% / facts_present 60% / plan_visible 50%
```

两层互不重复记账：第一层只算 token，第二层只算覆盖率，第二层花掉的 token
从**剩余预算**里出。所以"为了保证肯花多少"是可见的、可调的。

预算紧张时的行为也是显式的（早先 512 总预算被 compose 吃掉 409 之后）：

```
memory: 跳过: 覆盖 ['recall'] 需 120 token > 保证层剩余预算 102.828
```

## 37. 新增测试（13 条，总 914）

`helix/tests/test_sca_assurance.py`：

* 没有 `required` → 一个都不选（保证层默认不动任何东西）
* 只选声明了必需能力的瓦片；没声明的永不入选
* 预算不够 → 明确理由（"需 X token > 剩余预算 Y"），且不记账
* 密度 = 覆盖率/token：便宜的先上；零成本瓦片密度 ∞ 最先上
* **覆盖率取 max 不相加**（0.6 与 0.5 同时保证 recall → 得 0.6，不是 1.1）
* 达标后不再为同一能力多花 token；达不到下限时进 `unmet` 并给出"未达标"理由
* 内置三瓦片的 `assures` 声明齐全、覆盖率 > 0
* 网关把保证层结论写进 `sca_stats["assurance"]`（可观测，不静默）

## 38. 复现

```bash
python3 -m unittest discover -s helix/tests -t .   # 914 全绿
```

## 39. 下一处空白

`unmet` 目前只报告不补救。真正的"保证"应该是：若覆盖率达不到下限，
就**升级路由**（走本地大模型 / 拒绝回答 / 先补检索），而不是硬着头皮发出去。
这是 `deepcontrol` 四档里"降级"该接的地方——现在 `enforce` 只处理路径与工具，
还没接上下文覆盖这条线。

---

# 第七轮：覆盖率不达标时不许硬发（升级链）

第六轮把覆盖率算出来了，但它**只是报警**：请求照样发给云端。一个明知上下文
不够的回答比慢一点更糟——模型会自信地编。这一轮把 `unmet` 接进降级链。

## 40. 四个动作

| 动作 | 做什么 | 代价 |
|---|---|---|
| `ignore` | 记录后照发 | 质量风险自担（旧行为） |
| `widen`（默认） | 扩大保证层预算再选一轮 | 多花 token，最多 1 轮 |
| `local` | 不发云端，改走本地 | 质量换速度；本地更懂本地上下文 |
| `refuse` | 拒发云端，返回"缺哪项能力" | 用户看到失败，但不会看到编造 |

**为什么默认不是 `refuse`**：覆盖率下限是**策略**而不是物理约束。
`recall` 0.6 只意味着"希望有六成把握能召回相关历史"，达不到也常常能答对；
默认强行拒绝会把可用性打没。所以默认是"先补救、补不上就照发并标记 `degraded`"，
严格与否交给 `sca_unmet_action`。

## 41. 实现要点

* `sca/escalation.py`：`EscalationPolicy.from_config()` + `decide(plan, ...)`
  是**纯函数**（进 stats、出动作），所以可单测、不碰网络。
* `widen` 的重试循环放在 `_apply_sca` 里，轮数上限
  `sca_assurance_max_widen_rounds`（默认 1）防止无限加预算。
* **拦截点必须在发上游之前**：`_run_cloud` 一进来就查 `sca_escalation.blocked`，
  `refuse` 直接返回明确失败（`上下文覆盖不足，拒绝发云端：…`），
  `local` 返回 `None` 交给已有的级联回退。绝不能"先花钱再拒"。
* 全程可观测：`sca_stats["assurance"]` 里有 `widen_rounds`/`coverage`/`unmet`，
  `sca_stats["escalation"]` 里有 `action`/`blocked`/`degraded`/`reason`。

## 42. 实测四种策略的行为（同一请求，预算 20、下限 0.9）

| 策略 | 保证层选中 | 覆盖 | 最终动作 | 拦下云端？ | `_run_cloud` 行为 |
|---|---|---|---|---|---|
| `ignore` | — | recall 0% | ignore | 否 | 照发 |
| `widen` | —（薪资 20→40 仍不够 memory 的 120） | 0% | ignore（degraded） | 否 | 照发但留痕 |
| `local` | — | 0% | local | **是** | 返回 `None` → 级联走本地 |
| `refuse` | — | 0% | refuse | **是** | 返回失败"缺少 recall" |

而默认预算充足时（500 token、下限 0.6）不会误伤：`recall` 覆盖 0.7 ≥ 0.6 →
`unmet` 为空 → 不升级、不拦。

## 43. 新增测试（14 条，总 928）

`helix/tests/test_sca_escalation.py`：

* 达标 → 不动，且**不算 degraded**
* `widen` 首轮给出 `budget × factor` 的新预算；超过 `max_widen_rounds`
  后降级为 `ignore` 并标记 `degraded`（不无限加钱）
* `local` / `refuse` 都 `blocked`；`refuse` 的理由里**必须点名**缺哪项能力
* 拼写容错：`reject`→refuse、`retry`→widen、未知值→**widen**（不能静默忽略）
* 网关：`refuse` 在发上游**之前**返回失败（`_run_cloud` 返回 `ok=False`）
* 网关：`local` 返回 `None` 让级联回退
* 网关：`widen` 真的重选了一轮（`widen_rounds == 1`，放大后 `memory` 入选）
* 网关：`sca_stats["escalation"]` 可读（action / blocked / reason）
* 预算充足时不误报未达标

## 44. 复现

```bash
python3 -m unittest helix.tests.test_sca_escalation -v   # 14 条
python3 -m unittest discover -s helix/tests -t .         # 928 全绿
```

## 45. 这条线还差什么

1. **`widen` 只会加预算**，真正的补救手段还有"换检索策略"（提高 `memory_top_k`
   或放宽相似度阈值）与"补一次工具调用"。现在只做了预算维度。
2. **`degraded` 没有出口**：标记写进了 stats，但响应里没有"本次回答上下文不足"
   的信号，用户侧看不到。若要用于可信度提示，需要在响应头/字段里透出。
3. `capability`（能力边界）与 `assurance`（上下文覆盖）仍是两条平行线，
   没有共享的"必需能力"声明——现在是两处配置各写一份。

---

# 第八轮：让"上下文不足"可被看见，并让补救真的有多条路

第七轮接上了升级链，但留下两个硬伤：`degraded` 只写进 stats（等于没告诉任何人），
以及补救手段只有"加预算"一条。这一轮都补上。

## 46. `degraded` 透出：三个通道

| 通道 | 内容 | 为什么需要 |
|---|---|---|
| 响应头 `X-Helix-Degraded: 1` | 是否降级 | 流式响应没有 JSON meta 可放，只能靠头 |
| 响应头 `X-Helix-Unmet` | 缺哪些能力 | 一眼看出缺 `recall` 还是 `plan_visible` |
| 响应头 `X-Helix-Coverage` | 各能力实际覆盖率 | 量化，而不是只有布尔 |
| JSON `_meta.assurance` | action / coverage / unmet / reason / widen_rounds | 非流式调用方能直接读结构化原因 |

实测（`refuse` 策略、预算 10、下限 0.9）：

```
HTTP 502
  X-Helix-Degraded: 1
  X-Helix-Unmet: recall
  X-Helix-Coverage: recall=0.00
  error: 上下文覆盖不足，拒绝发云端：覆盖未达标（recall=0%）→ 拒发，缺少能力：recall
  _meta.assurance: {"coverage":{"recall":0.0},"unmet":["recall"],"action":"refuse",
                    "degraded":true,"reason":"…"}
```

两个实现坑（都踩了）：

1. **拦结点必须在 `_build_body` 之后**——`sca_escalation` 是保证层在
   `_build_body` 内部算出来的，放在它前面检查时标记恒为 `None`，于是照发不误。
2. **失败响应原本会丢掉 `meta`**——`ChatResponse.to_dict()` 的失败分支只返回
   `ok/error/_routed`，于是"缺哪项能力"恰恰在最该被看到的错误对象里消失了。
   现在失败分支也带 `_meta`。

**正常响应不加任何诊断头**（只在 degraded/unmet 时加）：否则每条成功响应都多几个
header，抓包和日志全变噪音。

## 47. 补救链：先检索，后预算

```
REMEDY_RETRIEVAL  提高检索 k、重新取上下文（几乎免费）
REMEDY_BUDGET     扩大保证层 token 预算（实打实多花钱）
```

顺序有讲究：**先便宜后贵**。早期只有 `budget` 一种手段，于是"上下文不够"的唯一解
就是加钱——而真正缺的信息通常不在预算里，在**没被检索出来**里。

两种手段轮数上限按**手段数**算（`max_widen_rounds × len(remedies)`），
不是按"轮"：否则便宜的 `retrieval` 一旦应用就吃掉唯一一轮，`budget` 永远轮不到
（这个是实测踩出来的）。

## 48. 覆盖率必须由**证据**决定，不能是声明常数

原来的 `coverage_gain = 0.7` 是个声明：`memory` 无论有没有检索到东西都声称
"保证 70% 召回"。这一轮改成：

```
实际覆盖率 = 声明覆盖率 × 证据系数
evidence = {"recall": 1.0 if mem_text 非空 else 0.0}
```

于是：没检索到片段 → `memory` 贡献 0 → 不会被选中 → 触发升级 → 扩大检索 →
真的检索到了 → 证据变 1.0 → 覆盖率 0.7 → 达标。**这才是"补救"能生效的机制**，
否则检索扩大对覆盖率没有任何影响。

## 49. "预算不够"与"根本到不了"必须分开

`min_coverage` 是配置项，写错就会让系统**永久显示降级**，而没人会去查。
新增可达性计算：不看预算，只看有没有瓦片能保证它。

```
warnings: ["recall: 下限 90% 不可达（现有瓦片最高 70%）"]
achievable: {"recall": 0.7}
```

未达标理由也分开说：

```
未达标: 覆盖率 0% < 60%（保证层预算为 0）
未达标: 覆盖率 70% < 90%（下限不可达：现有瓦片最高只能到 70%——要么调低下限，要么加声明该能力的瓦片）
```

## 50. 实测：一条请求走完整个补救链（预算 400、下限 0.9）

```json
{"required": ["recall"], "selected": ["memory"], "coverage": {"recall": 0.7},
 "widen_rounds": 2, "remedies": ["retrieval", "budget"],
 "evidence": {"recall": 1.0}, "achievable": {"recall": 0.7},
 "warnings": ["recall: 下限 90% 不可达（现有瓦片最高 70%）"]}
```

读法：检索扩大 → 预算扩大 → `memory` 入选、覆盖 70% → 仍低于 0.9 →
**但 warnings 明确指出这是下限不可达**，而不是钱不够。

## 51. 测试（936 全绿，本轮 +8）

* 响应头映射（degraded/unmet/coverage），健康时不加头
* 失败响应保留 `_meta`
* `assurance_meta()` 内容完整（degraded / unmet / action / reason）
* 补救链按 retrieval → budget 顺序**都真的执行**
* 没开记忆（无证据）时 `memory` 不得声称能保证 recall
* 有证据时 `memory` 被选中且覆盖率 ≥ 下限
* 下限高于可达上限 → 报"不可达"warning，`achievable` 给出真实上限

## 52. 复现

```bash
python3 -m unittest helix.tests.test_sca_escalation -v
python3 -m unittest discover -s helix/tests -t .        # 936 全绿
```

## 53. 这条线还剩

1. `retrieval` 只会放大 `k`，还没做"放宽相似度阈值"和"跨会话检索"。
2. `degraded` 只到响应层，还没进**重试策略**（例如降级后是否该换更强的模型）。
3. `capability`（能力边界）与 `assurance`（上下文覆盖）仍各写一份"必需能力"声明。

---

# 第九轮：补救到底能松到什么程度（以及哪里是硬边界）

## 54. 检索补救：三个旋钮，一道底闸

`memory.retrieve` 的真实过滤是三层：

```python
sc >= min_score                       # 总分阈值（默认 0.05）
and relevance(query, text) >= min_relevance   # 相关度门禁（默认 0.02）
and overlap_chars(query, text) >= MIN_OVERLAP_CHARS   # 字面重叠 ≥ 2 字（**硬编码**）
```

`retrieve_text()` 原来只透传 `k`，现在把 `min_score` / `min_relevance` 也开了出来，
补救链会**三个旋钮一起松**（`k × factor`、`min_score = 0`、`min_relevance = 0`）。

## 55. 但 `overlap_chars ≥ 2` 不该被松——这是硬边界

实测：

| 查询 | 严格阈值 | 放宽阈值 | 结果 |
|---|---|---|---|
| `接口字段` | `''` | 命中 | 阈值确实是可调的 |
| `Zephyr-9917` | `''` | `''` | **零字面重叠，救不回来** |

第二行是关键：那道 2 字重叠是**防噪底闸**，松掉它不是"补救"而是"往上下文里塞
无关内容"。所以有一类失败——**记忆明明有、但和查询一个字都对不上**——任何阈值
放宽都救不回来，需要的是**别的机制**（语义/向量检索），不是更松的门槛。

把这个当成"再调调参数就能解决"是错的，所以补救链**故意不碰它**，并在测试里
把这条边界钉住（`test_zero_overlap_is_a_hard_floor`）。

## 56. `capability` 与 `assurance` 不该合并（调查结论）

原计划是把两处的"必需能力"声明合成一份。读完代码后判断**不该合**：

| 模块 | 它说的"能力" | 数据形态 |
|---|---|---|
| `capability.Capability` | **操作面**：可读写的路径、可连的 host、可执行的二进制、允许的系统调用、能否 fork | 路径/host/二进制集合 |
| `assurance.select_assurance` | **上下文覆盖**：本轮提示里必须出现哪些信息（`recall` / `facts_present` / `plan_visible`） | 覆盖率 0..1 |

一个是"进程能碰什么"，一个是"模型该知道什么"——不同轴、不同单位、不同失败后果
（前者是安全问题，后者是质量问题）。强行合并只会造出一个既不能判安全也不能判
覆盖的混合结构。

真正的毛病只是**命名撞车**（都叫 capability）。所以这一轮不动结构，
改为在配置注释里写明两个键的分工：

```
sca_assurance_required   ← 上下文覆盖（质量问题）
capability / invariants  ← 操作面收窄（安全问题，见 capability.py / deepcontrol）
```

## 57. 测试（938 全绿，本轮 +2）

* `retrieve_text` 的阈值是真旋钮：`min_relevance=0.99` 拦住，放宽后能取到
* 零字面重叠时**任何放宽都救不回来**（底闸不许松）——把这条件为设计约束钉住

## 58. 复现

```bash
python3 -m unittest helix.tests.test_sca_escalation -q   # 24 条
python3 -m unittest discover -s helix/tests -t .         # 938 全绿
```

---

# 第十轮：端到端冒烟（真调云端）——一次抓出两个 bug

前九轮都在做单点测量与模型修正，每个零件都有单测。但**单测绿 ≠ 整条链能答对**：
这一路已经因为接线问题踩过三个坑（IR 丢 tools、升级检查点放错位置、失败响应丢 meta），
全是"测试全绿、真实请求不对"。所以补一个真调上游的冒烟。

工具：`helix/tools/e2e_smoke.py`

## 59. 场景：把历史压掉，看记忆能不能把答案找回来

1. 会话第 1 轮：告诉网关代号 `AURORA-7731`（写进 L2 记忆）；
2. 第 2 轮：**只发一句问题**，不带任何历史（模拟历史已被 SCA 压掉的极端情况）；
3. 断言回答里出现那个代号。

用 `HELIX_DUMP_BODY=1` 可以看真正发出去的 body——这一条救了两命。

## 60. Bug 1：记忆检索命中"本轮提问自己"，把证据门禁架空了

第一次跑就失败（回答为空），dump 出来发现第 2 次请求的 messages 是：

```
[user] 项目代号是什么？只回复代号本身。
[user] ## 相关记忆
       - [user] 项目代号是什么？只回复代号本身。      ← 问题自己！
       - [user] 请记住：项目代号是 AURORA-7731，…
```

根因：`_build_body` 里是 **先 `add_turn`（写入本轮）→ 后 `retrieve_text`（检索）**，
于是本轮提问刚写进记忆就被检索回来。

危害不只是浪费 token：第九/八轮刚把覆盖率改成**证据驱动**
（`evidence["recall"] = 1.0 if mem_text else 0.0`），而"自己命中自己"会让
`mem_text` 永远非空——**证据门禁被架空**，`memory` 永远声称能保证 recall。
这属于那种"单测全绿、逻辑自洽、但物理上没意义"的错误。

修法：**先检索、后写入**。修完后 dump 里只剩真正的外部记忆：

```
[user] 项目代号是什么？只回复代号本身。
[user] ## 相关记忆
       - [user] 请记住：项目代号是 AURORA-7731，预算 5000 美元。
```

## 61. Bug 2：上游偶发"HTTP 200 + 空内容"，没有重试

第一次跑的第 2 轮，回答是 **空字符串**（不是错答，是空）。上游偶发这样返回，
网关把它当成功直接交给用户——等于失败但看不出来。

修法：云调用拿到 `ok=True` 但内容为空（`strip()` 后为空）时**重试一次**，
并记 `stats.empty_retry_count`。这不是网关的错，但把它当成功就是网关的错。

## 62. 修完连跑三次

```
① 记录轮 5115ms 回复='已记录'  ② 追问轮 2244ms 回复='AURORA-7731'  记忆召回 ✅
① 记录轮 3109ms 回复='已记录'  ② 追问轮 2601ms 回复='AURORA-7731'  记忆召回 ✅
① 记录轮 3077ms 回复='已记录'  ② 追问轮 4709ms 回复='AURORA-7731'  记忆召回 ✅
```

链路自检同时输出：`SCA 已应用=True`、保证层 `选中=['memory'] 覆盖 0.7 证据 1.0`、
`升级 action=ignore degraded=False`、瓦片 `memory,artifact,prefix,throttle,…`。

## 63. 这条 E2E 的价值定位

它不改任何模型，只回答一个单测回答不了的问题：**"这套东西真能答对吗"**。
两次运行（修前/修后）抓出两个 bug，都是核心链路而不是边角：

* 一个让"证据驱动的覆盖率"变成自欺；
* 一个让空回答静默通过。

建议以后每次动 SCA/记忆/保证层都跑一次：

```bash
set -a; . /root/.helix_cloud.env; set +a
python3 -m helix.tools.e2e_smoke            # 真调云端，约 5–8 秒
python3 -m unittest discover -s helix/tests -t .   # 938 全绿
```

---

# 第十一轮：把"两处各写一份声明"变成启动期校验

第九轮的调查结论是 `capability`（操作面：路径/host/二进制/系统调用）与
`assurance`（上下文覆盖：`recall`/`facts_present`/`plan_visible`）**不该合并**——
不同轴、不同单位、不同失败后果。

但"两处各写一份"的真实风险不是结构重复，而是**不一致**：配置里声明了一个
没有任何瓦片能保证的能力，系统就会永久降级，而没人知道为什么。
所以解法不是合并结构，而是**让不一致无法悄悄存在**：

```python
# GatewayConfig.validate()
sca_assurance_required 里的 ['nonexistent_cap'] 没有任何瓦片声明能保证
（现有：['facts_present', 'plan_visible', 'recall']）——这会导致永久降级
```

同时补上三个此前没校验的字段：`sca_assurance_min_coverage`（[0,1]）、
`sca_unmet_action`（四个枚举值）、`sca_cache_hit_rate`（[0,1]）。

## 64. 本轮验收（目标四项）

| 目标 | 证据 |
|---|---|
| ① `degraded` 透出到响应 | 响应头 `X-Helix-Degraded/Unmet/Coverage` + JSON `_meta.assurance`；失败响应也保留 `_meta`（此前会丢）；测试 `DegradedExportTest` 5 条；实测 HTTP 502 三头齐全 |
| ② 补救多维 | `REMEDY_RETRIEVAL`（放大 k + `min_score`/`min_relevance` 清零）→ `REMEDY_BUDGET`；按手段数计轮；测试 `test_widen_applies_both_remedies_in_order` / `test_thresholds_are_real_knobs` |
| ③ 声明一致性 | 不合并结构（有据：两条轴不可比），改为启动期校验 + 运行期 `achievable`/`warnings`；测试 `ConfigConsistencyTest` 6 条 |
| ④ 全绿 + 可复现 + 实测 | **944 测试全绿**；十轮文档 1,100+ 行均带实测表；`probe_cache` / `verify_gain_model` / `e2e_smoke` 三个可复现工具 |

## 65. 复现

```bash
python3 -m unittest discover -s helix/tests -t .        # 944 全绿
set -a; . /root/.helix_cloud.env; set +a
python3 -m helix.tools.e2e_smoke                        # 真调云端，记忆召回通过
```

---

# 第十二轮：基准跑出三个真 bug + 一个量纲错误

做端到端三指标基准（质量/延迟/token，长短两档）时，暴露的问题比前面十一轮加起来还硬。

## 66. Bug：判重只比 `(tool_name, args)`，静默删掉**不同的**输出

`toolcache.dedupe` 的 docstring 写的是"同一请求里第二次出现的**相同**工具输出"，
但实现只用 `fingerprint(name, args)` 判重，**从不比较内容**。

等于假设"同名同参 = 同结果"。这个假设是错的：`read_log` 读不同时间段、
`bash ls` 在文件变化后重跑，参数一样而内容完全不同。

实测代价：基准长任务的 6 段不同日志被压成 1 段，needle 正好在被吞掉的那段里，
**长任务质量从 100% 掉到 0%**，而且 `tiles` 里一个瓦片都没跑——因为它藏在
`_build_body` 末尾那段"工具去重"里，不在 SCA 管线里，看起来像"什么都没干就错了"。

修法：`seen` 里记录首次出现的**原文**，只有内容完全相同才替换成省略标记。
回归测试 3 条（同参不同内容不许删、同参同内容仍删、短片段的保留）。

## 67. Bug：推理模型把 `max_tokens` 吃光 → content 为空

被测模型是推理模型（`completion_tokens_details.reasoning_tokens` 非零）。
`max_tokens=48` 时 reasoning 就吃满了，content 直接是空字符串。

这在基准里表现为"压缩后质量 0%、4 条空答"，差点被误判成"压缩破坏了质量"。
网关侧之前的"空内容重试一次"也没用——同参数重试永远还是空。

修法两处：

* 基准：`max_tokens=512`；
* 网关：检测 `completion_tokens >= max_tokens` 这个**烧满**信号后，
  自动把 `max_tokens` 放大（×4，上限 1024）再试一次，记
  `stats.max_tokens_raised`。这是"根因不同、处理不同"：
  偶发空包 → 同参重试；烧满 → 必须放大。

## 68. 量纲错误：机会成本被塞进购买预算

`sca_token_budget` 默认 512，而长上下文上"破前缀缓存"的机会成本约 10 万 token。
把两者放进同一个预算检查，结果就是**组合器在默认配置下什么都选不了**——
基准里 `sca` 变体在长任务上一个瓦片都没跑（`tiles` 只剩免费的标记类），
看上去像"SCA 失效"。

根因是把两种钱混成一个口袋：

| 口径 | 含义 | 该进哪里 |
|---|---|---|
| 账面消耗 | 真多花出去的 token | **购买预算**（`remaining_tokens`） |
| 机会成本（破前缀罚） | 本来能省下的折扣没了 | **净收益比较**（gain vs 等效成本） |

修法：

* `_budget_reject` 只看 `meta.cost.tokens`（账面）；
* 净收益比较仍用等效成本（含罚）；
* `_take` 从预算里扣账面成本；
* `Selection.book_tokens` 单独暴露账面消耗，调用方算"还剩多少预算"必须用它。

修完后同一个真实请求（预算 512）：

```
命中率  0%（冷）→ 选中 scp + shrink_tools，收益 121,079，账面扣 0
命中率 97%（热）→ 选中 tools_off + shrink_tools，收益 9,859，账面扣 0
```

也就是说组合器第一次在默认预算下**真的会动了**，并且冷热给出不同答案。

## 69. 质量门禁：把实测事实丢失率写进目标函数

长任务实测（needle 埋在上下文 40% 位置，n=6，每变体）：

| 瓦片 | 质量 | prompt token |
|---|---|---|
| `scp` | **6/6** | **76** |
| `middle` | 0/6 | 21,122 |

组合器原来只按 token 选，于是选了 `middle`——**省得不够多，而且全错**。

新增 `TileMeta.fact_loss`（实测事实丢失率）与 `sca_max_fact_loss`（默认 0.3）：

* 期望收益 = 收益 × (1 − 丢失率)，直接进目标函数；
* 丢失率超过上限的瓦片**直接跳过**（理由："丢了事实的压缩不算省，用户得重问"）；
* `fact_loss = 1.0` 的瓦片期望收益恒为 0，任何门禁下都不选（这是定义，不是副作用）。

## 70. 测试

本轮新增 11 条（总 952 全绿）：判重内容相等 3 条、质量门禁 4 条、
预算/机会成本分离 3 条、以及基准工具自身的冒烟。

## 71. 复现

```bash
python3 -m unittest discover -s helix/tests -t .            # 952 全绿
set -a; . /root/.helix_cloud.env; set +a
python3 -m helix.tools.bench_e2e --per-bucket 6 \
        --json helix/data/reports/bench_e2e_final.json      # 冷缓存
python3 -m helix.tools.bench_e2e --per-bucket 6 --warm-cache \
        --json helix/data/reports/bench_e2e_warm.json       # 热缓存（多轮）
python3 -m helix.tools.bench_report \
        --json helix/data/reports/bench_e2e_final.json \
        --out helix/docs/BENCH-RESULTS.md
```

---

# 第十三轮：给基准加阳性对照（证明它能区分"无损"和"丢事实"）

## 72. 为什么需要对照

看到 `middle` 长任务 0% 时，有两种可能：

1. 它真的把中段事实压没了（模型/瓦片的问题）；
2. **基准或实现有 bug**（比如判重误删、任务构造错）。

没有对照就分不开，而这两种情况的处理方式完全不同。

## 73. 做法：needle 埋尾部

压缩类瓦片一般保留"头（system/首条）+ 尾（最近几条）"，丢中段。所以把 needle
埋在**尾部**就是一个"应该无损"的阳性对照：如果连它都被压丢，那是 bug 不是代价。

新增 `control` 桶（6 条，约 1.8K token/条），结果：

| 变体 | 冷缓存 | 热缓存 |
|---|---|---|
| 直传 | 100% | 100% |
| SCA auto | **100%** | 100% |
| middle | **100%** | 100% |
| SCP | **100%** | 83% |

**对照组里 `middle` 是 100%**，而它在长任务（needle 埋中段）上是 0%——
这一对数字才是有效的证据：不是"压缩一律坏"，而是"压掉了中段"。

## 74. 对照顺手抓出 SCP 的真实弱点

全量统计 `scp` 的 48 次调用：**46/48 ≈ 96%**（冷 24/24、热 22/24）。
漏抽时模型回答「无法确定」——是**老实说不知道**，而不是编一个编号。

这条要如实写进报告：SCP 的事实表抽取不是 100% 可靠，约 4% 漏抽。
它仍然值得用（96% 正确 + 1.6 万 token → 76 token），但不应被当成"无损压缩"。

## 75. 复现

```bash
python3 -m helix.tools.bench_e2e --per-bucket 6 \
        --json helix/data/reports/bench_e2e_v2.json
python3 -m helix.tools.bench_e2e --per-bucket 6 --warm-cache \
        --json helix/data/reports/bench_e2e_warm_v2.json
python3 -m helix.tools.bench_report \
        --json helix/data/reports/bench_e2e_v2.json \
        --warm-json helix/data/reports/bench_e2e_warm_v2.json \
        --out helix/docs/BENCH-RESULTS.md
```

---

# 第十四轮：n=12、置信区间、以及"短任务反而更慢"的追查

## 76. 样本量与置信区间

n=6 时 `6/6 正确` 报成 "100%" 是不诚实的——Wilson 95% 区间是 **61%–100%**。
所以这一轮：

* 把样本量提到 **n=12/桶**（144 次真实调用）；
* 报告里所有比例都带 **Wilson 区间**，所有 p50 都带 **bootstrap 区间**。

对比 n=6 → n=12 之后更紧的区间：

| 指标 | n=6 | n=12 |
|---|---|---|
| 长任务直传 p50 | 4087（4041–5130） | **3878（3062–5307）** |
| 长任务 SCA p50 | 2566（2133–4612） | **2043（1942–2382）** |
| 质量 6/6 | 100%（61%–100%） | 12/12 → 100%（**76%–100%**） |

注意 n=12 时 `SCA` 的 p50 区间反而**收窄很多**（1942–2382），而直传的区间很宽
（3062–5307）——因为直传的耗时受缓存命中与否影响大，SCA 每次都发 76 token，稳定。

## 77. 追查："短任务上 SCA 更慢"

n=12 短任务：直传 p50 1741ms（1642–1990），SCA 2251ms（2188–2435），**区间不重叠**。

第一反应是"我们自己的开销变大了"。于是给 `_build_body` 埋了墙钟计时：

| 档位 | 本地构造成本（中位） |
|---|---|
| 短任务 | **10 ms** |
| 长任务 | **~100 ms** |

10ms 解释不了 500ms。真正的原因是**上游**：

* 直传发 2900 token，其中 **2816 命中云端前缀缓存** → 预填几乎免费；
* SCA 发 103 token，但**没有可复用前缀**（每次内容都是新的）→ 走完整请求路径；
* 小 prompt 仍要付固定的排队/调度开销，这部分不随 token 数线性下降。

所以短任务上是**真实的取舍**：省 91.5% 计费 token ↔ 多花 0.3–0.5 秒。
长任务则两头都赢（省 99.4% + 快 1.8×）。

## 78. 据此加了取舍开关

```python
sca_min_context_tokens: float = 0.0   # 0 = 不跳过；8000 = 短问答直接不走 SCA
```

判断用 `ir.context_tokens`（真实 token，不是字符近似），跳过时在
`sca_stats` 里留 `{"skipped": "short-context", "context_tokens": …, "floor": …}`
——不静默。测试 4 条。

## 79. 基准可续跑（长跑被挂起过）

第一次跑 n=12 时进程跑了 4 小时却只完成 26 次调用——**设备空闲时进程被挂起**。
长基准不可能一口气跑完，所以加了：

* `--resume`：读已有 JSON，跳过已完成的 `(task, variant)`，追加新行；
* `--max-calls N`：每批最多跑 N 次就落盘退出。

于是 n=12 的 144 次调用是分 10 批攒出来的，每批 60–90 秒。这个能力对手机上的
长任务基准是必需的，不是锦上添花。

## 80. 复现

```bash
set -a; . /root/.helix_cloud.env; set +a
# 分小批攒满 n=12（每批 10 次，可重复执行直到补齐）
for i in 1 2 3 4; do
  python3 -m helix.tools.bench_e2e --per-bucket 12 --resume --max-calls 10 \
          --json helix/data/reports/bench_e2e_n12.json
done
python3 -m helix.tools.bench_report \
        --json helix/data/reports/bench_e2e_n12.json \
        --warm-json helix/data/reports/bench_e2e_warm_v2.json \
        --out helix/docs/BENCH-RESULTS.md
```

---

# 第十五轮：本地对照（micro 桶）——本地压缩是为了省**时间**

## 81. 先算可行性，再动手

本地吞吐实测：**预填 7.5 tok/s、生成 3.76 tok/s**。据此：

| prompt 规模 | 仅预填 | 能否测 |
|---|---|---|
| ~300 token | ≈ 40 s | 可测 |
| ~2,900 token | ≈ 6.5 min/次 | 勉强 |
| ~124,500 token | **≈ 4.6 小时/次** | **不可测** |

长任务基准每组 48 次调用 → 本地要 **9 天**。所以长任务的本地对照
**不是漏测，是算力上不可能**。这条先写进结论，避免被误读成"本地也测了长任务"。

## 82. 实测结果（micro，n=4，同一批可判定任务）

| 变体 | 质量 | p50 | prompt token | 相对本地裸跑 |
|---|---|---|---|---|
| 云端直传 | 4/4 | 2,099 ms | 477 | — |
| 本地裸跑 | 4/4 | **87,539 ms** | 640 | 1.0× |
| **本地 + SCA** | 4/4 | **4,231 ms** | **61** | **≈20.7×** |

* 本地裸跑一次 **87–90 秒**，云端 2 秒——差 40 倍。裸跑本地**不能**用在交互路径。
* 加上 SCA（SCP 帧）后 prompt 从 640 → **61 token**，预填从 ~85 s 塌到 ~4 s，
  质量保持 4/4。

**这就是本地侧的核心结论**：云端压缩是为了省钱，本地压缩是为了省时间——
同一套机制，两个理由。

## 83. 踩的两个工具坑（都是"数字看起来像结论"）

1. **两端 `max_tokens` 必须不同**。云端是推理模型，给 48 时 reasoning 吃满、
   content 为空 → 看起来像"云端在 micro 任务上只有 50% 正确率"；
   本地生成只有 3.76 tok/s，给 512 会让每次调用两分钟。
   现在分成 `--max-tokens-cloud 512` / `--max-tokens-local 64` 两个参数。
2. **`pkill -f bench_local` 会把执行它的 shell 自己杀掉**（命令行里含该字符串），
   表现是"工具没启动、日志文件没生成"。清理进程要按 `ps -eo pid,comm` 精确匹配。

## 84. 复现

```bash
set -a; . /root/.helix_cloud.env; set +a
python3 -m helix.tools.bench_local --per-bucket 4 --threads 2 \
        --variants cloud,local,local_sca --json helix/data/reports/bench_local.json
```
