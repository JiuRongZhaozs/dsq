# HELIX

本地小模型 × 云端 Agent 互补系统。目标：在风险约束 α 下，把「本地自主率」推到设备能力边界。

当前阶段：**P2 定稿 —— 两级链路（确定性工件 → 云端），本地模型只保留在 extract**。

```
输入 ──▶ ① 确定性工件层  ──命中 38–41%──▶ 直接提交（µs，$0，精确 93–95%）
                 │ 未命中 59–62%
                 ▼
          ② 云端（2.5 s，99% 准确）
```

20 余轮实验后，被数据支持的架构只有这一条：classify 上本地 1.5B 是**净负贡献**
（①定②本地③云 = 71.4%，①定②云 = 95.7%，全云 = 98.6%），
本地只在 extract 上保留（本地 75% > 云端 59%，受 8 s 预算约束）。
详见 `docs/P2_ARCHITECTURE.md` 与 `docs/P2_RESULT.md`。

## 目录

```
helix/
├── core/        共享内核（只读契约）：Trace/Side/Task、JSONL 存储、路由、MinHash/LSH/模板熵
├── runner/      双跑管线：本地+云端同时跑，落 Trace
├── analyze/     五数测量：ρ_rep / H_s / κ / p_L / 成本比 + Plan A/B/C 分档
├── benchmark/   选型打分：候选模型按 覆盖/成本/延迟 排序
├── metrics/     八指标看板 + ACI 状态 + G1 门禁
├── certs/       证书引擎（一个原语，六个角色）：schema/assert/consistency/entropy
├── artifacts/   确定性工件：决策列表 DSL + 双工件一致集成（DeterministicLayer）
├── demo/        一键跑通：三级管线演示（离线 / 零模型 / 零网络）
├── tools/       环境工具：会话抽取、模型下载、本地推理冒烟
├── docs/        CONTRACT / ENV / PERF / P0–P2 结果
├── data/        artifacts / logs / reports / state / raw
└── vendor/      llama.cpp 二进制 + GGUF 模型
```

## 快速开始

```bash
cd /root/444

# 0. 一键 demo（离线：零模型、零网络，几秒内跑完）
python3 -m helix.demo
python3 -m helix.demo --json
python3 -m helix.demo --replay helix/data/raw/classify_extra.jsonl

# 1. 本地推理冒烟（本机最优配置是 -t 2，只有 2 个快核）
python3 -m helix.tools.local_smoke --threads 2

# 2. 双跑（mock，零依赖）
python3 -m helix.runner demo
python3 -m helix.runner ask --text "把这段话总结成一句" --mock

# 3. 五数测量与分档
python3 -m helix.analyze demo                  # 合成数据自测
python3 -m helix.analyze report                # 读真实双跑日志
python3 -m helix.analyze report --tasks helix/data/raw/tasks_real.jsonl

# 4. 选型打分
python3 -m helix.benchmark run --demo
python3 -m helix.benchmark run --model-path helix/vendor/models/qwen2.5-1.5b-instruct-q4_k_m.gguf

# 5. 八指标看板 + 门禁
python3 -m helix.metrics dash --gate
python3 -m helix.metrics dash --gate --demo

# 6. 证书引擎
python3 -m helix.certs selftest
python3 -m helix.certs check --text "..." --answer '{"amount":100}' \
    --schema schema.json --assert "x.amount > 0"

# 7. 真实任务抽取（从 DSH 会话日志）
python3 -m helix.tools.extract_sessions

# 8. 全量测试
python3 -m unittest discover -s helix/tests -t .
```

## 一键跑通（demo）

**一句话架构**：输入先过确定性工件层，命中即提交（µs、$0）；未命中交给云端；
本地 1.5B 只在 extract 上保留。

`helix.demo` 把这条链路完整跑一遍，**不联网、不加载模型**，只用两样已经固化在仓库里的东西：

1. 工件：`helix/data/artifacts/classify.json` + `classify_knowledge.json`
   （`DeterministicLayer`，strict：两个工件一致才提交）；
2. 下游答案：`helix/data/logs/traces_p1c.jsonl`（classify）与
   `traces_bench.jsonl`（extract）里**已经跑过的真实双跑记录**，离线重放。

```bash
cd /root/444
python3 -m helix.demo                                          # 终端表格
python3 -m helix.demo --json                                   # 机器可读结果
python3 -m helix.demo --replay helix/data/raw/classify_extra.jsonl   # 重放 95 条真实样本
python3 -m helix.demo --replay <file.jsonl> --limit 20         # 只看前 20 条
```

内置 20 条真实客服工单，覆盖：

| 分支 | 条数 | 说明 |
|---|---|---|
| 工件命中（一致提交） | 10 | 咨询 3 / 表扬 3 / 投诉 3 + 1 条**已知误判** |
| 工件弃权 → 云端 | 6 | 「其他」2 + 表扬/投诉/咨询 + 1 条云端空答案**真实失败** |
| 工件不适用 → 本地 extract | 4 | 3 对 1 错（本地 75% 不是 100%） |

预期输出摘要（延迟随本机负载浮动；`--json` 里有逐条原始记录）：

