# HELIX 运行环境实测记录（ENV）

记录时间：2026-12-19　设备：Android 手机内的 proot Ubuntu（DSQ 外壳）

## 1. 基础环境

| 项 | 实测值 | 备注 |
|---|---|---|
| OS | Ubuntu 24.04.5 LTS (aarch64) | proot 用户态，非 root 宿主 |
| Python | 3.12.3 | 原始镜像**没有**，由 `apt-get install python3` 安装 |
| CPU | 8 核 | |
| 内存 | 总 7.4 GB / 可用 ~2.4 GB | **可用内存是硬约束**，决定只能上 1.5B Q4 |
| 磁盘 | 107 GB，可用 63 GB | 模型和日志空间充足 |
| 热区 | thermal_zone0 = 27.1 ℃ | 空闲状态，需持续监控 |
| git / node / curl / wget / jq | **均无** | 全部用 python3 urllib 替代 |
| zstd | 1.5.5 | 用于解压 DSH 会话日志，apt 安装 |

## 2. 网络可达性（决定方案可行性）

| 目标 | 结果 | 结论 |
|---|---|---|
| Ubuntu apt 源 | OK | 可装包 |
| github.com / api.github.com | OK（release 下载首次常 RemoteDisconnected，需重试） | 可拉二进制 |
| **huggingface.co** | **Network unreachable（被墙）** | 不能用 HF |
| hf-mirror.com | 502 Bad Gateway | 不可用 |
| **modelscope.cn** | **206 Partial Content，~5 MB/s** | ✅ **模型下载走这条** |
| pypi.org | 握手超时 | pip 不可用，只能标准库 |

**结论**：所有对外依赖必须能走 ModelScope 或 GitHub，且都要带重试。

## 3. 本地推理运行时

- 来源：`ggml-org/llama.cpp` release **b13494** 的 `llama-b13494-bin-ubuntu-arm64.tar.gz`（20.2 MB，预编译，无需自行编译）
- 解压路径：`helix/vendor/llama-b13494/`
- 依赖：宿主缺 `libgomp.so.1`，`apt-get install libgomp1` 后解决
- 实测：`llama-cli --version` → `version: 1.2.0-dev (build 13494, commit 22089e2be) / built with GNU 14.2.0 for Linux aarch64`
- 二进制齐全：`llama-cli`、`llama-server`（OpenAI 兼容 HTTP）、`llama-quantize`、`llama-bench`、`llama-perplexity`
- CPU 后端含 armv8.2 / 8.6 / 9.2 多套（`libggml-cpu-*.so`），会自动选最优

**关键**：`llama-server` 提供 OpenAI 兼容接口，所以 `helix.runner` 的 local 适配器与 cloud 适配器可以共用同一套 HTTP 代码路径。

## 4. 模型权重

| 模型 | 来源 | 大小 | 状态 |
|---|---|---|---|
| Qwen2.5-1.5B-Instruct Q4_K_M | ModelScope | 1117.3 MB | 下载中 |

选型理由：可用内存 2.4 GB，3B Q4（~2.2 GB）已无余量给 KV cache；1.5B Q4（~1.0 GB）留出 ~1.4 GB 给 KV 和系统，是唯一稳妥选择。Q8 档（1.7 GB）作为精度对照，需实测是否触发 OOM。

## 5. 真实数据可得性（Gate 0 的关键发现）

- DSH 会话日志：`~/.dsh/sessions/<workspace>/<session>/session.v4.jsonl.zstd`，共 42 个会话文件
- 解压后为 JSONL，事件类型包括 `user/message`、`agent/inbox/spliced`、`tool/call`、`assistant/message` 等
- **陷阱**：子智能体消息在日志里同样标记为 `role=user`（`source.kind` 不同）。不按 `source.kind=="user"` 过滤会得到 80 条"任务"，其中最大簇是 13 条完全相同的子智能体提示词 —— 这会让 ρ_rep 从 0.21 虚高到 0.44
- **过滤后真实用户任务仅 24 条**，且集中在本项目会话（多为 git/文档状态询问），**不具代表性**

**Gate 0 阻塞**：G0 要求 `min_traces >= 200`，当前 24 条。ρ_rep 实测 0.208–0.292（τ=0.8–0.9 / 0.6），但因样本不足**不能据此判定 Plan A/B/C**。

## 6. 安全事件（必须处理）

`~/.dsh/sessions` 日志中存在**明文 GitHub Personal Access Token**（形如 `github_pat_11...`）。

- 已做：`helix/tools/extract_sessions.py` 内置打码，落盘前替换为 `github_pat_<REDACTED>`
- **待办（需人工）**：该 token 应视为已泄露，请立即到 GitHub 撤销并轮换
- 建议：DSH 侧不要把凭据粘贴进对话；日志默认加密或按字段脱敏
