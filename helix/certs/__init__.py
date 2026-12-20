"""helix.certs —— 证书引擎（HELIX 的通用原语：一个原语，六个角色）。

为什么一个原语就够：HELIX 的核心主张是"能力问题的本质是验证问题"。只要把
"这条答案/工件/技能是否通过验证"压成同一张证书，下游所有决策都能复用同一
套判据，而不必为每个场景重写一份门禁逻辑。

六个角色（`risk.ROLE_PRESETS`，P0 把 gate 做到可用可测）：
  ①推理门禁 gate          本地答案能不能直接交给用户
  ②覆盖定义 coverage      某技能算不算"被覆盖"
  ③工件验收 artifact      产物（文件/代码/JSON）是否能入库
  ④训练门禁 train_gate    这个技能值不值得训（低熵 + 稳定）
  ⑤考卷     exam          已训模型的上线考试（判据最严）
  ⑥冲突仲裁 conflict      本地/云端答案冲突时谁的证据更强

公开 API::

    from helix.certs import Engine, check_answer
    cert = Engine().check(text="任务原文", answer='{"amount": 100}',
                          schema={"type": "object", "required": ["amount"]},
                          assertions=["x.amount > 0"],
                          samples=["...", "..."])
    # cert 与 helix.core.schema.Trace.cert 兼容，可直接 trace.cert = cert

证书结构（七个字段，顺序即约定）::

    {"schema": bool|None, "assert": bool|None,
     "consistency": bool|None, "entropy": float|None,
     "passed": bool, "score": float, "notes": [...]}

默认权重：schema 0.35 / assert 0.30 / consistency 0.20 / entropy 0.15
（理由见 `helix.certs.risk` 模块文档；权重可通过 Engine(weights=...) 覆盖）。

CLI::

    python3 -m helix.certs --help
    python3 -m helix.certs check --text "..." --answer '{"amount": 100}' \
        --schema schema.json --assert "x.amount > 0" --samples 3
    python3 -m helix.certs selftest
"""

from __future__ import annotations

from .assert_check import (
    SAFE_BUILTINS,
    AssertViolation,
    check_assertions,
    evaluate_assertion,
)
from .common import CheckerResult, clamp01
from .engine import Engine, check_answer
from .jsonutil import (
    NOT_FOUND,
    RODict,
    ROList,
    canonical_json_text,
    extract_json,
    is_found,
    unwrap_json,
    wrap_json,
)
from .risk import (
    CHECKER_NAMES,
    CERT_KEYS,
    DEFAULT_MIN_COVERAGE,
    DEFAULT_PASS_SCORE,
    DEFAULT_SOFT_ONLY_PENALTY,
    DEFAULT_WEIGHTS,
    HARD_CHECKERS,
    ROLE_PRESETS,
    SOFT_CHECKERS,
    aggregate,
    make_failed_cert,
    normalize_weights,
    validate_cert,
)
from .samples import (
    check_consistency,
    check_entropy,
    normalize_samples,
    structural_similarity,
)
from .schema_check import json_equal, validate_schema

__all__ = [
    # 主入口
    "Engine", "check_answer",
    # 五个检查器
    "validate_schema", "check_assertions", "evaluate_assertion",
    "check_consistency", "check_entropy", "aggregate", "structural_similarity",
    # 结构与常量
    "CheckerResult", "CERT_KEYS", "CHECKER_NAMES", "HARD_CHECKERS",
    "SOFT_CHECKERS", "DEFAULT_WEIGHTS", "ROLE_PRESETS",
    "DEFAULT_PASS_SCORE", "DEFAULT_MIN_COVERAGE", "DEFAULT_SOFT_ONLY_PENALTY",
    "normalize_weights", "validate_cert", "make_failed_cert",
    # JSON 抽取与只读包装
    "extract_json", "canonical_json_text", "unwrap_json", "wrap_json",
    "RODict", "ROList", "NOT_FOUND", "is_found", "json_equal",
    "normalize_samples", "SAFE_BUILTINS", "AssertViolation", "clamp01",
]
