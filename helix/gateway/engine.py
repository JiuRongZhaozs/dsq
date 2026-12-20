"""本地推理引擎：llama-server 的生命周期管理。

借 dsh-ago 的 `LlmEngine` 骨架，但按本机实测做了三处调整：

  1. **线程数固定 2**。实测 `-t 4` 生成慢 30%，`-t 8` 直接崩到 0.58 tok/s
     （本机只有 2 个快核）。这里不让调用方随便改。
  2. **`chat_template_kwargs.enable_thinking=false`**。Qwen3 系列默认开思考，
     会把 `max_tokens` 吃在 reasoning 上导致 `content` 为空（我们踩过）。
  3. **空闲卸载默认 10 分钟**，卸载前等 in-flight 归零，避免打断正在生成的请求。

不依赖 Android；只用标准库。
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_BIN = Path(__file__).resolve().parents[1] / "vendor" / "llama-b13494" / "llama-server"
DEFAULT_MODEL_DIR = Path(__file__).resolve().parents[1] / "vendor" / "models"


def default_model_dir() -> Path:
    """模型目录：优先 `HELIX_MODEL_DIR`，否则用仓库内的 `vendor/models`。

    为什么需要环境变量：APK 可以把一个小模型**内置**进去，由 app 解压到
    `/root/models/`（proot 内路径），随后把 `HELIX_MODEL_DIR=/root/models`
    传进运行环境。这样"内置模型"和"手动下载到 vendor/models"两条路都不用改代码。
    """
    env = (os.environ.get("HELIX_MODEL_DIR") or "").strip()
    return Path(env).expanduser() if env else DEFAULT_MODEL_DIR

#: 实测最优线程数：本机 2 个快核，多给线程反而更慢。
DEFAULT_THREADS = 2
#: 默认上下文。手机上 KV cache 是内存大头，1024 足够单轮压缩/分类。
DEFAULT_CTX = 1024


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class EngineStatus:
    running: bool = False
    ready: bool = False          # 模型文件存在
    port: int = 0
    model: str = ""
    started_at: float = 0.0
    last_call_at: float = 0.0
    error: str = ""
    pid: int = 0

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


class LocalEngine:
    """单个 llama-server 实例的管理器（进程内单例语义，由 server.py 持有）。"""

    def __init__(self, *, bin_path: str | Path | None = None,
                 model_dir: str | Path | None = None,
                 threads: int = DEFAULT_THREADS,
                 ctx: int = DEFAULT_CTX,
                 idle_unload_s: float = 600.0) -> None:
        self.bin = Path(bin_path or DEFAULT_BIN)
        self.model_dir = Path(model_dir) if model_dir else default_model_dir()
        self.threads = threads
        self.ctx = ctx
        self.idle_unload_s = idle_unload_s
        self._proc: subprocess.Popen | None = None
        self._port = 0
        self._model = ""
        self._started_at = 0.0
        self._last_call_at = 0.0
        self._error = ""
        self._lock = threading.RLock()
        self._in_flight = 0
        self._idle_thread: threading.Thread | None = None

    # ---------------------------------------------------------------- 状态
    @property
    def port(self) -> int:
        return self._port if self._alive() else 0

    def _alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def status(self) -> EngineStatus:
        return EngineStatus(
            running=self._alive(), ready=self.default_model() is not None,
            port=self.port, model=self._model, started_at=self._started_at,
            last_call_at=self._last_call_at, error=self._error,
            pid=self._proc.pid if self._proc else 0,
        )

    def default_model(self) -> Path | None:
        if not self.model_dir.is_dir():
            return None
        cands = sorted(self.model_dir.glob("*.gguf"))
        if not cands:
            return None
        # 默认选 1.5B：内存留余量、可给 ctx=1024（3B 要降到 512 才装得下）。
        # 要更大模型请显式传 --model。
        for c in cands:
            if "1.5b" in c.name.lower():
                return c
        return cands[0]

    def list_models(self) -> list[str]:
        if not self.model_dir.is_dir():
            return []
        return sorted(p.name for p in self.model_dir.glob("*.gguf"))

    # ---------------------------------------------------------------- 启动
    def start(self, model: str | Path | None = None, *, wait_s: float = 120.0) -> bool:
        with self._lock:
            if self._alive():
                return True
            if model:
                # 允许两种写法：绝对/相对路径，或 model_dir 下的文件名。
                path = Path(model)
                if not path.is_file():
                    cand = self.model_dir / path.name
                    if cand.is_file():
                        path = cand
            else:
                path = self.default_model()
            if path is None or not path.is_file():
                self._error = f"模型不存在: {path}"
                return False
            if not self.bin.is_file():
                self._error = f"llama-server 不存在: {self.bin}"
                return False
            port = _free_port()
            cmd = [
                str(self.bin), "-m", str(path),
                "-c", str(self.ctx), "-t", str(self.threads),
                "--host", "127.0.0.1", "--port", str(port),
                "--no-webui", "-b", "256",
            ]
            env = dict(os.environ, LD_LIBRARY_PATH=str(self.bin.parent))
            try:
                self._proc = subprocess.Popen(
                    cmd, cwd=str(self.bin.parent), env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError as e:
                self._error = f"启动失败: {e}"
                self._proc = None
                return False
            self._port = port
            self._model = path.name
            self._started_at = time.time()
            self._error = ""
        if not self._wait_ready(port, wait_s):
            self._error = f"启动后 {wait_s:.0f}s 内未就绪"
            self.stop()
            return False
        self._start_idle_guard()
        return True

    def _wait_ready(self, port: int, wait_s: float) -> bool:
        deadline = time.time() + wait_s
        while time.time() < deadline:
            if not self._alive():
                return False
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                    if r.status == 200:
                        return True
            except Exception:  # noqa: BLE001 - 未就绪时各种异常都正常
                pass
            time.sleep(0.3)
        return False

    def stop(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._port = 0
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:  # noqa: BLE001
                    pass

    # ---------------------------------------------------------------- 调用
    def chat(self, messages: list[dict[str, Any]], *, max_tokens: int = 256,
             temperature: float = 0.0, timeout_s: float = 180.0,
             no_think: bool = True) -> dict[str, Any] | None:
        """发一次 chat/completions。失败返回 None（不抛异常，由调用方兜底）。"""
        port = self.port
        if port <= 0:
            return None
        payload: dict[str, Any] = {
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if no_think:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        data = json.dumps(payload).encode()
        self._in_flight += 1
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions", data=data,
                headers={"Content-Type": "application/json", "Connection": "close"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_s) as r:
                body = json.loads(r.read())
            self._last_call_at = time.time()
            return body
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as e:
            self._error = f"{type(e).__name__}: {e}"
            return None
        finally:
            self._in_flight -= 1

    def chat_stream(self, messages: list[dict[str, Any]], *, max_tokens: int = 256,
                    temperature: float = 0.0, timeout_s: float = 180.0,
                    no_think: bool = True):
        """流式调用：返回可迭代对象（逐块字节）；不可用返回 None。"""
        port = self.port
        if port <= 0:
            return None
        payload: dict[str, Any] = {
            "messages": messages, "max_tokens": max_tokens,
            "temperature": temperature, "stream": True,
        }
        if no_think:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json", "Connection": "close"},
                method="POST",
            )
            resp = urllib.request.urlopen(req, timeout=timeout_s)
            return resp
        except Exception as e:  # noqa: BLE001
            self._error = f"{type(e).__name__}: {e}"
            return None

    def complete_text(self, prompt: str, *, max_tokens: int = 256,
                      system: str = "", timeout_s: float = 180.0) -> str | None:
        """便捷：给一段 prompt，取回复文本。"""
        msgs: list[dict[str, Any]] = []
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.append({"role": "user", "content": prompt})
        body = self.chat(msgs, max_tokens=max_tokens, timeout_s=timeout_s)
        if not body:
            return None
        try:
            txt = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            return None
        txt = (txt or "").strip()
        return txt or None

    # ---------------------------------------------------------------- 空闲卸载
    def _start_idle_guard(self) -> None:
        if self._idle_thread is not None and self._idle_thread.is_alive():
            return

        def loop() -> None:
            while True:
                time.sleep(30)
                if not self._alive():
                    return
                if self._in_flight > 0:
                    continue
                idle = time.time() - max(self._last_call_at, self._started_at)
                if self.idle_unload_s > 0 and idle > self.idle_unload_s:
                    self.stop()
                    return

        self._idle_thread = threading.Thread(target=loop, name="helix-engine-idle", daemon=True)
        self._idle_thread.start()
