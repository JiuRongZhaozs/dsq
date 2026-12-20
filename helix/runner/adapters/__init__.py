"""适配器集合与工厂。

``build_adapters(mock=True)`` 是零依赖路径：本地/云端都换成确定性 mock，
无需任何模型服务即可跑通。``mock=False`` 时读环境变量构造真实 HTTP 适配器。
"""

from __future__ import annotations

import os

from .base import Adapter, AdapterError, estimate_tokens
from .cloud_openai import CloudOpenAIAdapter
from .local_http import LocalHTTPAdapter
from .mock import MockAdapter

__all__ = [
    "Adapter",
    "AdapterError",
    "CloudOpenAIAdapter",
    "LocalHTTPAdapter",
    "MockAdapter",
    "build_adapters",
    "estimate_tokens",
]


def build_adapters(
    mock: bool = False,
    *,
    local_competence: float = 0.88,
    cloud_competence: float = 0.97,
    local_fail_rate: float = 0.0,
    cloud_fail_rate: float = 0.0,
    local_difficulty_penalty: float = 0.62,
    cloud_difficulty_penalty: float = 0.40,
) -> tuple[Adapter, Adapter]:
    """返回 (local, cloud) 适配器对。

    mock 模式下两侧模型名刻意取 COST_TABLE 里的真实名字：
    local 侧成本恒为 0，cloud 侧按 deepseek-chat 计价，使 demo 的成本比有意义。
    """
    if mock:
        local = MockAdapter(
            name="mock-local",
            model="qwen2.5-1.5b-instruct",
            competence=local_competence,
            difficulty_penalty=local_difficulty_penalty,
            fail_rate=local_fail_rate,
            base_latency_ms=90.0,
            latency_per_token_ms=1.5,
        )
        cloud = MockAdapter(
            name="mock-cloud",
            model="deepseek-chat",
            competence=cloud_competence,
            difficulty_penalty=cloud_difficulty_penalty,
            fail_rate=cloud_fail_rate,
            base_latency_ms=320.0,
            latency_per_token_ms=2.0,
        )
        return local, cloud

    # 真实适配器：两侧独立限长。本机实测只有 3.76 tok/s，
    # 不限长会让一条轨迹跑几分钟，所以 local 默认压到 64。
    lo = LocalHTTPAdapter.from_env()
    cl = CloudOpenAIAdapter.from_env()
    lo.max_tokens = int(os.getenv("HELIX_LOCAL_MAX_TOKENS", "64"))
    cl.max_tokens = int(os.getenv("HELIX_CLOUD_MAX_TOKENS", "256"))
    return lo, cl
