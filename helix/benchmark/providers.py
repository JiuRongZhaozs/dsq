"""Provider 抽象：mock（离线建模）与 http（OpenAI 兼容，实测）。

契约要求的 ``generate(prompt) -> (answer, latency_ms, tokens)`` 在这里落地为
``Generation`` 数据类：前三个字段与契约完全一致（``answer`` / ``latency_ms`` /
``tokens``），另外带上 ``tokens_in / tokens_out / ok / error / meta`` 供成本与
错误分析使用。需要三元组时用 ``gen.triple()``。

两个实现都必须在**返回前自己计时**（wall clock），错误不能抛出，只能落进
``ok=False + error``，这样一条失败不会炸掉整批。
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import capability as cap
from . import evalset

DEFAULT_LOCAL_URL = "http://127.0.0.1:8080/v1"


@dataclass
class Generation:
    answer: str = ""
    latency_ms: float = 0.0
    tokens: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    ok: bool = True
    error: str = ""
    model: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def triple(self) -> tuple[str, float, int]:
        """契约三元组：(answer, latency_ms, tokens)。"""
        return self.answer, self.latency_ms, self.tokens


def stable_seed(*parts: str) -> int:
    """跨进程稳定的种子（不用 hash()，它在每个进程里加盐）。"""
    h = hashlib.sha256("|".join(parts).encode("utf-8")).digest()
    return int.from_bytes(h[:8], "big")


class MockProvider:
    """离线 provider：按候选的 params_b/quant 给出不同能力档（见 capability.py）。

    同 (候选, 任务) 必得同答案 + 同延迟 —— 确定性，可复算、可写单元测试。
    它**不是**"随机噪声"，而是"用建模的能力档去抽样一个伯努利正确性"：
    大模型/高精度量化 → p_correct 高 → 覆盖率与延迟同时上升。
    """

    kind = "mock"

    def __init__(self, candidate: dict, seed: int = 1337):
        self.candidate = candidate
        self.seed = int(seed)
        self.params_b = float(candidate.get("params_b") or 1.0)
        self.quant = candidate.get("quant") or "Q4_K_M"
        self.family = candidate.get("family") or "generic"
        self.est_ram_gb = float(candidate.get("est_ram_gb") or 0.0)
        self.label = "MOCK 模拟（非实测）"

    # -- 契约 ---------------------------------------------------------
    def generate(self, prompt: str, meta: dict | None = None) -> Generation:
        item = (meta or {}).get("item") or {}
        task_type = item.get("type") or cap.TYPE_EXTRACTION
        difficulty = float(item.get("difficulty", 0.5))
        item_id = item.get("id") or ""

        sk = cap.skill(self.params_b, self.quant, self.family, task_type)
        p = cap.p_correct(sk, difficulty)
        # 共同随机数（CRN）：同一条任务对所有候选共用同一个分位 u。
        # 这样候选之间"谁答对哪条题"是耦合的（强模型是弱模型的超集），
        # 比较不受 80 条小样本的独立抽样噪声干扰 —— 排序差异才可信。
        u = random.Random(stable_seed("crn", str(self.seed), item_id)).random()
        intended_correct = u < p
        rng = random.Random(stable_seed("wrong", str(self.seed),
                                        self.candidate.get("id", ""), item_id))
        if intended_correct:
            answer = evalset.render_gold(item) if item else ""
        else:
            answer = evalset.render_wrong(item, rng) if item else ""

        t_in = evalset.estimate_tokens(prompt)
        # 延迟按该任务类型的典型生成长度算（见 evalset.EXPECTED_OUT_TOKENS 的说明）
        t_out = evalset.expected_output_tokens(item)
        lat_rng = random.Random(stable_seed("lat", str(self.seed),
                                            self.candidate.get("id", ""), item_id))
        lat = cap.latency_ms(self.params_b, self.quant, t_in, t_out, rng=lat_rng)
        return Generation(
            answer=answer,
            latency_ms=round(lat, 1),
            tokens=t_out,
            tokens_in=t_in,
            tokens_out=t_out,
            ok=True,
            model=f"{self.candidate.get('name', '?')}@{self.quant}",
            meta={
                "task_type": task_type,
                "difficulty": difficulty,
                "skill": round(sk, 4),
                "p_correct": round(p, 4),
                "intended_correct": intended_correct,
                "mock": True,
            },
        )

    def describe(self) -> dict:
        return {
            "kind": "mock",
            "label": self.label,
            "detail": "能力档由 capability.py 依 params_b/quant 建模，延迟/能耗为建模值",
        }


class HttpProvider:
    """OpenAI 兼容 HTTP provider（llama.cpp server / MLC / vLLM / LM Studio 都适用）。

    复用 runner 的同一套 env：
      HELIX_LOCAL_URL    默认 http://127.0.0.1:8080/v1
      HELIX_LOCAL_KEY    可选 Bearer token
      HELIX_LOCAL_MODEL  可选 model 名覆盖（llama.cpp 一般忽略）
      HELIX_LOCAL_TIMEOUT 秒，默认 60
      HELIX_BENCH_URL    可选，benchmark 专用覆盖
    """

    kind = "http"

    def __init__(self, candidate: dict, base_url: str | None = None,
                 api_key: str | None = None, model: str | None = None,
                 timeout: float | None = None, max_tokens: int | None = None):
        self.candidate = candidate
        self.base_url = (
            base_url
            or os.environ.get("HELIX_BENCH_URL")
            or os.environ.get("HELIX_LOCAL_URL")
            or DEFAULT_LOCAL_URL
        ).rstrip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("HELIX_LOCAL_KEY", "")
        self.model = (
            model
            or candidate.get("model_id")
            or os.environ.get("HELIX_LOCAL_MODEL")
            or candidate.get("name")
            or "local"
        )
        self.timeout = float(timeout or os.environ.get("HELIX_LOCAL_TIMEOUT") or 60)
        self.max_tokens = int(
            max_tokens or os.environ.get("HELIX_BENCH_MAX_TOKENS") or 256
        )
        self.label = f"实测（HTTP: {self.base_url}）"

    @property
    def endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return self.base_url + "/chat/completions"

    def _headers(self) -> dict:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def __repr__(self) -> str:
        return f"HttpProvider({self.endpoint}, model={self.model!r})"

    def generate(self, prompt: str, meta: dict | None = None) -> Generation:
        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.0,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        t_in = evalset.estimate_tokens(prompt)
        t0 = time.perf_counter()
        try:
            req = urllib.request.Request(self.endpoint, data=data, headers=self._headers(),
                                         method="POST")
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            latency = (time.perf_counter() - t0) * 1000.0
            obj = json.loads(raw)
        except urllib.error.HTTPError as e:
            latency = (time.perf_counter() - t0) * 1000.0
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            return Generation("", round(latency, 1), 0, t_in, 0, False,
                              f"HTTP {e.code}: {detail}".strip(), self.model)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            latency = (time.perf_counter() - t0) * 1000.0
            return Generation("", round(latency, 1), 0, t_in, 0, False,
                              f"连接失败: {e}", self.model)
        except json.JSONDecodeError as e:
            latency = (time.perf_counter() - t0) * 1000.0
            return Generation("", round(latency, 1), 0, t_in, 0, False,
                              f"响应不是 JSON: {e}", self.model)

        try:
            answer = obj["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            try:   # 少量 server 走 /completions 风格
                answer = obj["choices"][0]["text"] or ""
            except (KeyError, IndexError, TypeError):
                answer = ""
        usage = obj.get("usage") or {}
        t_out = int(usage.get("completion_tokens") or evalset.estimate_tokens(answer))
        t_in_real = int(usage.get("prompt_tokens") or t_in)
        return Generation(
            answer=answer.strip(),
            latency_ms=round(latency, 1),
            tokens=t_out,
            tokens_in=t_in_real,
            tokens_out=t_out,
            ok=True,
            model=obj.get("model") or self.model,
        )

    def health(self, timeout: float = 8.0) -> tuple[bool, str]:
        """轻量健康检查：发 1 个 token 的请求，确认 endpoint 真的活着。"""
        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": "ping"}],
            "temperature": 0.0,
            "max_tokens": 1,
            "stream": False,
        }
        try:
            req = urllib.request.Request(
                self.endpoint,
                data=json.dumps(body).encode("utf-8"),
                headers=self._headers(),
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp.read()
            return True, "ok"
        except urllib.error.HTTPError as e:
            return False, f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001 - 健康检查只关心"活/不活"
            return False, f"{type(e).__name__}: {e}"

    def describe(self) -> dict:
        return {
            "kind": "http",
            "label": self.label,
            "detail": {
                "endpoint": self.endpoint,
                "model": self.model,
                "timeout_s": self.timeout,
                "max_tokens": self.max_tokens,
            },
        }


DEFAULT_LLAMA_SERVER = (Path(__file__).resolve().parents[1]
                        / "vendor" / "llama-b13494" / "llama-server")


def find_llama_server(explicit: str | None = None) -> str | None:
    """定位 llama-server 二进制：显式参数 > env > vendor 目录 > PATH。"""
    for cand in (explicit, os.environ.get("HELIX_LLAMA_SERVER"),
                 str(DEFAULT_LLAMA_SERVER)):
        if cand and Path(cand).exists():
            return str(Path(cand).resolve())
    return shutil.which("llama-server")


def guess_quant_from_name(name: str) -> str:
    """从文件名猜量化档（xxx-Q4_K_M.gguf）。猜不到按 Q4_K_M。"""
    up = (name or "").upper()
    for q in ("Q8_0", "Q6_K", "Q5_K_M", "Q4_K_M", "Q4_0", "Q3_K_M", "Q2_K"):
        if q in up:
            return q
    if "FP16" in up or "F16" in up:
        return "FP16"
    return "Q4_K_M"


def guess_params_from_name(name: str) -> float:
    """从文件名猜参数量（B）：qwen2.5-1.5b-instruct → 1.5。猜不到返回 0。"""
    import re
    m = re.search(r"(\d+(?:\.\d+)?)\s*[bB](?![a-zA-Z])", name or "")
    if m:
        try:
            v = float(m.group(1))
            if 0.05 <= v <= 200:
                return v
        except ValueError:
            pass
    return 0.0


class LlamaServer:
    """托管一个 llama-server 子进程，供 HttpProvider 做**实测**。

    为什么需要它：手机上 2.6 GB 内存装不下第二个模型，所以「实测选型」只能
    一次装一个模型、跑完再换。本类负责：挑空闲端口 → 启动 → 等 /health 就绪
    → 交出一个 OpenAI 兼容 provider → 退出时回收（terminate/kill + 关日志）。

    用法::

        with LlamaServer(model_path="/root/models/qwen2.5-1.5b-q4.gguf") as srv:
            provider = srv.provider(candidate)
            result = run_candidate(provider, candidate, items, budget)

    失败时抛出 RuntimeError，错误信息里带 llama-server 日志尾部 30 行。
    """

    def __init__(self, model_path: str | Path, binary: str | None = None,
                 host: str = "127.0.0.1", port: int | None = None,
                 ctx: int = 2048, threads: int = 2, threads_batch: int | None = None,
                 startup_timeout: float = 240.0, extra_args: list[str] | None = None,
                 log_path: str | Path | None = None):
        self.model_path = str(Path(model_path).expanduser())
        self.binary = find_llama_server(binary)
        self.host = host
        self.port = int(port) if port else _free_port(host)
        self.ctx = int(ctx)
        self.threads = int(threads)
        self.threads_batch = int(threads_batch) if threads_batch else self.threads
        self.startup_timeout = float(startup_timeout)
        self.extra_args = list(extra_args or [])
        self.log_path = Path(log_path) if log_path else Path(
            tempfile.mkstemp(prefix="helix-llama-server-", suffix=".log")[1])
        self.proc: subprocess.Popen | None = None
        self.startup_s: float = 0.0
        self.log = None

    # -- 命令与 URL -------------------------------------------------
    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/v1"

    def command(self) -> list[str]:
        if not self.binary:
            raise RuntimeError(
                "找不到 llama-server：请用 --llama-server 指定，或设置 HELIX_LLAMA_SERVER，"
                f"或确认 {DEFAULT_LLAMA_SERVER} 存在")
        cmd = [self.binary, "-m", self.model_path,
               "--host", self.host, "--port", str(self.port),
               "-c", str(self.ctx), "-t", str(self.threads),
               "-tb", str(self.threads_batch)]
        cmd += self.extra_args
        return cmd

    # -- 生命周期 ---------------------------------------------------
    def start(self) -> "LlamaServer":
        if not Path(self.model_path).exists():
            raise FileNotFoundError(f"模型文件不存在: {self.model_path}")
        cmd = self.command()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log = open(self.log_path, "w", encoding="utf-8", errors="replace")
        self.log.write("$ " + " ".join(cmd) + "\n")
        self.log.flush()
        t0 = time.perf_counter()
        self.proc = subprocess.Popen(
            cmd, stdout=self.log, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, close_fds=True,
        )
        try:
            self._wait_ready()
        except Exception:
            self.stop()
            raise
        self.startup_s = round(time.perf_counter() - t0, 1)
        return self

    def _wait_ready(self) -> None:
        deadline = time.time() + self.startup_timeout
        health = f"http://{self.host}:{self.port}/health"
        while time.time() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise RuntimeError(
                    f"llama-server 启动即退出（code={self.proc.returncode}）。日志尾部：\n"
                    + self.log_tail())
            try:
                with urllib.request.urlopen(health, timeout=2) as resp:
                    if resp.status == 200:
                        return
            except urllib.error.HTTPError as e:
                if e.code not in (503, 500, 404):   # 503 = 还在加载模型
                    pass
            except Exception:
                pass
            time.sleep(0.4)
        raise RuntimeError(
            f"llama-server 在 {self.startup_timeout:.0f}s 内没就绪（{health}）。日志尾部：\n"
            + self.log_tail())

    def log_tail(self, n: int = 30) -> str:
        try:
            if self.log is not None:
                self.log.flush()
            lines = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(lines[-n:])
        except OSError:
            return "(日志不可读)"

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        if self.log is not None:
            try:
                self.log.close()
            except OSError:
                pass
            self.log = None

    def provider(self, candidate: dict, **kw) -> "HttpProvider":
        return HttpProvider(candidate, base_url=self.base_url,
                            timeout=kw.pop("timeout", 120.0), **kw)

    def warmup(self, candidate: dict) -> bool:
        """一次 1-token 的空跑：把权重 page-in / 图预热掉，避免第一条任务背冷启动。"""
        try:
            gen = self.provider(candidate, max_tokens=1).generate("ping")
            return gen.ok
        except Exception:
            return False

    def describe(self) -> dict:
        return {"model_path": self.model_path, "binary": self.binary,
                "endpoint": self.base_url, "ctx": self.ctx,
                "threads": self.threads, "startup_s": self.startup_s,
                "log": str(self.log_path), "pid": (self.proc.pid if self.proc else None)}

    def __enter__(self) -> "LlamaServer":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def _free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def provider_for(kind: str, candidate: dict, seed: int = 1337, **kw):
    if kind == "http":
        return HttpProvider(candidate, **kw)
    return MockProvider(candidate, seed=seed)


def resolve_provider_kind(requested: str, demo: bool, candidates: list[dict],
                          seed: int = 1337) -> tuple[str, str]:
    """决定本次跑 mock 还是 http。返回 (kind, fallback_reason)。

    auto 规则：--demo 一律 mock；否则先做健康检查，活着就实测，否则回退 mock
    并**在报告顶部注明回退原因**（绝不把回退结果当实测）。
    """
    requested = (requested or "auto").lower()
    if requested == "mock":
        return "mock", ""
    if requested == "http":
        return "http", ""
    if demo:
        return "mock", ""
    if not candidates:
        return "mock", "没有候选"
    probe = HttpProvider(candidates[0])
    ok, detail = probe.health()
    if ok:
        return "http", ""
    return "mock", f"HTTP 探活失败（{detail}），已回退 mock；报告数据来源标注为 MOCK"