```
汇总（按最终执行/提交层统计；精确率只算有 gold 且已提交的行）
层级        条数  流量占比  判对/已判  精确率  平均服务  平均决策       成本
确定性工件    10     50.0%       9/10   90.0%     0.2ms     0.2ms         $0
云端           6     30.0%        5/6   83.3%     1.92s     0.3ms  $0.000277
本地 1.5B      4     20.0%        3/4   75.0%     8.41s      59µs         $0
合计          20    100.0%      17/20   85.0%     2.26s     0.2ms  $0.000277

参照（非本次样本）：262 条未见样本 · 工件覆盖 38.2% · 精确率 95.0%（100 提交 / 5 错）
云端调用：6/20 (30.0%)；相对「全云端」基准减少 70.0%
```

读法：

- **流量占比**是该层最终处理了多少条；**精确率**只统计有 gold 且已提交的行。
- **平均服务**：确定性层 = 本次 `perf_counter` 实测的判定耗时；云端/本地 = 历史轨迹里记录的模型延迟。
- **平均决策**：本次进程里做「工件 + 路由」决策的真实耗时（`time.perf_counter`）。
- 内置 20 条是**挑出来展示分支**的，不是统计样本；统计口径看最后一行 262 条参照系
  （demo 每次现算，不是硬编码）。真实生产流量上的工件覆盖率约 38–41%，精确率 93–95%。

`--json` 输出 `schema=helix.demo/v1`，包含 `config / rows / summary / reference / warnings / notes`；
每条 row 有 `layer / label / gold / correct / decision_ms / served_ms / sources / reason / source`。

`--replay` 的每行最小格式是 `{"text": "...", "gold": "..."}`，可选 `skill`、`note`、`recorded`
（`{"side": "cloud|local", "answer": "...", "latency_ms": ...}`）。
**没有 `recorded` 的行，云端/本地列显示 N/A**——demo 不联网，也不在离线时伪造模型输出。

### demo 刻意保留的三条「不完美」

1. **「其他」类工件 0 覆盖**：knowledge 工件根本没有「其他」规则，classify 工件判「其他」时它弃权，
   strict 模式下不下结论。所以「其他」只出现在云端层——这是弃权，不是失败，也不演示伪造的命中。
2. **工件会错**：`技术支持小周…解决了软件无法登录的问题` 被判成投诉（应表扬）。
   这是 `docs/P2_RESULT.md` 记录的 5 类真实语用错误之一，直接内置在 demo 里。
3. **本地会错、云端也会失败**：extract 有一条把 `qty` 抽成 `null`；云端有一条返回空串。
   原样保留、判错，不修补样本。

## 部署本地推理后端

```bash
cd /root/444/helix/vendor/llama-b13494
M=../models/qwen2.5-1.5b-instruct-q4_k_m.gguf
LD_LIBRARY_PATH=. ./llama-server -m "$M" -c 1024 -t 2 --host 127.0.0.1 --port 8080
# 然后: export HELIX_LOCAL_URL=http://127.0.0.1:8080/v1
```

**必须 `-t 2`**：实测 4 线程损失 30% 生成速度，8 线程直接崩到 0.58 tok/s。

## 离线与网络约束（这台设备上必须遵守）

- **Python 标准库 only**：`pip` 不可用（pypi 握手超时），任何新依赖都不许引入。
- **模型下载只走 ModelScope**：huggingface.co 不可达，hf-mirror 502；`helix.tools.fetch_model` 已按此实现并带重试。
- **git / curl / wget / jq 均无**：抓取一律用 `urllib`，压缩用 `zstd`（apt 安装）。
- **`python3 -m helix.demo` 完全离线**：不读网络、不启动模型进程、不写数据/日志文件，只读固化工件与历史轨迹。
- 云端调用只在显式配置 key 时发生；测试与 demo 一律 mock / 离线。
- 环境细节与实测数据见 `docs/ENV.md`。

## 关键数字

P0 设备实测（本地推理）：

| 指标 | 实测 |
|---|---|
| 本地生成速度 | 3.76 tok/s（-t 2） |
| 本地预填充 | 7.5 tok/s |
| 一次最小结构化抽取 | **25.4 s** |
| 云端延迟 | 1.5–3 s |

**结论：本地模型在这台设备上不是交互组件。** 详见 `docs/PERF.md` 与 `docs/P0_STATUS.md`。

P2 架构实测：

| 指标 | 数值 | 样本 |
|---|---|---|
| 确定性层覆盖 / 精确率 | **38.2% / 95.0%**（点估计；95% 下界 90.1%） | 262 条未见样本 |
| 确定性层覆盖 / 精确率 | 41% / 93.1% | 70 条真实流量 |
| classify 两级（①定②云）准确率 | **95.7%**（云端调用 −41%） | 70 条双跑 |
| classify 三级（①定②本地③云）准确率 | 71.4%（本地净负贡献） | 同上 |
| 全云端对照 | 98.6% | 同上 |
| extract 本地 / 云端 | 75% / 59%（本地保留，8 s 预算） | 200 条实测 |
| 测试 | **262 个全绿** | `python3 -m unittest discover -s helix/tests -t .` |

## 设计纪律

1. 不训练（P0–P2），只能靠「上下文 / 约束 / 分配 / 外包」四根杠杆。
2. 一个原语：**证书**（推理门禁 / 覆盖定义 / 工件验收 / 训练门禁 / 考卷 / 冲突仲裁）。
3. 所有指标从 `data/logs/traces.jsonl` 计算，不建第二份真源。
4. 拿不到数据一律报 `N/A`，严禁编造。
5. 每个阶段最多引入 3 个新概念。
