"""OpenAI 兼容 HTTP 客户端（llama.cpp server / MLC / vLLM / DeepSeek 通用）。

只用标准库 ``urllib.request``：
  * 必须设超时（默认 ``HELIX_TIMEOUT_S=60``，避免手机端卡死）；
  * 失败统一抛 ``AdapterError``，由 runner 写进 ``Side.error``；
  * 返回统一 dict（见 ``adapters/base.py``）。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any

from .base import Adapter, AdapterError, estimate_tokens

DEFAULT_TIMEOUT_S = 60.0


def env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def timeout_from_env() -> float:
    t = env_float("HELIX_TIMEOUT_S", DEFAULT_TIMEOUT_S)
    return t if t > 0 else DEFAULT_TIMEOUT_S


def temperature_from_env() -> float:
    return env_float("HELIX_TEMPERATURE", 0.0)


class OpenAICompatAdapter(Adapter):
    """POST ``{base_url}/chat/completions`` 的通用适配器。"""

    kind = "openai-compat"

    def __init__(
        self,
        *,
        name: str = "openai-compat",
        model: str = "",
        base_url: str = "",
        api_key: str = "",
        timeout: float = DEFAULT_TIMEOUT_S,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        require_key: bool = False,
    ) -> None:
        self.name = name
        self.model = model
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.timeout = float(timeout) if float(timeout or 0) > 0 else DEFAULT_TIMEOUT_S
        self.temperature = float(temperature or 0.0)
        self.max_tokens = int(max_tokens) if max_tokens else None
        self.require_key = bool(require_key)

    # ------------------------------------------------------------------
    @property
    def endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _payload(self, prompt: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": self.temperature,
            "stream": False,
        }
        if self.max_tokens:
            payload["max_tokens"] = self.max_tokens
        return payload

    # ------------------------------------------------------------------
    def generate(self, prompt: str) -> dict[str, Any]:
        text = prompt or ""
        if self.require_key and not self.api_key:
            raise AdapterError(f"{self.name}: 缺少 API key（请设置对应环境变量）")
        if not self.base_url:
            raise AdapterError(f"{self.name}: base_url 为空")

        body = json.dumps(self._payload(text), ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.endpoint, data=body, headers=self._headers(), method="POST"
        )
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
                status = int(getattr(response, "status", 200) or 200)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:  # pragma: no cover - 极端情况
                detail = ""
            raise AdapterError(
                f"{self.name}: HTTP {exc.code} from {self.endpoint}: {detail or exc.reason}"
            ) from exc
        except urllib.error.URLError as exc:
            raise AdapterError(
                f"{self.name}: 网络错误 {exc.reason}（endpoint={self.endpoint}）"
            ) from exc
        except TimeoutError as exc:
            raise AdapterError(
                f"{self.name}: 请求超时 {self.timeout:.0f}s（endpoint={self.endpoint}）"
            ) from exc
        except OSError as exc:
            raise AdapterError(f"{self.name}: 连接失败 {exc}（endpoint={self.endpoint}）") from exc

        latency_ms = (time.perf_counter() - started) * 1000.0
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise AdapterError(
                f"{self.name}: 响应不是合法 JSON（前 200 字节: {raw[:200]!r}）"
            ) from exc

        choices = data.get("choices") or []
        if not choices:
            raise AdapterError(f"{self.name}: 响应缺少 choices（{str(data)[:300]}）")
        first = choices[0] or {}
        message = first.get("message") or {}
        answer = message.get("content")
        if answer is None:
            answer = first.get("text") or ""
        if not isinstance(answer, str):
            answer = str(answer)

        usage = data.get("usage") or {}
        tokens_in = (
            usage.get("prompt_tokens")
            or usage.get("input_tokens")
            or estimate_tokens(text)
        )
        tokens_out = (
            usage.get("completion_tokens")
            or usage.get("output_tokens")
            or estimate_tokens(answer)
        )

        return {
            "answer": answer.strip(),
            "latency_ms": round(latency_ms, 1),
            "tokens_in": int(tokens_in),
            "tokens_out": int(tokens_out),
            "model": data.get("model") or self.model,
            "meta": {
                "http_status": status,
                "endpoint": self.endpoint,
                "timeout_s": self.timeout,
            },
        }

    def describe(self) -> dict[str, Any]:
        d = super().describe()
        d.update({"base_url": self.base_url, "timeout_s": self.timeout})
        return d
