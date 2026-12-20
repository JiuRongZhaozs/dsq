"""helix.benchmark —— L3 适配层：选型打分（"选型即训练"）。

本地模型是冻结权重的、没有梯度，所以「选哪个模型 + 哪个量化档」就是唯一一次
"训练"。本模块把这次决定做成一张有数据支撑的表：

  * ``capability``  能力档 / 量化损失 / 延迟 / 能耗 / 内存的建模（mock 的物理层）
  * ``evalset``     80 条合成评测集（抽取/分类/改写/推理）+ 严格判据
  * ``providers``   mock provider 与 OpenAI 兼容 HTTP provider（实测）
  * ``manifest``    候选清单（唯一真源 helix.core.CANDIDATES）+ 二进制路径绑定
  * ``scoring``     coverage / cost / p50 / p99 / ram + 三条排序 + 综合分
  * ``report``      四段式 markdown + JSON + 终端表（顶部强制标注数据来源）
  * ``run``         一次完整执行（生成评测集 → 跑候选 → 打分 → 落盘）

入口: python3 -m helix.benchmark run --demo
"""

from .capability import (  # noqa: F401
    TYPE_CLASSIFICATION,
    TYPE_EXTRACTION,
    TYPE_KEYS,
    TYPE_LABELS,
    TYPE_REASONING,
    TYPE_REWRITE,
    fit_verdict,
    ram_estimate,
)
from .manifest import (  # noqa: F401
    DEFAULT_BUDGET_GB,
    add_candidate,
    build_manifest,
    device_budget_gb,
    ensure_manifest,
    load_candidates,
    set_binary,
)
from .providers import HttpProvider, MockProvider, provider_for  # noqa: F401
from .run import RunConfig, execute  # noqa: F401
from .scoring import DEFAULT_WEIGHTS, run_candidate  # noqa: F401

__version__ = "0.1.0"
__all__ = [
    "RunConfig",
    "execute",
    "MockProvider",
    "HttpProvider",
    "provider_for",
    "load_candidates",
    "ensure_manifest",
    "build_manifest",
    "set_binary",
    "add_candidate",
    "device_budget_gb",
    "DEFAULT_BUDGET_GB",
    "DEFAULT_WEIGHTS",
    "run_candidate",
    "ram_estimate",
    "fit_verdict",
    "TYPE_KEYS",
    "TYPE_LABELS",
]
