"""HELIX 共享内核 —— 所有子模块的唯一契约来源.

子模块只允许 **导入** 本包，不允许修改。改动请找 lead。
"""

from .config import (  # noqa: F401
    ALPHA,
    CACHE_DIR,
    CANDIDATES,
    COST_TABLE,
    DATA_DIR,
    DEDUPE_TAU,
    GATES,
    H0,
    KAPPA_MIN,
    LOGS_DIR,
    LSH_BANDS,
    LSH_ROWS,
    N_MIN,
    N_PERM,
    REPORTS_DIR,
    ROOT,
    RUNS_DIR,
    T_LOCAL_MS,
    T_LOCAL_MS_BY_SKILL,
    budget_for,
    TOP_K_CLUSTERS,
    TRACE_FILE,
    WORKSPACE,
    ensure_dirs,
)
from .promptkit import apply_policy, extract_choices, reorder_choices  # noqa: F401
from .judge import (  # noqa: F401
    TAU_JSON,
    answers_equal,
    grade,
    normalize_for_match,
    parse_json_loose,
    structural_similarity,
    strip_fence,
)
from .router import (  # noqa: F401
    LOCAL_TOK_PER_SEC,
    N_LOCAL_MAX_TOKENS,
    PREDICTED_OUT_TOKENS,
    RouteDecision,
    estimate_local_ms,
    predicted_tokens,
    route,
    route_trace,
)
from .schema import Side, Task, Trace, new_id  # noqa: F401
from .store import (  # noqa: F401
    append_jsonl,
    append_trace,
    iter_jsonl,
    iter_traces,
    load_json,
    load_traces,
    save_json,
)
from .textfeat import (  # noqa: F401
    UnionFind,
    cosine,
    entropy,
    jaccard_est,
    lsh_candidate_pairs,
    minhash_signature,
    normalize_text,
    normalized_entropy,
    shingles,
    template_of,
    tfidf_vectors,
    tokens,
)
