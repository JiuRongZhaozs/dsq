"""HELIX-SCA：共享上下文代数（Shared Context Algebra）。

分层：
  ir.py       —— 上下文中间表示（不可变 + 结构共享 + 图化 links）
  kinds.py    —— 五类态射 + 代价向量 + 代数声明 + 相位
  registry.py —— 瓦片注册表（声明→可执行）      [任务 A]
  pipeline.py —— 两相位正规化 + 执行 + 不变量    [任务 A]
  skyline.py  —— 四维 Pareto 天际线              [任务 B]
  compose.py  —— 分阶段贪心 + 拟阵 + 影子价格    [任务 B]
  conformal.py—— 组合的保形风险控制              [任务 C]
  attribution.py —— 位集覆盖 + Shapley 归因      [任务 C]
"""

from .ir import UNIT_KINDS, ContextIR, Unit, estimate_tokens  # noqa: F401
from .kinds import (  # noqa: F401
    DEFAULT_PHASE,
    FORM_ORDER_CONSTRAINTS,
    KIND_ORDER,
    ZERO_COST,
    Cost,
    Effect,
    Phase,
    Tile,
    TileKind,
    TileMeta,
    phase_of_tile,
    split_phases,
    violates_form_order,
)

__all__ = [
    "UNIT_KINDS", "ContextIR", "Unit", "estimate_tokens",
    "Cost", "ZERO_COST", "TileKind", "Phase", "TileMeta", "Tile", "Effect",
    "KIND_ORDER", "DEFAULT_PHASE", "FORM_ORDER_CONSTRAINTS",
    "phase_of_tile", "split_phases", "violates_form_order",
]
