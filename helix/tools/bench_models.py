#!/usr/bin/env python3
"""本地模型选型对比台：同一批任务、同一套判分，跑不同 GGUF。

为什么必须做这件事：
    我们之前所有"本地不行"的结论，都**只测过一个基座模型**（Qwen2.5-1.5B-Instruct）。
    而"选型即训练"——在不训练的世界里，选哪个权重就是唯一一次"训练"。
    社区蒸馏/端侧专用模型（Qwen3、R1-Distill、GLM-Edge）很可能大幅优于基座。

用法:
  python3 -m helix.tools.bench_models --model helix/vendor/models/Qwen3-1.7B-Q4_K_M.gguf --name qwen3-1.7b
  python3 -m helix.tools.bench_models --report          # 汇总已跑过的所有模型

设计约束:
  * 每个模型单独起/停 llama-server，端口固定 8099
  * 结果**逐条增量落盘**（工具调用可能被中断），可续跑
  * 判分统一走 helix.core.grade（结构感知），不另立口径
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.core import DATA_DIR, apply_policy, grade, load_json, save_json  # noqa: E402

VENDOR = Path(__file__).resolve().parents[1] / "vendor"
SERVER = VENDOR / "llama-b13494" / "llama-server"
RESULTS = DATA_DIR / "bench" / "models.jsonl"
TASKS = ("helix/data/raw/classify_fresh1.jsonl", "helix/data/raw/classify_extra3.jsonl")

# 不同模型家族需要的提示后缀（Qwen3 默认开思考，分类任务要显式关掉）
SUFFIX = {"qwen3": " /no_think", "r1": "", "glm": "", "qwen2.5": ""}

PROMPT = ("把下面这句话分类为【投诉/咨询/表扬/其他】之一，只输出类别两个字，不要解释。\n\n{body}")


def pick_tasks(limit: int) -> list[dict]:
    rows: list[dict] = []
    for f in TASKS:
        p = Path(f)
        if not p.exists():
            continue
        rows += [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
    # 按标签均衡抽样
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(r["gold"], []).append(r)
    per = max(1, limit // max(1, len(by)))
    out: list[dict] = []
    for gold, items in by.items():
        out.extend(items[:per])
    return out[:limit]


def wait_ready(port: int, timeout: float = 120.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    return False


def call(port: int, prompt: str, max_tokens: int = 24, retries: int = 2,
         no_think: bool = False) -> tuple[str, float]:
    payload = {"model": "local",
               "messages": [{"role": "user", "content": prompt}],
               "max_tokens": max_tokens, "temperature": 0.0}
    if no_think:
        # Qwen3 的正确关闭方式：通过 chat template 参数，而不是提示词后缀
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    data = json.dumps(payload).encode()
    t0 = time.perf_counter()
    for k in range(retries):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions",
                                         data=data,
                                         headers={"Content-Type": "application/json",
                                                  "Connection": "close"}, method="POST")
            with urllib.request.urlopen(req, timeout=120) as r:
                d = json.loads(r.read())
            txt = ((d.get("choices") or [{}])[0].get("message", {}) or {}).get("content", "")
            return txt.strip(), (time.perf_counter() - t0) * 1000
        except Exception:  # noqa: BLE001
            time.sleep(1)
    return "", (time.perf_counter() - t0) * 1000


def done_ids(name: str) -> set[str]:
    if not RESULTS.exists():
        return set()
    ids = set()
    for line in RESULTS.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if d.get("model") == name:
            ids.add(d.get("task_id", ""))
    return ids


def run_model(model: str, name: str, limit: int, port: int = 8099,
              ctx: int = 1024, apply_reorder: bool = False) -> int:
    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    tasks = pick_tasks(limit)
    already = done_ids(name)
    todo = [t for i, t in enumerate(tasks) if str(i) not in already]
    print(f"{name}: 任务 {len(tasks)} 条，已完成 {len(already)}，待跑 {len(todo)}", flush=True)
    if not todo:
        return report()

    suffix = next((v for k, v in SUFFIX.items() if k in name.lower()), "")
    proc = subprocess.Popen(
        [str(SERVER), "-m", model, "-c", str(ctx), "-t", "2",
         "--host", "127.0.0.1", "--port", str(port), "--no-webui"],
        cwd=str(SERVER.parent),
        env=dict(os.environ, LD_LIBRARY_PATH=str(SERVER.parent)),
        stdin=subprocess.DEVNULL,
        stdout=open("/tmp/bench_server.log", "wb"),
        stderr=subprocess.STDOUT,
        preexec_fn=os.setsid,
    )
    try:
        if not wait_ready(port):
            print("server 未就绪，日志尾部：", file=sys.stderr)
            try:
                tail = Path("/tmp/bench_server.log").read_text(errors="replace").splitlines()[-8:]
                for ln in tail:
                    print("   ", ln, file=sys.stderr)
            except Exception:  # noqa: BLE001
                pass
            return 2
        ok = n = 0
        with open(RESULTS, "a", encoding="utf-8") as fh:
            for i, t in enumerate(tasks):
                if str(i) in already:
                    continue
                idx = tasks.index(t)
                body = t["text"]
                prompt = PROMPT.format(body=body)
                if apply_reorder:
                    prompt = apply_policy(prompt, "reorder", skill="classify")
                ans, ms = call(port, prompt + suffix,
                               no_think="qwen3" in name.lower())
                correct = bool(grade(ans, t["gold"]))
                ok += correct
                n += 1
                fh.write(json.dumps({"model": name, "task_id": str(idx), "gold": t["gold"],
                                     "answer": ans[:80], "correct": correct,
                                     "latency_ms": round(ms, 1)}, ensure_ascii=False) + "\n")
                fh.flush()
                if n % 10 == 0:
                    print(f"  {n}/{len(todo)}  当前准确率 {ok/n:.0%}", flush=True)
        print(f"\n{name}: 本批 {ok}/{n} = {ok/n if n else 0:.1%}")
    finally:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:  # noqa: BLE001
            pass
    return report()


def report() -> int:
    if not RESULTS.exists():
        print("还没有结果")
        return 0
    agg: dict[str, dict] = {}
    for line in RESULTS.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        d = json.loads(line)
        a = agg.setdefault(d["model"], {"n": 0, "ok": 0, "lat": []})
        a["n"] += 1
        a["ok"] += bool(d["correct"])
        a["lat"].append(d["latency_ms"])
    print(f"\n{'模型':28s} {'n':>4} {'准确率':>7} {'中位延迟':>9}")
    for name, a in sorted(agg.items(), key=lambda x: -x[1]["ok"] / max(1, x[1]["n"])):
        lat = sorted(a["lat"])
        med = lat[len(lat) // 2] if lat else 0
        print(f"{name:28s} {a['n']:>4} {a['ok']/a['n']:>6.1%} {med:>8.0f}ms")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="")
    ap.add_argument("--name", default="")
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--ctx", type=int, default=1024)
    ap.add_argument("--reorder", action="store_true", help="启用标签顺序校准")
    ap.add_argument("--report", action="store_true")
    args = ap.parse_args()
    if args.report or not args.model:
        return report()
    name = args.name or Path(args.model).stem
    return run_model(args.model, name, args.limit, args.port, args.ctx, args.reorder)


if __name__ == "__main__":
    raise SystemExit(main())
