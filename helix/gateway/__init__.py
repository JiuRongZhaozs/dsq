"""HELIX 网关：跑在手机上的 OpenAI 兼容 LLM 网关。

分层：

    HTTP (/v1/chat/completions)
      ↓
    ① 工件层 artifacts   —— 确定性规则命中直接返回：µs、$0、零云端
      ↓
    ② 缓存层 cache       —— 精确 / LSH 近似 / 语义（带向量缓存）
      ↓
    ③ 路由层 router      —— 唯一一份决策：预算 → SPRT → 预估输出长度 → 云/本
      ↓
    ④ 瓦片层 tiles       —— 12 种能力瓦片，顺序可配，前缀缓存友好
      ↓
    ⑤ 执行层 engine/upstream —— llama-server / 云 API
      ↓
    ⑥ 观测层 stats/metrics —— 计数器 + 可选 trace

相对参考实现（dsh-ago）的关键改动见 `contract.py` 的模块文档。
"""

from .config import GatewayConfig, load_config, save_config  # noqa: F401
from .contract import (  # noqa: F401
    PRESET_TILES,
    TILE_NAMES,
    TILE_ORDER_CONSTRAINTS,
    ChatRequest,
    ChatResponse,
    GatewayStats,
    Message,
    RouteDecision,
    TileContext,
)
from .engine import LocalEngine  # noqa: F401
from .upstream import CloudClient, LocalClient, UpstreamResult  # noqa: F401

__all__ = [
    "GatewayConfig", "load_config", "save_config",
    "ChatRequest", "ChatResponse", "Message", "RouteDecision",
    "TileContext", "GatewayStats", "TILE_NAMES", "PRESET_TILES",
    "TILE_ORDER_CONSTRAINTS",
    "LocalEngine", "CloudClient", "LocalClient", "UpstreamResult",
]
