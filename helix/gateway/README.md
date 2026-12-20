# HELIX 网关

跑在手机上的 OpenAI 兼容 LLM 网关。前身是 Kotlin/Android 的 **dsh-ago**（项目仍在，但 GitHub 账号已丢失，
只能作为参考实现读取；代码在 `/root/repos/dsh-ago/`）。这里是 Python 重写版，**主项目**。

## 快速开始

```bash
cd /root/444

# 只起网关（不拉本地模型）
python3 -m helix.gateway --port 8137

# 起网关并拉本地 llama-server（默认选 1.5B，占位小、ctx 可给 1024）
python3 -m helix.gateway --port 8137 --start-engine

# 指定模型
python3 -m helix.gateway --port 8137 --start-engine --model Qwen3-1.7B-Q4_K_M.gguf
```

端点：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/chat/completions` | 主入口，OpenAI 兼容；额外支持 `force`/`cache`/`session`/`offload` |
| GET | `/v1/models` | 本地 gguf 列表 + `cloud` |
| GET | `/health` | 引擎状态 |
| GET | `/stats` | 全部计数器 + 模块装载情况 + 缓存/预算快照 |
| GET/POST | `/llm/config` | 读/改配置（非法配置返回 `ok:false` + `problems`） |
| GET/POST | `/llm/plan` | 共享计划（`add`/`clear`） |

## 六层管线

```
HTTP → ① 工件层（确定性规则，µs，$0）→ ② 缓存（精确/LSH/语义）
     → ③ 路由（预算 → SPRT → 预估输出长度）→ ④ 瓦片（上下文压缩，顺序可配）
     → ⑤ 执行（llama-server / 云 API）→ ⑥ 观测（计数器 + 可选 trace）
```

## 相对 dsh-ago 的修正（这是重写的理由）

我逐行读完参考实现（`LlmGateway.kt` 2517 行 + 4 个配套文件），以下 11 处是重写要解决的：

| # | 参考实现的位置 | 问题 | 本实现的处理 |
|---|---|---|---|
| 1 | `cacheGet` + `EmbeddingEngine.cosine` | 语义命中遍历全部条目、每条**重新 embed 两端**，是 HTTP 调用 → N=32 时每次未命中 **64 次往返** | `CacheEntry` 存向量，`put` 时算好；`get` 只在查询侧算一次 → **64 → 1** |
| 2 | `trimCacheLocked` / `clearCache` | 只删 `cache`，**从不删 `lsh`** → 索引无界增长（手机内存泄漏） | 所有删除走唯一入口 `_drop_locked()`，按 sig 摘桶、空桶即 `pop` |
| 3 | `cmIncrement` | Count-Min 计数**永不老化** → 三天前的热点压着今天 | 每 1000 次 put 或 600s 全体右移一位 |
| 4 | `SprtCascade.kt` + 网关单点调用 | `llr` **永不归零**，连续 5 次成功就永久 `ACCEPT_LOCAL` | `Sprite(decay=0.95)`：50 次成功后 **8** 次失败可翻回（参考实现需 20 次） |
| 5 | `decide()`(1117) vs `routeImpl()`(1708) | **两份路由**；流式那份绕过 Router/SPRT/bandit | 只有 `Router.decide()` 一份，流式/非流式共用 |
| 6 | 同上 | 用 `max_tokens ≤ 256` 当"交互级"代理 | `estimate_out_tokens(req)`：分类 8 / 抽取 48 / 问答 64 / 带工具 96 / 长文 160；`max_tokens` **只作上界 clamp** |
| 7 | `applyTiles`(1594) | 瓦片顺序**写死**；`custom` 只能选子集 | 注册表 + Kahn **稳定拓扑排序**，违反偏序时纠正并告警（9 个预设里 4 个被纠正过） |
| 8 | 同上 | 没有代价模型，`auto` 只能按长度查表 | `TileCost` + `compose()`：在等效成本预算下贪心选瓦片；能算出 `tools_off` 账面省 371 但**等效贵 +405** |
| 9 | `loadConfig`(1355) | 第 1373 行 `return` 是 `runCatching` 里的**非局部返回** → fresh install 时后面配置全跳过 | 单 JSON 文件 + 字段白名单 + 原子替换，无隐式短路 |
| 10 | `tileEnabled`(543) | 返回值**与参数无关**（`custom` 下对任意瓦片都 true） | 删掉；改为注册表查询 |
| 11 | 网关退出 | `start_new_session` 起的 llama-server 会变**孤儿进程** | `atexit` + SIGTERM/SIGINT/SIGHUP 清理（实测 1 → 0） |

另外修了 `server.py` 自己的一处语义 bug：SPRT 返回 `"continue"`（证据不足）时应该**保守升级**，
最初实现只在 `"escalate"` 时升级，把"证据不足"当成了本地可信。

## 模块划分

| 文件 | 行数 | 职责 |
|---|---|---|
| `contract.py` | 279 | 类型契约 + 瓦片代价表（`TileCost`/`TILE_COSTS`/`PREFIX_CACHE_DISCOUNT`） |
| `config.py` | 164 | 配置（JSON 持久化、字段白名单、原子替换） |
| `engine.py` | 263 | llama-server 生命周期（`-t 2` 固定、`enable_thinking=false`、空闲卸载） |
| `upstream.py` | 170 | 云端/本地客户端（重试、错误归一、流式） |
| `server.py` | 518 | HTTP 服务 + 六层管线 + 降级 |
| `tiles.py` | 1198 | 12 瓦片注册表 + 拓扑排序 + `compose()` 求解器 |
| `router.py` | 363 | `Sprt`（带遗忘）+ 唯一路由 + `estimate_out_tokens` |
| `budget.py` | 258 | 微美元账本 + cache 1/10 计价 + 令牌桶 |
| `plan.py` | 191 | 共享计划（6h 半衰、去重、容量 32） |
| `cache.py` | 866 | 三级缓存 + 向量缓存 + 极性门控 |

## 验证

```bash
python3 -m unittest discover -s helix/tests -t .     # 511 个测试
python3 -m helix.gateway --port 8137 --start-engine   # 端到端
```

端到端实测（本机 Qwen2.5-1.5B Q4_K_M，`-t 2`）：

```
网关自拉 llama-server  → 就绪
POST /v1/chat/completions force=local → 4.4s，返回真实答案
工件层命中 3/3（routed=artifact，零模型零云端）
kill 网关 → llama-server 进程数 1 → 0
```

## 待办

- **瓦片重写**（最后做）：瓦片目前是"注册表 + 名称"，下一步要变成
  **IR（类型化上下文图）+ 算子（按代数性质分类）+ 组合器（预算子模贪心）**。
  设计骨架见 [`../docs/TILE_ALGEBRA.md`](../docs/TILE_ALGEBRA.md)。
- `rule`/`local`/`cloudsum` 是否互斥（三者都压 middle）尚未定，决定组合器用
  划分拟阵还是普通背包。
- `compose()` 的代价数字取自 dsh-ago 的真机记录，需在本实现上重新标定。
