"""云端模型 HTTP 适配器（OpenAI 兼容）。

环境变量：
  * ``HELIX_CLOUD_URL``    默认 ``https://api.deepseek.com/v1``
  * ``HELIX_CLOUD_KEY``    必填（缺失时调用抛 AdapterError，写进 Side.error）
  * ``HELIX_CLOUD_MODEL``  默认 ``deepseek-chat``（需能在 COST_TABLE 里计价）
"""

from __future__ import annotations

import os

from .openai_compat import OpenAICompatAdapter, temperature_from_env, timeout_from_env

DEFAULT_URL = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-chat"


class CloudOpenAIAdapter(OpenAICompatAdapter):
    kind = "cloud_openai"

    def __init__(self, **kwargs):
        kwargs.setdefault("name", "cloud-openai")
        kwargs.setdefault("model", DEFAULT_MODEL)
        kwargs.setdefault("base_url", DEFAULT_URL)
        kwargs.setdefault("require_key", True)
        super().__init__(**kwargs)

    @classmethod
    def from_env(cls) -> "CloudOpenAIAdapter":
        return cls(
            name="cloud-openai",
            model=os.getenv("HELIX_CLOUD_MODEL", DEFAULT_MODEL),
            base_url=os.getenv("HELIX_CLOUD_URL", DEFAULT_URL),
            api_key=os.getenv("HELIX_CLOUD_KEY", ""),
            timeout=timeout_from_env(),
            temperature=temperature_from_env(),
        )
