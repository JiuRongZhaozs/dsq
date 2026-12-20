#!/usr/bin/env python3
"""本地模型对照：为什么长任务**没法**在本地测，而短任务上 SCA 对本地特别值钱。

## 可行性先说清楚（这是本工具存在的理由之一）

本地实测吞吐（`helix/docs/ENV.md` + `local_smoke`）：**预填约 7.5 tok/s、生成约 3.76 tok/s**。
按这个速度：

| prompt 规模 | 仅预填耗时 | 结论 |
|---|---|---|
| ~300 token（micro） | ≈ 40 s | 可测 |
| ~2,900 token（短任务） | ≈ 6.5 min/次 | 勉强，12 条要 78 分钟 |
| ~124,500 token（长任务） | **≈ 4.6 小时/次** | **不可测** |

所以本地对照只做 `micro` 桶（约 300 token），长任务的本地数字**不存在**，
不是漏测——是物理上跑不完。本工具会把这张表打印出来，避免被误读成"本地也测了长任务"。

## 三个变体

| 变体 | 走哪 | 意义 |
|---|---|---|
| `cloud` | 云端，原样直传 | 基线 |
| `local` | 本地，原样直传 | 本地裸跑：300 token 预填就要几十秒 |
| `local_sca` | 本地 + SCA（SCP 帧） | **本工具的重点**：预填从 300 → ~40 token |

`local_sca` 的意义：本地推理的瓶颈是**预填**（7.5 tok/s），而 SCP 把上下文压成
两三条消息。云端压缩是为了省钱，本地压缩是为了**省时间**——同一套机制两个理由。

用法：
  python3 -m helix.tools.bench_local                 # 4 条 micro 任务
  python3 -m helix.tools.bench_local --per-bucket 6 --threads 2
"""

from __future__ import annotations

import argparse
import json
import os
import random
import signal
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.gateway.config import GatewayConfig  # noqa: E402
from helix.gateway.contract import ChatRequest  # noqa: E402
from helix.gateway.router import RouteDecision  # noqa: E402
from helix.gateway.server import Gateway  # noqa: E402
from helix.tools.local_smoke import SERVER_BIN, MODELS, chat, wait_health  # noqa: E402

OUT = Path("helix/data/reports/bench_local.json")


def _log(seed: int, lines: int, needle: str = "", at: float = 0.4) -> str:
    rnd = random.Random(seed)
    out = []
    hit = int(lines * at)
    for i in range(lines):
        if needle and i == hit:
            out.append(f"[step] t={i:03d} 注意：本次事故编号 {needle}，已登记。")
        out.append(f"[step] t={i:03d} id={rnd.randrange(10**5):05d} "
                   f"ok={rnd.choice(['true', 'false'])} ms={rnd.randrange(1, 900)}")
    return "\n".join(out)


def make_micro(n: int) -> list[dict]:
    tasks = []
    for i in range(n):
        code = f"LYRA-{3000 + i * 17}"
        msgs = [
            {"role": "system", "content": "只回答被问到的内容。"},
            {"role": "user", "content": "看下这段构建日志：\n" + _log(i, 25, needle=code)},
            {"role": "user", "content": "日志里出现的事故编号是什么？只回答编号本身。"},
        ]
        tasks.append({"tid": f"M{i}", "code": code, "messages": msgs})
    return tasks


