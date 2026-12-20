# 瓦片代数：瓦片 = 数据结构 + 算法（重写前的理论骨架）

> 结论先行：**"自由组合瓦片"不是配置系统的花活，它是一个在类型化上下文图上做预算子模最大化的问题。**
> 之前那版把瓦片实现成布尔开关（`if contains("tools") ...`），是把算法都塞进了一个 400 行的
> `applyTiles` 里；瓦片之间没有类型、没有前提条件、没有代价、顺序还写死。
> 重写要把它拆成 **IR（数据结构）+ 算子（算法）+ 组合器（优化）** 三层。

---

## 一、为什么现在的实现不算"自由组合"

dsh-ago 的 `applyTiles`（1594–1637 行）本质是：

```kotlin
if (effective.contains("tools_off")) out = stripToolsIfQuestion(out)
if (effective.contains("shrink_tools")) out = shrinkTools(out)
...
```

问题不在写法，在**模型**：

| 缺陷 | 后果 |
|---|---|
| 瓦片只是 `List<String>` 里的一个字符串 | 无法表达"这个瓦片需要什么前提" |
| 顺序硬编码在函数体里 | `custom` 只能选子集，不能排序；违反偏序时静默出错 |
| 没有代价字段 | `auto` 只能按长度查表，无法回答"这组瓦片在等效成本上是不是比那组更好" |
| 没有输出不变量 | 无法判断"这轮序列化有没有破坏上一轮的前缀" |
| 互斥关系只写在文档里 | `rule/local/cloudsum` 三个都压缩 middle，却没有任何机制防止同时开 |

---

## 二、数据结构：上下文不是字符串列表，是类型化图

```
ContextIR
├── units:  有序 Unit 序列（唯一的"真"数据）      ← 数组 + 稳定 id
│     Unit(id, kind, role, content, tokens, order, pinned, provenance)
│     kind ∈ {system, user, assistant, tool_call, tool_result, fact, plan, summary}
├── links:  tool_call_id ↔ tool_result_id        ← 图（邻接表），必须有配对清洗
└── derive: 派生节点 → 源节点集合                 ← 反向索引，用于解释"这段摘要来自哪几条"
```

三条设计约束：

1. **`pinned` 标记**：`system` 与最近 k 条必须 pinned。任何算子不得移动 pinned 节点的相对顺序
   —— 这是前缀缓存能命中的**结构保证**，不是约定。
2. **`links` 是图**：裁掉一条 `tool_result` 会让对应 `tool_call` 变成悬空引用（下游 API 直接 400）。
   配对清洗必须是一次**图遍历**，不是字符串匹配。
3. **`derive` 给摘要留出处**：`middle` 压出来的摘要节点要记录它覆盖了哪些 unit，
   否则 `compressVerify`（事实保真校验）无法判断"哪条事实丢了"。

---

## 三、算子：每个瓦片是一个有类型的函数

```python
class Operator(Protocol):
    name: str
    op_class: str        # SELECT | COMPRESS | EXTRACT | ANNOTATE | LAYOUT
    cost: TileCost
    def preconditions(self, ir: ContextIR) -> list[str]   # 空 = 可执行
    def apply(self, ir: ContextIR, params: dict) -> ContextIR
```

按算子的**代数性质**分类，这决定了它们能不能交换：

| op_class | 语义 | 代数性质 | 例子 |
|---|---|---|---|
| **SELECT** | 从 units 里选子集 | 幂等、单调、**与顺序无关** | `tools`（留最近 k 条）、MMR 选句 |
| **COMPRESS** | 用派生节点替换一个子图 | 幂等、**顺序敏感**（先压哪段影响结果） | `middle`、`local`、`cloudsum`、`shrink_sys` |
| **EXTRACT** | 往 IR 里加派生节点 | 幂等、可交换 | `facts`、`plan` |
| **ANNOTATE** | 不改内容，只挂元信息 | 幂等、可交换 | `cache`（标记可缓存）、`prefix`（标记稳定段） |
| **LAYOUT** | 决定序列化顺序 | **必须最后执行** | 尾部追加 `facts`/`plan` |

**可交换性直接决定组合器能不能并行/重排**：
- 同类 SELECT 之间可交换 → 可以合并成一次扫描
- COMPRESS 之间不可交换 → 必须定序（这就是 `TILE_ORDER_CONSTRAINTS` 的理论依据）
- LAYOUT 必须在所有内容算子之后

---

## 四、每个瓦片背后的数据结构与算法（这是"瓦片"的实质）

| 瓦片 | 数据结构 | 算法 | 复杂度 |
|---|---|---|---|
| `prefix` | 前缀区的**滚动哈希 / Merkle 路径** | 比较相邻两轮的稳定前缀哈希；不等则告警"缓存已失效" | O(1) 增量 |
| `cache` | HashMap + LRU 双向链表；**Count-Min Sketch**（4×4096，4-bit 饱和）；MinHash 签名 + LSH band 桶；向量 ANN | TinyLFU 准入 + LRU 淘汰；MinHash-LSH 候选生成；余弦 top1/top2 + margin 判据 | O(log n) / O(bands) |
| `tools` | 工具结果的**环形缓冲** | 保留最近 k 条完整，其余按字符上限截断 | O(n) 一次扫描 |
| `tools_off` | 关键词**自动机**（可退化为哈希集合） | 对最后一条 user 消息做意图判定：动作词命中则保留 tools | O(词表) |
| `middle` | **句子图**（邻接矩阵/稀疏边表）+ **倒排索引**（token → 句子集） | TextRank（图上幂迭代 PageRank，阻尼 0.85）× BM25（IDF + tf 饱和）× MMR（贪心子模选句）；再做 link 图清洗 | O(S²) 建图 + O(iter·S²) |
| `facts` | 有序字典 + 5 个**正则自动机** | 五类抽取（路径/标识/数值+单位/约束/决策）+ 包含关系去重 | O(文本长) |
| `plan` | **带衰减的优先队列**（堆 + 惰性衰减） | score *= exp(-Δt/τ)；字符集重叠 >0.82 视为重复 | O(log k) |
| `rule` | 同 `middle` | 同 `middle`（不含模型） | 同上 |
| `local` | — | 分块（≤4KB/块）+ 合并相邻块 + 逐块模型压缩 + 尾块并入 | O(块数 × 本地推理) |
| `cloudsum` | — | map-reduce：分块摘要 + 拼接 + 内容哈希缓存 | O(块数 × 云端) |
| `shrink_tools` | **JSON Schema 树** | 递归下降遍历，删 `description`，描述截 80 字 | O(schema 节点数) |
| `shrink_sys` | 行集合（hash set） | 空白归一 + 去空行 + 去重行 | O(行数) |

