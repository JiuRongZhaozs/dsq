"""本地模型 HTTP 适配器（OpenAI 兼容）。

端点优先级：``HELIX_LOCAL_URL`` > 默认 ``http://127.0.0.1:8080/v1``。
  * llama.cpp server:``llama-server -m ... --port 8080``
  * MLC / vLLM 的 OpenAI server 也走同一协议。
"""

from __future__ import annotations

import os

from .openai_compat import OpenAICompatAdapter, temperature_from_env, timeout_from_env

DEFAULT_URL = "http://127.0.0.1:8080/v1"
DEFAULT_MODEL = "qwen2.5-1.5b-instruct"


class LocalHTTPAdapter(OpenAICompatAdapter):
    kind = "local_http"

    def __init__(self, **kwargs):
        kwargs.setdefault("name", "local-http")
        kwargs.setdefault("model", DEFAULT_MODEL)
        kwargs.setdefault("base_url", DEFAULT_URL)
        kwargs.setdefault("require_key", False)
        super().__init__(**kwargs)

    @classmethod
    def from_env(cls) -> "LocalHTTPAdapter":
        return cls(
            name="local-http",
            model=os.getenv("HELIX_LOCAL_MODEL", DEFAULT_MODEL),
            base_url=os.getenv("HELIX_LOCAL_URL", DEFAULT_URL),
            api_key=os.getenv("HELIX_LOCAL_KEY", ""),
            timeout=timeout_from_env(),
            temperature=temperature_from_env(),
        )
