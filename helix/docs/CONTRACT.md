# HELIX 子模块契约（CONTRACT）

共享内核：`helix/core/`（只读，禁止修改）。所有子模块必须：

1. **Python 3.12 标准库 only**。环境无 numpy / 无 pip 源 / 无网络。
2. **零外部服务可运行**：每个模块都提供 `--demo` / `mock` 路径，装不上模型也能跑出报告。
3. **只写自己的目录**（见各任务 write scopes）。跨目录写 = 冲突。
4. **不旁路统计**：所有指标必须从 `data/logs/traces.jsonl` 计算，不另建第二份真源。
5. 入口统一：`cd /root/444 && python3 -m helix.<模块> <子命令> ...`，`--help` 必须可用。

## 已实现的内核 API

```python
from helix.core import (
    ALPHA, H0, N_MIN, KAPPA_MIN, DEDUPE_TAU, TOP_K_CLUSTERS,
    GATES, CANDIDATES, COST_TABLE,
    LOGS_DIR, REPORTS_DIR, DATA_DIR, TRACE_FILE, ensure_dirs,
    Task, Side, Trace,
    append_trace, iter_traces, load_traces, save_json, load_json,
    minhash_signature, jaccard_est, lsh_candidate_pairs, UnionFind,
    tfidf_vectors, cosine, normalize_text, tokens, shingles,
    template_of, entropy, normalized_entropy,
)
```

- `Trace` 字段：`trace_id, ts, task(Task), local(Side), cloud(Side), decision, cert, outcome, meta`
- `Side` 字段：`model, answer, latency_ms, tokens_in, tokens_out, cost_usd, ok, error, meta`
- `decision ∈ {local_commit, escalate, local_commit_after_retry, skipped}`
- `cert` 约定：`{"schema":bool|None,"assert":bool|None,"consistency":bool|None,"entropy":float|None,"passed":bool,"notes":[...]}`
- `outcome` 约定：`{"accepted":bool|None,"verified_correct":bool|None,"local_correct":bool|None,"cloud_correct":bool|None,"escalation_was_needed":bool|None,"user_feedback":str}`

## 模块边界

| 模块 | 职责 | 唯一输出目录 |
|---|---|---|
| `helix.runner` | 双跑：本地+云端同时跑，落 Trace | `data/runs/`, `data/logs/` |
| `helix.analyze` | 五数：ρ_rep / H_s / κ / p_L / 成本比 + A-B-C 分档 | `data/reports/` |
| `helix.benchmark` | 选型打分表（覆盖/成本/延迟） | `data/reports/` |
| `helix.metrics` | 八指标看板 + ACI 状态 | `data/state/` |
| `helix.certs` | 证书引擎（六角色原语） | 库 + `data/certs/` |

## 报告格式约定

所有 markdown 报告以这些二级标题开头，便于汇总：

```
## 结论
## 数字
## 分档/建议
## 方法与局限
```
