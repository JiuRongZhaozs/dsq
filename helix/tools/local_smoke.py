#!/usr/bin/env python3
"""本地推理冒烟测试：起 llama-server → 打一次 chat completion → 报延迟与吞吐。

这是 HELIX 的 L1 执行层第一次真实落地验证。跑通意味着：
  runner 的 local 适配器（OpenAI 兼容）有了真实后端，p_L / κ 可以开始测。

用法:
  python3 -m helix.tools.local_smoke                      # 默认模型 + 默认 prompt
  python3 -m helix.tools.local_smoke --n-predict 256
  python3 -m helix.tools.local_smoke --keep               # 不杀 server（供 runner 复用）
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

HELIX = Path(__file__).resolve().parents[1]
VENDOR = HELIX / "vendor"
SERVER_BIN = VENDOR / "llama-b13494" / "llama-server"
MODELS = VENDOR / "models"

DEFAULT_PROMPT = (
    "用一句话说明：为什么本地小模型需要专门的结构化输出约束？"
)


def wait_health(port: int, timeout: float = 180.0) -> bool:
    url = f"http://127.0.0.1:{port}/health"
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def chat(port: int, prompt: str, n_predict: int, timeout: float = 180.0) -> dict:
    url = f"http://127.0.0.1:{port}/v1/chat/completions"
    body = json.dumps({
        "model": "local",
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": n_predict,
        "temperature": 0.2,
        "stream": False,
    }).encode()
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        payload = json.loads(r.read())
    latency_ms = (time.perf_counter() - t0) * 1000
    usage = payload.get("usage") or {}
    text = (payload.get("choices") or [{}])[0].get("message", {}).get("content", "")
    return {
        "answer": text,
        "latency_ms": latency_ms,
        "tokens_in": usage.get("prompt_tokens", 0),
        "tokens_out": usage.get("completion_tokens", 0),
        "timings": payload.get("timings") or {},
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="本地推理冒烟测试")
    ap.add_argument("--model", default="", help="GGUF 路径，默认取 models/ 下第一个 *.gguf")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--ctx", type=int, default=2048)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--n-predict", type=int, default=128)
    ap.add_argument("--prompt", default=DEFAULT_PROMPT)
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()

    if not SERVER_BIN.exists():
        print(f"缺少 llama-server: {SERVER_BIN}", file=sys.stderr)
        return 2
    model = Path(args.model) if args.model else next(iter(sorted(MODELS.glob("*.gguf"))), None)
    if not model or not Path(model).exists():
        print(f"缺少模型权重（{MODELS}/*.gguf）", file=sys.stderr)
        return 2

    size_gb = Path(model).stat().st_size / 1e9
    print(f"model = {Path(model).name}  ({size_gb:.2f} GB)")
    print(f"bin   = {SERVER_BIN}")

    cmd = [
        str(SERVER_BIN), "-m", str(model),
        "-c", str(args.ctx), "-t", str(args.threads),
        "--host", "127.0.0.1", "--port", str(args.port),
        "--no-webui", "-b", "256",
    ]
    env = dict(os.environ, LD_LIBRARY_PATH=str(SERVER_BIN.parent))
    print("启动 llama-server ...", flush=True)
    t_start = time.perf_counter()
    proc = subprocess.Popen(cmd, cwd=str(SERVER_BIN.parent), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            preexec_fn=os.setsid)

    try:
        if not wait_health(args.port):
            print("server 未在超时内就绪", file=sys.stderr)
            return 3
        boot_ms = (time.perf_counter() - t_start) * 1000
        print(f"就绪，启动耗时 {boot_ms/1000:.1f}s\n")

        r = chat(args.port, args.prompt, args.n_predict)
        print("--- prompt ---")
        print(args.prompt)
        print("--- answer ---")
        print(r["answer"][:600])
        print("--- 指标 ---")
        print(f"latency      : {r['latency_ms']:.0f} ms")
        print(f"tokens in/out: {r['tokens_in']} / {r['tokens_out']}")
        t = r["timings"]
        if t.get("predicted_per_second"):
            print(f"生成速度     : {t['predicted_per_second']:.1f} tok/s")
            print(f"首 token     : {t['prompt_ms']:.0f} ms (prefill)")
        print("\n结论: 本地推理链路可用。runner 可用 HELIX_LOCAL_URL="
              f"http://127.0.0.1:{args.port}/v1")
        return 0
    finally:
        if args.keep:
            print(f"\n[--keep] server 仍在运行 pid={proc.pid} port={args.port}")
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                proc.wait(timeout=10)
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