def post_cloud(url: str, key: str, body: dict) -> tuple[bool, str, int, int, float, str]:
    data = json.dumps(body, ensure_ascii=False).encode()
    req = urllib.request.Request(
        url, data=data,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        return (False, "", 0, 0, (time.perf_counter() - t0) * 1000,
                f"HTTP {e.code}: {e.read()[:120]!r}")
    except Exception as e:  # noqa: BLE001
        return (False, "", 0, 0, (time.perf_counter() - t0) * 1000, str(e))
    ms = (time.perf_counter() - t0) * 1000
    u = d.get("usage") or {}
    detail = u.get("prompt_tokens_details") or {}
    try:
        text = str(d["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError):
        text = ""
    return (True, text, int(u.get("prompt_tokens") or 0),
            int(detail.get("cached_tokens") or 0), ms, "")


def post_local(port: int, msgs: list[dict], max_tokens: int) -> tuple[bool, str, int, int, float, str]:
    url = f"http://127.0.0.1:{port}/v1/chat/completions"
    body = json.dumps({"model": "local", "messages": msgs,
                       "max_tokens": max_tokens, "temperature": 0.0,
                       "stream": False}).encode()
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=1800) as r:
            d = json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        return (False, "", 0, 0, (time.perf_counter() - t0) * 1000, str(e))
    ms = (time.perf_counter() - t0) * 1000
    u = d.get("usage") or {}
    try:
        text = str(d["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError):
        text = ""
    return (True, text, int(u.get("prompt_tokens") or 0), 0, ms, "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-bucket", type=int, default=4)
    ap.add_argument("--port", type=int, default=8087)
    ap.add_argument("--threads", type=int, default=2, help="实测 -t 2 最优（-t 4 慢 30%%）")
    ap.add_argument("--ctx", type=int, default=2048)
    # 两端要给**不同**上限：云端是推理模型（reasoning 也算 completion，
    # 给 48 会直接把 content 吃空）；本地 Qwen2.5-3B 生成只有 3.76 tok/s，
    # 给 512 会让每次调用两分钟。这两个数不是随便写的。
    ap.add_argument("--max-tokens-cloud", type=int, default=512)
    ap.add_argument("--max-tokens-local", type=int, default=64)
    ap.add_argument("--json", default=str(OUT))
    ap.add_argument("--no-local", action="store_true", help="只跑云端基线（跳过起引擎）")
    ap.add_argument("--variants", default="cloud,local,local_sca",
                    help="要跑哪些变体（逗号分隔）。本地裸跑每次要 1–1.5 分钟，"
                         "只想补 SCA 那组时用 cloud,local_sca")
    ap.add_argument("--model", default="qwen2.5-3b-instruct-q4_k_m.gguf",
                    help="默认用历史实测最好的 3B（1.7B 实测只有 58.3%% 正确率）")
    args = ap.parse_args()

    url = os.environ.get("HELIX_CLOUD_URL", "").rstrip("/")
    url = url + ("/chat/completions" if url.endswith("/v1") else "/v1/chat/completions")
    key = os.environ.get("HELIX_CLOUD_KEY", "")
    model = os.environ.get("HELIX_CLOUD_MODEL", "")
    if not (url and key and model):
        print("缺少云端环境变量", file=sys.stderr)
        return 2

    print("=== 本地可行性（先看这张表，避免误读）===")
    print(f"{'prompt 规模':>14s} {'仅预填(7.5 tok/s)':>20s}  结论")
    for label, tok in (("300 (micro)", 300), ("2,900 (短)", 2900), ("124,500 (长)", 124500)):
        sec = tok / 7.5
        verdict = ("可测" if sec < 120 else
                   ("勉强（每次数分钟）" if sec < 900 else "**不可测**"))
        print(f"{label:>14s} {sec:>17.0f}s  {verdict}")
    print("→ 所以本工具只做 micro 桶；长任务的本地数字不存在（不是漏测）\n")

    tasks = make_micro(args.per_bucket)
    rows: list[dict] = []
    wanted = {v.strip() for v in args.variants.split(",") if v.strip()}

    # ── 云端基线 ────────────────────────────────────────────────
    print("── 变体 cloud（原样直传）──")
    for t in (tasks if "cloud" in wanted else []):
        body = {"model": model, "messages": t["messages"],
                "max_tokens": args.max_tokens_cloud, "temperature": 0.0}
        ok, text, pt, ct, ms, err = post_cloud(url, key, body)
        hit = ok and t["code"].lower() in text.lower()
        rows.append({"tid": t["tid"], "variant": "cloud", "ok": ok, "hit": hit,
                     "prompt_tokens": pt, "cached_tokens": ct, "ms": round(ms, 1),
                     "answer": text[:60], "error": err})
        print(f"  {t['tid']} {'✅' if hit else '❌'} {ms:7.0f}ms prompt={pt:>5} {text[:20]!r}",
              flush=True)

    if args.no_local or not ({"local", "local_sca"} & wanted):
        _report(rows, args)
        return 0

    # ── 本地裸跑 ────────────────────────────────────────────────
    if not SERVER_BIN.exists():
        print(f"缺少 llama-server: {SERVER_BIN}", file=sys.stderr)
        _report(rows, args)
        return 3
    gw_model = MODELS / args.model if args.model else None
    if gw_model is None or not gw_model.exists():
        gw_model = next(iter(sorted(MODELS.glob("*.gguf"))), None)
    if not gw_model:
        print(f"缺少模型权重（{MODELS}/*.gguf）", file=sys.stderr)
        return 3
    cmd = [str(SERVER_BIN), "-m", str(gw_model), "-c", str(args.ctx),
           "-t", str(args.threads), "--host", "127.0.0.1", "--port", str(args.port),
           "--no-webui", "-b", "256"]
    env = dict(os.environ, LD_LIBRARY_PATH=str(SERVER_BIN.parent))
    print(f"\n启动 llama-server（{Path(gw_model).name}, -t {args.threads}）...", flush=True)
    proc = subprocess.Popen(cmd, cwd=str(SERVER_BIN.parent), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            preexec_fn=os.setsid)
    try:
        if not wait_health(args.port, timeout=300):
            print("server 未就绪", file=sys.stderr)
            return 4
        print("就绪\n")

        def run_local(tag: str, variant: str, msgs: list[dict],
                      expect: str) -> None:
            ok, text, pt, _ct, ms, err = post_local(args.port, msgs,
                                                    args.max_tokens_local)
            hit = ok and expect.lower() in text.lower()
            print(f"  {tag} {'✅' if hit else '❌'} {ms:7.0f}ms prompt={pt:>5} "
                  f"{text[:20]!r}", flush=True)
            rows.append({"tid": tag, "variant": variant, "ok": ok,
                         "hit": hit, "prompt_tokens": pt, "cached_tokens": 0,
                         "ms": round(ms, 1), "answer": text[:60], "error": err})

        print("── 变体 local（原样直传）──")
        for t in (tasks if "local" in wanted else []):
            run_local(f"{t['tid']}-local", "local", t["messages"], t["code"])

        # ── 本地 + SCA（SCP 帧）────────────────────────────────
        print("\n── 变体 local_sca（SCP 压成两三条消息）──")
        cfg = GatewayConfig(cloud_url=url, cloud_key=key, cache_enabled=False,
                            context_mode="direct", route_policy="off",
                            memory_enabled=False, sca_enabled=True,
                            sca_mode="scp", mode="hybrid",
                            sca_cache_hit_rate=0.0, sca_max_fact_loss=0.3)
        gw = Gateway(cfg, artifact_layer=None)
        gw.cfg = cfg
        for t in (tasks if "local_sca" in wanted else []):
            req = ChatRequest.from_dict({"messages": t["messages"],
                                         "max_tokens": args.max_tokens_local,
                                         "model": model})
            body = gw._build_body(req, RouteDecision("cloud", "cloud"))
            run_local(f"{t['tid']}-local_sca", "local_sca",
                      body.get("messages") or [], t["code"])
    finally:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            proc.wait(timeout=15)
        except Exception:  # noqa: BLE001
            pass

    _report(rows, args)
    return 0


def _report(rows: list[dict], args) -> None:
    print("\n" + "=" * 84)
    print(f"{'变体':14s} {'质量':>7s} {'p50ms':>9s} {'p90ms':>9s} {'prompt均':>9s}")
    print("-" * 84)
    summary = {}
    for variant in ("cloud", "local", "local_sca"):
        sel = [r for r in rows if r["variant"] == variant]
        if not sel:
            continue
        lat = sorted(r["ms"] for r in sel)
        n = len(lat)
        q = sum(1 for r in sel if r["hit"]) / n
        row = {"n": n, "quality": q, "p50": lat[n // 2],
               "p90": lat[min(n - 1, int(0.9 * (n - 1)))],
               "prompt_mean": statistics.mean(r["prompt_tokens"] for r in sel)}
        summary[variant] = row
        print(f"{variant:14s} {q:>7.0%} {row['p50']:>9.0f} {row['p90']:>9.0f} "
              f"{row['prompt_mean']:>9.0f}")
    print("=" * 84)
    p = Path(args.json)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"summary": summary, "rows": rows},
                            ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果 -> {p}")


if __name__ == "__main__":
    raise SystemExit(main())
