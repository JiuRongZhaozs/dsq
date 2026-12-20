#!/usr/bin/env python3
"""生成 P0 评测任务集（200 条），供双跑批量使用。

设计原则：
  * 四条技能线按「输出长度」分布（这是实测得到的真实自变量）：
        classify  70 条 → 输出 ~2 token   （本地热缓存 0.3s，应本地赢）
        extract   70 条 → 输出 30-60 token（本地 4-8s，临界）
        rewrite   30 条 → 输出 20-40 token
        summarize 30 条 → 输出 40-80 token（本地必败）
  * **每条都带 gold**，否则 p_L 无法计算。classify/extract 的 gold 可机器判定，
    rewrite/summarize 的 gold 只是云端参考答案（报告里必须区分）。
  * 全部标注 `source=gen` + `meta.synthetic=true`，**绝不能冒充真实用户流量**。

用法：
  python3 -m helix.tools.gen_tasks --n 200 --out helix/data/raw/tasks_bench.jsonl
"""

from __future__ import annotations

import argparse
import json
import os
import random
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.core import DATA_DIR, ensure_dirs, save_json  # noqa: E402

OUT_DIR = DATA_DIR / "raw"
SEEDS = OUT_DIR / "tasks_real.jsonl"

PLAN = [
    ("classify",  70, "把下面这句话分类为【投诉/咨询/表扬/其他】之一，只输出类别两个字，不要任何解释。"),
    ("extract",   70, "从下面这句话里抽取信息，只输出 JSON，不要任何解释。字段：name,date,city,qty,total。缺失字段填 null。"),
    ("rewrite",   30, "把下面这句话改写成更正式、更书面的表达，只输出改写结果本身。"),
    ("summarize", 30, "把下面这段话总结成一句不超过 25 字的话，只输出总结本身。"),
]

SYS = (
    "你是 HELIX 评测集的出题器。必须只输出一个 JSON 数组，不要代码块围栏，不要解释。\n"
    "每个元素形如：{\"text\": \"给模型的任务原文\", \"gold\": \"标准答案\"}。\n"
    "要求：场景真实（办公/电商/客服/日程/财务/物流/技术等），句子长短有变化，"
    "不要出现「示例」「测试」等字眼，不要重复同一句式，gold 必须严格符合任务要求。\n"
)


def _cloud_key() -> tuple[str, str, str]:
    url = os.getenv("HELIX_CLOUD_URL", "").rstrip("/")
    key = os.getenv("HELIX_CLOUD_KEY", "")
    model = os.getenv("HELIX_CLOUD_MODEL", "")
    if not (url and key):
        raise SystemExit("缺少 HELIX_CLOUD_URL / HELIX_CLOUD_KEY")
    return url, key, model or "deepseek-v4.1-flash-1017"


def _call(prompt: str, max_tokens: int = 3000) -> str:
    url, key, model = _cloud_key()
    body = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": SYS},
                     {"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.9,
    }).encode()
    req = urllib.request.Request(url + "/chat/completions", data=body,
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Bearer {key}"}, method="POST")
    with urllib.request.urlopen(req, timeout=180) as r:
        d = json.loads(r.read())
    return (d.get("choices") or [{}])[0].get("message", {}).get("content", "")


def _parse_array(text: str) -> list[dict]:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1]
        t = t.rsplit("```", 1)[0]
    i, j = t.find("["), t.rfind("]")
    if i < 0 or j <= i:
        return []
    try:
        arr = json.loads(t[i:j + 1])
    except json.JSONDecodeError:
        return []
    out = []
    for x in arr:
        if isinstance(x, dict) and x.get("text") and x.get("gold") is not None:
            out.append({"text": str(x["text"]).strip(), "gold": str(x["gold"]).strip()})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--out", default=str(OUT_DIR / "tasks_bench.jsonl"))
    ap.add_argument("--batch", type=int, default=10)
    args = ap.parse_args()
    ensure_dirs()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    seeds: list[str] = []
    if SEEDS.exists():
        for line in SEEDS.read_text(encoding="utf-8").splitlines():
            if line.strip():
                seeds.append(json.loads(line)["text"])
    random.seed(42)
    random.shuffle(seeds)

    rows: list[dict] = []
    for skill, want, instruction in PLAN:
        got = 0
        attempt = 0
        while got < want and attempt < 30:
            attempt += 1
            need = min(args.batch, want - got)
            seed_txt = ""
            if seeds:
                picks = random.sample(seeds, min(4, len(seeds)))
                seed_txt = ("\n参考这些真实用户问题的风格（不要照抄内容）：\n"
                            + "\n".join(f"- {s[:80]}" for s in picks))
            prompt = (f"技能【{skill}】，{instruction}\n"
                      f"请生成 {need} 条。{seed_txt}")
            try:
                raw = _call(prompt)
                items = _parse_array(raw)
            except Exception as e:
                print(f"  ! {skill} 批次失败: {type(e).__name__} {str(e)[:60]}", flush=True)
                time.sleep(2)
                continue
            for it in items:
                if got >= want:
                    break
                rows.append({
                    "task_id": f"{skill}-{got:03d}",
                    "text": f"{instruction}\n\n{it['text']}",
                    "skill": skill,
                    "gold": it["gold"],
                    "source": "gen",
                    "ts": time.time(),
                    "meta": {"synthetic": True, "raw_text": it["text"]},
                })
                got += 1
            print(f"  {skill}: {got}/{want}", flush=True)

    # 打乱，避免同技能连续（减少缓存偏差与顺序效应）
    random.shuffle(rows)
    with open(args.out, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    from collections import Counter
    print(f"\n总计 {len(rows)} 条 -> {args.out}")
    print("按技能:", dict(Counter(r['skill'] for r in rows)))
    save_json(OUT_DIR / "tasks_bench.stats.json",
              {"total": len(rows), "by_skill": dict(Counter(r['skill'] for r in rows))})
    return 0


if __name__ == "__main__":
    socket.setdefaulttimeout(180)
    raise SystemExit(main())
