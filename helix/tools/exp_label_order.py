#!/usr/bin/env python3
"""实验：标签顺序偏置对分类准确率的影响。

背景：实测发现本地 Qwen1.5B 在 4 分类上把 `咨询`/`其他` 系统性答成 `投诉`，
而 `投诉` 正是指令里第一个列出的标签。n=24 抽样上换顺序可让准确率在
62.5%–79.2% 之间摆动（16.7pp），本脚本在全量上验证并测投票集成。

用法:
  python3 -m helix.tools.exp_label_order --port 8090 --orders 0 3
  python3 -m helix.tools.exp_label_order --port 8090 --all-orders --limit 70
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.core import load_traces  # noqa: E402

TRACE = "helix/data/logs/traces_bench.jsonl"
ORDERS = [
    ["投诉", "咨询", "表扬", "其他"],
    ["咨询", "其他", "投诉", "表扬"],
    ["表扬", "其他", "咨询", "投诉"],
    ["其他", "表扬", "咨询", "投诉"],
]
BODY = re.compile(r"(把下面这句话分类为)【[^】]*】(之一.*)$", re.S)
VALID = {"投诉", "咨询", "表扬", "其他"}


def relabel(text: str, order: list[str]) -> str:
    return BODY.sub(lambda m: m.group(1) + "【" + "/".join(order) + "】" + m.group(2), text)


def call(port: int, prompt: str, tries: int = 5) -> str:
    data = json.dumps({"model": "local",
                       "messages": [{"role": "user", "content": prompt}],
                       "max_tokens": 8, "temperature": 0.0}).encode()
    last: Exception | None = None
    for k in range(tries):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions",
                                         data=data,
                                         headers={"Content-Type": "application/json",
                                                  "Connection": "close"}, method="POST")
            with urllib.request.urlopen(req, timeout=150) as r:
                d = json.loads(r.read())
            return (d.get("choices") or [{}])[0].get("message", {}).get("content", "").strip()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1 + k)
    raise last  # type: ignore[misc]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--orders", type=int, nargs="*", default=[0, 3])
    ap.add_argument("--all-orders", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default="helix/data/reports/label_order.json")
    args = ap.parse_args()

    picked = list(range(len(ORDERS))) if args.all_orders else args.orders
    T = [t for t in load_traces(TRACE) if t.task.skill == "classify"]
    if args.limit:
        T = T[: args.limit]
    n = len(T)
    print(f"n={n}  orders={picked}", flush=True)

    hits = {i: 0 for i in picked}
    vote_ok = 0
    conf: Counter = Counter()
    t0 = time.time()
    for idx, t in enumerate(T, 1):
        gold = t.task.meta.get("gold", "")
        preds = []
        for i in picked:
            a = call(args.port, relabel(t.task.text, ORDERS[i])).strip("【】[] ")
            a = a if a in VALID else "<inv>"
            preds.append(a)
            if a == gold:
                hits[i] += 1
        if len(preds) >= len(ORDERS):
            top = Counter(preds).most_common(1)[0][0]
            if top == gold:
                vote_ok += 1
            conf[(gold, top)] += 1
        if idx % 10 == 0:
            el = time.time() - t0
            print(f"  {idx}/{n}  {el:.0f}s  (eta {el / idx * (n - idx):.0f}s)", flush=True)

    print(f"\n用时 {time.time() - t0:.0f}s", flush=True)
    print(f"{'策略':30s} {'准确率':>8}", flush=True)
    for i in picked:
        print(f"{'单次: ' + '/'.join(ORDERS[i]):30s} {hits[i] / n:>7.1%}", flush=True)
    if len(picked) == len(ORDERS):
        print(f"{'多数投票（4 次顺序）':30s} {vote_ok / n:>7.1%}", flush=True)
        print("\n=== 投票后混淆 ===", flush=True)
        for (g, p), k in conf.most_common(8):
            print(f"  {'✓' if g == p else '✗'} gold={g:4s} pred={p:4s} ×{k}", flush=True)

    from helix.core import save_json
    save_json(args.out, {"n": n,
                         "single": {"/".join(ORDERS[i]): hits[i] / n for i in picked},
                         "vote": vote_ok / n if len(picked) == len(ORDERS) else None,
                         "confusion": {f"{g}->{p}": k for (g, p), k in conf.most_common()}})
    print(f"\n结果 -> {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