**看这张表就明白为什么"自由组合"必须建在类型上**：
`middle` 的输入必须是"句子序列"，输出是"派生摘要节点"；
`facts` 的输入是"全部文本"，输出是"派生事实节点"；
`plan` 的输入是全局状态，输出是"派生计划节点"。
**它们都能读同一个 IR，但写的位置不同** —— 这才叫正交。

---

## 五、组合器：选哪些瓦片，是一个预算子模最大化

### 目标

```
maximize  I(S)  =  保住的任务相关单元期望数
subject to Σ_{t∈S} cost_t ≤ B          （等效 token 预算）
           Σ_{t∈S} local_seconds_t ≤ L （本地时间预算，手机上是硬约束）
           preconditions(S) 成立
           互斥：|S ∩ {rule, local, cloudsum}| ≤ 1
```

### 为什么是子模

`I(S)` 是覆盖函数：每个瓦片覆盖一部分"会被浪费的上下文单元"（重复的工具输出、过期历史、
超长 system）。覆盖函数 **单调且子模**（边际收益递减）——`tools` 在已经有 `tools_off` 时
能覆盖的东西更少，这是典型的子模行为。

### 代价必须用"等效成本"，不是账面 token

文档实测的那张表就是代价函数：

| 瓦片 | 账面省 | 是否破前缀缓存 | 等效成本 |
|---|---|---|---|
| `lean` 组合 | 1102 → 账面 | 命中 896（81%） | **≈296** |
| `tools_off` | −371 | **命中 0** | **731** |

因为云端 prefix cache 命中部分按 **1/10** 计价（`PREFIX_CACHE_DISCOUNT = 0.1`），
**打破前缀缓存 = 放弃 10 倍折扣**。所以 `breaks_prefix_cache=True` 的瓦片要在代价里
乘一个 ≥10 的罚因子，否则优化器会选出一个账面更省、实际更贵的方案。

### 近似保证（诚实版）

| 约束 | 算法 | 保证 |
|---|---|---|
| 仅基数预算 | 贪心 | `1 − 1/e` |
| **划分拟阵**（互斥组选一个） | 贪心 | `1/2`；连续贪心 `1 − 1/e` |
| **背包**（token/时间） | 成本效益贪心 | `(1 − 1/e)/2` 量级 |
| 三项同时 | — | 上述最紧的那个 |

不吹"最优"——**这是个 NP-hard 问题，我们给的是带下界的近似**。

---

## 六、序列化不变量：前缀保持

组合器算出 IR 之后，序列化必须满足：

```
prefix_hash(turn_n)  ⊇  prefix_hash(turn_{n-1})
```

即上一轮的稳定前缀在本轮序列化结果里**仍是字面前缀**。这是缓存命中的充要条件。

实现上用**滚动哈希**在线维护：每次序列化同时输出
`{"prefix_preserved": bool, "prefix_hash": "...", "broke_at": index}`。
`broke_at` 必须能指到具体是哪一步算子破坏的（否则调不动）。

---

## 七、重写后的模块划分

```
helix/gateway/
├── ir.py          # ContextIR / Unit / Link / derive   （纯数据结构）
├── operators.py   # 12 个算子，每个 = 前提 + 算法 + 代价（纯函数）
├── compose.py     # 预算子模贪心 + 互斥 + 序列化计划
├── serialize.py   # IR → messages[] + prefix_hash
└── tiles.py       # 旧的瓦片名兼容层（把 "tools" 映射到 operators.ToolsOp）
```

**重写顺序（最后做，因为它是依赖最上层）**：
1. `ir.py` + `serialize.py`（先把数据结构和输出不变量钉死）
2. `operators.py`（12 个算子，先做 SELECT/EXTRACT 这类可交换的）
3. `compose.py`（贪心 + 代价 + 互斥，用真实代价表）
4. `tiles.py` 兼容层（保证现有配置不炸）

---

## 八、与两个项目的关系

| 来源 | 贡献 | 落到哪 |
|---|---|---|
| dsh-ago | 12 个瓦片的**语义与真机代价**、前缀缓存 81% 命中、`tools_off` 陷阱 | `operators.py` 的算法 + `TileCost` |
| dsh-ago | tool_call↔result 配对清洗、facts/plan 尾部追加 | `ir.Link` 图遍历 + `LAYOUT` 类 |
| **helix** | 子模/背包/拟阵的近似保证、覆盖率视角 | `compose.py` |
| **helix** | "必须报下界、不许只报点估计" 的纪律 | 组合器的收益估计要带置信区间 |
| **helix** | 确定性工件层（µs、零云端） | 作为 IR 的**第 0 层短路**，在组合器之前 |
