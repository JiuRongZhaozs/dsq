"""全局配置与门禁阈值.

对应 HELIX 计划 §2 的 Gate 定义。改阈值请只改这里，不要在子模块硬编码。
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]          # .../helix
WORKSPACE = ROOT.parent                             # .../444
DATA_DIR = ROOT / "data"
LOGS_DIR = DATA_DIR / "logs"
REPORTS_DIR = DATA_DIR / "reports"
CACHE_DIR = DATA_DIR / "cache"
RUNS_DIR = DATA_DIR / "runs"

TRACE_FILE = LOGS_DIR / "traces.jsonl"              # 双跑主日志（唯一真源）


def ensure_dirs() -> None:
    for d in (DATA_DIR, LOGS_DIR, REPORTS_DIR, CACHE_DIR, RUNS_DIR):
        d.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- 决策参数

# 风险约束：提交答案的错误率上界（ACI 会在线调节 alpha）
ALPHA = 0.05

# 判定"低熵"的阈值：低于此值说明该技能行为高度一致，值得训练
H0 = 0.35

# 判定"可训"的最小样本数（L1 三条件之三）
N_MIN = 300

# 本地交互延迟预算：超过它，「本地提交」对用户就不算「自主」
T_LOCAL_MS = 3500

# 按技能分层的延迟预算。全局一个数在实测里被证伪：
# 分类任务 1 秒，抽取任务 7 秒，用户对这两件事的容忍度本来就不同。
T_LOCAL_MS_BY_SKILL = {
    "classify": 3500,
    "extract": 8000,
    "rewrite": 6000,
    "summarize": 8000,
}


def budget_for(skill: str | None) -> float:
    """取该技能的延迟预算；未知技能退回全局预算。"""
    return T_LOCAL_MS_BY_SKILL.get((skill or "").strip().lower(), T_LOCAL_MS)

# 语义压缩保真度门槛（kappa 低于此值不允许用符号信道）
KAPPA_MIN = 0.90

# 首轮分类聚类阈值（MinHash Jaccard）
DEDUPE_TAU = 0.80
N_PERM = 64
LSH_BANDS = 16          # LSH_BANDS * LSH_ROWS == N_PERM
LSH_ROWS = 4

# 取前 k 个簇算 rho_rep
TOP_K_CLUSTERS = 5


# ---------------------------------------------------------------- 门禁阈值

GATES = {
    "G0": {"min_traces": 200, "note": "五数齐 + 选型定 + rho_rep 分档"},
    "G1": {"autonomy_rate": 0.45, "effective_autonomy": 0.40,
           "cloud_free_autonomy": 0.05,
           "invalid_escalation": 0.20, "note": "止血层"},
    "G2": {"autonomy_gain": 0.10, "artifact_pass_rate": 0.60, "note": "结晶层"},
    "G3": {"exam_pass": 1.00, "regression_break": 0, "min_skills": 3, "note": "适配层"},
}


# ---------------------------------------------------------------- 选型候选
# name / params_B / quant / est_ram_gb ；只有装好二进制才可实测，否则 mock。
CANDIDATES = [
    {"name": "qwen2.5-1.5b-instruct", "params_b": 1.5, "quant": "Q4_K_M", "est_ram_gb": 1.2},
    {"name": "qwen2.5-1.5b-instruct", "params_b": 1.5, "quant": "Q8_0",   "est_ram_gb": 1.9},
    {"name": "qwen2.5-3b-instruct",   "params_b": 3.0, "quant": "Q4_K_M", "est_ram_gb": 2.2},
    {"name": "llama-3.2-1b-instruct", "params_b": 1.0, "quant": "Q4_K_M", "est_ram_gb": 0.9},
    {"name": "llama-3.2-3b-instruct", "params_b": 3.0, "quant": "Q4_K_M", "est_ram_gb": 2.2},
    {"name": "gemma-3-1b-it",         "params_b": 1.0, "quant": "Q4_K_M", "est_ram_gb": 0.9},
    {"name": "smollm2-1.7b-instruct", "params_b": 1.7, "quant": "Q4_K_M", "est_ram_gb": 1.3},
]

# 成本表（USD / 1M tokens）。cloud 侧按实际账单校准后覆盖。
COST_TABLE = {
    "local": {"in": 0.0, "out": 0.0},                 # 电费忽略不计
    "deepseek-chat": {"in": 0.27, "out": 1.10},
    "deepseek-reasoner": {"in": 0.55, "out": 2.19},
}
