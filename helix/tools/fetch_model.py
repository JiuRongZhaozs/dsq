#!/usr/bin/env python3
"""下载 GGUF 模型。多源自动回退 + 断点续传。

实测（本机 Android proot 环境）:
  huggingface.co  → Network unreachable
  hf-mirror.com   → 502
  modelscope.cn   → 206 OK   ✅ 默认源

用法:
  python3 -m helix.tools.fetch_model --list
  python3 -m helix.tools.fetch_model qwen2.5-1.5b
"""

from __future__ import annotations

import argparse
import socket
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

MODELS_DIR = Path(__file__).resolve().parents[1] / "vendor" / "models"

CATALOG = {
    "qwen2.5-1.5b": {
        "ms_repo": "Qwen/Qwen2.5-1.5B-Instruct-GGUF",
        "hf_repo": "Qwen/Qwen2.5-1.5B-Instruct-GGUF",
        "file": "qwen2.5-1.5b-instruct-q4_k_m.gguf",
        "approx_gb": 1.0,
    },
    "qwen2.5-1.5b-q8": {
        "ms_repo": "Qwen/Qwen2.5-1.5B-Instruct-GGUF",
        "hf_repo": "Qwen/Qwen2.5-1.5B-Instruct-GGUF",
        "file": "qwen2.5-1.5b-instruct-q8_0.gguf",
        "approx_gb": 1.7,
    },
    "qwen2.5-3b": {
        "ms_repo": "Qwen/Qwen2.5-3B-Instruct-GGUF",
        "hf_repo": "Qwen/Qwen2.5-3B-Instruct-GGUF",
        "file": "qwen2.5-3b-instruct-q4_k_m.gguf",
        "approx_gb": 1.9,
    },
    # ── 社区魔改 / 蒸馏 / 端侧专用（P3 选型用）──
    # 质量优先：4B 非思考指令微调，IQ4_XS 约 2.27GB（本机可用 2.74GB）
    "qwen3-4b-2507": {
        "ms_repo": "unsloth/Qwen3-4B-Instruct-2507-GGUF",
        "hf_repo": "unsloth/Qwen3-4B-Instruct-2507-GGUF",
        "file": "Qwen3-4B-Instruct-2507-IQ4_XS.gguf",
        "approx_gb": 2.27,
    },
    "qwen3-4b-2507-q3": {
        "ms_repo": "unsloth/Qwen3-4B-Instruct-2507-GGUF",
        "hf_repo": "unsloth/Qwen3-4B-Instruct-2507-GGUF",
        "file": "Qwen3-4B-Instruct-2507-UD-Q3_K_XL.gguf",
        "approx_gb": 2.13,
    },
    "qwen3-1.7b": {
        "ms_repo": "unsloth/Qwen3-1.7B-GGUF",
        "hf_repo": "unsloth/Qwen3-1.7B-GGUF",
        "file": "Qwen3-1.7B-Q4_K_M.gguf",
        "approx_gb": 1.1,
    },
    "r1-distill-qwen1.5b": {
        "ms_repo": "unsloth/DeepSeek-R1-Distill-Qwen-1.5B-GGUF",
        "hf_repo": "unsloth/DeepSeek-R1-Distill-Qwen-1.5B-GGUF",
        "file": "DeepSeek-R1-Distill-Qwen-1.5B-Q4_K_M.gguf",
        "approx_gb": 1.1,
    },
    "glm-edge-1.5b": {
        "ms_repo": "ZhipuAI/glm-edge-1.5b-chat-gguf",
        "hf_repo": "ZhipuAI/glm-edge-1.5b-chat-gguf",
        "file": "ggml-model-Q4_K_M.gguf",
        "approx_gb": 1.1,
    },
    "llama-3.2-1b": {
        "ms_repo": "LLM-Research/Llama-3.2-1B-Instruct-GGUF",
        "hf_repo": "bartowski/Llama-3.2-1B-Instruct-GGUF",
        "file": "Llama-3.2-1B-Instruct-Q4_K_M.gguf",
        "approx_gb": 0.8,
    },
}


def _sources(spec: dict) -> list[str]:
    """按实测可用性排序：先 ModelScope，再 HF 官方，最后镜像。"""
    f = urllib.parse.quote(spec["file"], safe="")
    out = [
        f"https://modelscope.cn/api/v1/models/{spec['ms_repo']}/repo"
        f"?Revision=master&FilePath={f}",
        f"https://huggingface.co/{spec['hf_repo']}/resolve/main/{spec['file']}",
        f"https://hf-mirror.com/{spec['hf_repo']}/resolve/main/{spec['file']}",
    ]
    return out


def _total_size(url: str) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": "helix/0.1", "Range": "bytes=0-0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        cr = r.headers.get("Content-Range") or ""
        if "/" in cr:
            try:
                return int(cr.rsplit("/", 1)[1])
            except ValueError:
                return 0
        return int(r.headers.get("Content-Length") or 0)


def download(key: str, retries_per_source: int = 6) -> Path:
    spec = CATALOG[key]
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    dst = MODELS_DIR / spec["file"]

    for url in _sources(spec):
        host = urllib.parse.urlparse(url).netloc
        try:
            total = _total_size(url)
        except Exception as e:
            print(f"[skip] {host}: {type(e).__name__} {str(e)[:60]}", flush=True)
            continue
        if total <= 0:
            print(f"[skip] {host}: 拿不到文件大小", flush=True)
            continue
        print(f"[use ] {host}  total={total/1e6:.1f} MB", flush=True)

        for attempt in range(1, retries_per_source + 1):
            have = dst.stat().st_size if dst.exists() else 0
            if have >= total:
                print(f"完成: {dst} ({have/1e6:.1f} MB)", flush=True)
                return dst
            headers = {"User-Agent": "helix/0.1"}
            if have:
                headers["Range"] = f"bytes={have}-"
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=120) as r:
                    mode = "ab" if (have and r.status == 206) else "wb"
                    if mode == "wb":
                        have = 0
                    with open(dst, mode) as f:
                        done = have
                        last = time.time()
                        while True:
                            chunk = r.read(1 << 20)
                            if not chunk:
                                break
                            f.write(chunk)
                            done += len(chunk)
                            if time.time() - last > 4:
                                print(f"  {done/1e6:7.1f}/{total/1e6:7.1f} MB "
                                      f"{100*done/total:5.1f}%", flush=True)
                                last = time.time()
                if dst.stat().st_size >= total:
                    print(f"完成: {dst} ({total/1e6:.1f} MB)", flush=True)
                    return dst
                print(f"  续传中 ({dst.stat().st_size}/{total})", flush=True)
            except Exception as e:
                print(f"  attempt {attempt}: {type(e).__name__} {str(e)[:70]}", flush=True)
                time.sleep(min(20, 2 * attempt))
    raise SystemExit(f"全部源失败: {key}")


def main() -> int:
    ap = argparse.ArgumentParser(description="下载 GGUF 模型（多源回退 + 续传）")
    ap.add_argument("key", nargs="?", default="qwen2.5-1.5b")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()
    if args.list:
        for k, v in CATALOG.items():
            print(f"{k:16s} {v['approx_gb']:4.1f} GB  {v['ms_repo']}/{v['file']}")
        return 0
    if args.key not in CATALOG:
        raise SystemExit(f"未知模型: {args.key}")
    download(args.key)
    return 0


if __name__ == "__main__":
    socket.setdefaulttimeout(120)
    raise SystemExit(main())
