"""云上游客户端：OpenAI 兼容接口，带重试、错误归一、流式透传。

从 dsh-ago 的 `post()` / `callCloud()` / `streamRoute()` 借来骨架，但它当时有一个坑：
`post()` 在 `runCatching` 里吞掉所有异常只返回 null，**调用方拿不到失败原因**。
这里把 `(body, code, error)` 一起返回，让 `/stats` 能显示真实错误。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Iterator

#: 默认重试次数（网络瞬断在本机很常见：RemoteDisconnected / IncompleteRead）
DEFAULT_RETRIES = 2
#: 只对这几个状态码重试（4xx 重试没意义）
RETRYABLE_CODES = frozenset({408, 429, 500, 502, 503, 504})


@dataclass
class UpstreamResult:
    ok: bool
    body: dict[str, Any] | None = None
    code: int = 0
    error: str = ""
    latency_ms: float = 0.0
    attempts: int = 1
    raw_text: str = ""

    def usage(self) -> dict[str, Any]:
        if not self.body:
            return {}
        u = self.body.get("usage")
        return u if isinstance(u, dict) else {}


class CloudClient:
    """云端 chat/completions 客户端。"""

    def __init__(self, base_url: str, api_key: str = "",
                 *, retries: int = DEFAULT_RETRIES, timeout_s: float = 120.0) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.retries = max(0, retries)
        self.timeout_s = timeout_s

    # ---------------------------------------------------------------- 可用性
    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    def _url(self, path: str = "/v1/chat/completions") -> str:
        # 兼容两种写法：给的是 .../v1 还是 ...（后者补 /v1）
        base = self.base_url
        if base.endswith("/v1"):
            return base + path[3:]
        return base + path

    # ---------------------------------------------------------------- 普通调用
    def chat(self, body: dict[str, Any], *, timeout_s: float | None = None) -> UpstreamResult:
        if not self.configured:
            return UpstreamResult(ok=False, error="未配置云端 base_url")
        payload = dict(body)
        payload.setdefault("stream", False)
        data = json.dumps(payload, ensure_ascii=False).encode()
        timeout = timeout_s or self.timeout_s
        last = UpstreamResult(ok=False)
        for attempt in range(1, self.retries + 2):
            t0 = time.time()
            try:
                req = urllib.request.Request(
                    self._url(), data=data,
                    headers=self._headers(), method="POST",
                )
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    raw = r.read()
                    code = r.status
                ms = (time.time() - t0) * 1000
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    return UpstreamResult(ok=False, code=code, latency_ms=ms,
                                          error="上游返回非 JSON", raw_text=raw[:400],
                                          attempts=attempt)
                return UpstreamResult(ok=True, body=parsed, code=code,
                                      latency_ms=ms, attempts=attempt,
                                      raw_text=raw[:400].decode("utf-8", "replace"))
            except urllib.error.HTTPError as e:
                ms = (time.time() - t0) * 1000
                text = ""
                try:
                    text = (e.read() or b"").decode("utf-8", "replace")[:400]
                except Exception:  # noqa: BLE001
                    pass
                last = UpstreamResult(ok=False, code=e.code, latency_ms=ms,
                                      error=f"HTTP {e.code}: {text}", attempts=attempt,
                                      raw_text=text)
                if e.code not in RETRYABLE_CODES:
                    return last
            except Exception as e:  # noqa: BLE001 - 连接被重置 / 读到一半断开都在这
                ms = (time.time() - t0) * 1000
                last = UpstreamResult(ok=False, latency_ms=ms,
                                      error=f"{type(e).__name__}: {e}", attempts=attempt)
            if attempt <= self.retries:
                time.sleep(min(4.0, 0.8 * attempt))
        return last

    # ---------------------------------------------------------------- 流式
    def open_stream(self, body: dict[str, Any], *,
                    timeout_s: float | None = None):
        """建立上游 SSE 连接，返回 response 对象（调用方逐块 read）；失败 None。

        用 response 对象而不是迭代器：调用方可以在异常时知道"连接已建立但中途断了"，
        这与"根本没连上"是两种要区别对待的失败。
        """
        if not self.configured:
            return None
        payload = dict(body)
        payload["stream"] = True
        data = json.dumps(payload, ensure_ascii=False).encode()
        try:
            req = urllib.request.Request(
                self._url(), data=data,
                headers={**self._headers(), "Accept": "text/event-stream"},
                method="POST",
            )
            return urllib.request.urlopen(req, timeout=timeout_s or self.timeout_s)
        except Exception:  # noqa: BLE001
            return None

    def stream(self, body: dict[str, Any], *,
               timeout_s: float | None = None) -> Iterator[bytes] | None:
        """兼容旧接口：返回 read 可调用对象。"""
        resp = self.open_stream(body, timeout_s=timeout_s)
        return resp.read if resp is not None else None

    # ---------------------------------------------------------------- 内部
    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json", "Connection": "close"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def reachable(self, *, timeout_s: float = 5.0) -> bool:
        """GET /v1/models 探活。注意：手机上这会产生真实流量，别调太频繁。"""
        if not self.configured:
            return False
        try:
            req = urllib.request.Request(self._url("/v1/models"), headers=self._headers())
            with urllib.request.urlopen(req, timeout=timeout_s) as r:
                return 200 <= r.status < 300
        except Exception:  # noqa: BLE001
            return False


class LocalClient:
    """把 LocalEngine 适配成和 CloudClient 一样的 `chat(body)` 接口。"""

    def __init__(self, engine: Any) -> None:
        self.engine = engine

    @property
    def configured(self) -> bool:
        return True

    def open_stream(self, body: dict[str, Any], *, timeout_s: float | None = None):
        if not getattr(self.engine.status(), "running", False):
            return None
        return self.engine.chat_stream(
            body.get("messages") or [],
            max_tokens=int(body.get("max_tokens") or 256),
            temperature=float(body.get("temperature") or 0.0),
            timeout_s=timeout_s or 180.0,
        )

    def chat(self, body: dict[str, Any], *, timeout_s: float | None = None) -> UpstreamResult:
        t0 = time.time()
        out = self.engine.chat(
            body.get("messages") or [],
            max_tokens=int(body.get("max_tokens") or 256),
            temperature=float(body.get("temperature") or 0.0),
            timeout_s=timeout_s or 180.0,
        )
        ms = (time.time() - t0) * 1000
        if out is None:
            return UpstreamResult(ok=False, error="本地引擎不可用或调用失败", latency_ms=ms)
        return UpstreamResult(ok=True, body=out, code=200, latency_ms=ms)
