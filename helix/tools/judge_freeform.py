#!/usr/bin/env python3
"""自由文本任务的语义判分（rewrite / summarize）。

问题：这类任务的 gold 只是"云端参考答案"，精确匹配完全不适用——
本地 0%、云端 0%，60 条数据等于黑洞，两个技能永远停在 undecided。

方案：**异构 LLM 裁判 + 可续跑落盘**。
  * 裁判用与选手**不同家族**的模型（默认 glm-5.4），避免自偏好；
  * 对**每条答案独立打分**（不是互相比对），所以本地和云端被同一把尺子量；
  * 判决带理由，便于人工抽查；
  * 结果追加到 JSONL，中断后自动跳过已判条目。

判据（喂给裁判的 rubric）：
  summarize：是否忠实于原文、有无编造、是否在字数要求内
  rewrite  ：是否保留原意、是否更正式书面、有无跑题

用法:
  python3 -m helix.tools.judge_freeform --limit 30
  python3 -m helix.tools.judge_freeform --report
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.core import DATA_DIR, load_traces, normalize_text  # noqa: E402

OUT_DIR = DATA_DIR / "judge"
OUT_FILE = OUT_DIR / "freeform.jsonl"

# 裁判必须是「非纯推理 + 与选手不同家族」。踩过两个坑：
#   glm-5.4 / glm-5.3-flash / 纯推理模型：content 为空，文本全在 reasoning_content，
#   max_tokens 被推理 token 吃光。kimi-k3 直接 400。
# 故默认用 MiniMax-M4（跨家族、content 正常）。
JUDGE_MODEL = os.getenv("HELIX_JUDGE_MODEL", "MiniMax-M4")
FREE_SKILLS = ("rewrite", "summarize")

SYS = (
    "你是一个严格但公正的评审。你会收到：任务要求、原文、候选答案。\n"
    "请只输出一个 JSON 对象：{\"verdict\": \"PASS\" 或 \"FAIL\", \"reason\": \"不超过30字的理由\"}。\n"
    "评判标准：\n"
    "- 摘要：是否忠实于原文、有无编造原文没有的信息、是否符合字数要求；表述不同不算错。\n"
    "- 改写：是否保留原意、是否达到要求的语气风格；用词不同不算错。\n"
    "不要因为措辞与参考答案不同而判错，只看是否满足任务要求。\n"
)


def _cloud_env() -> tuple[str, str]:
    url = os.getenv("HELIX_CLOUD_URL", "").rstrip("/")
    key = os.getenv("HELIX_CLOUD_KEY", "")
    if not (url and key):
        raise SystemExit("缺少 HELIX_CLOUD_URL / HELIX_CLOUD_KEY")
    return url, key


def judge(instruction: str, source: str, answer: str, retries: int = 3) -> dict:
    url, key = _cloud_env()
    user = (f"任务要求：{instruction}\n\n原文：{source}\n\n候选答案：{answer}\n\n"
            f"请判断该候选答案是否满足任务要求。")
    body = json.dumps({"model": JUDGE_MODEL,
                       "messages": [{"role": "system", "content": SYS},
                                    {"role": "user", "content": user}],
                       "max_tokens": 300, "temperature": 0.0}).encode()
    for k in range(retries):
        try:
            req = urllib.request.Request(url + "/chat/completions", data=body,
                                         headers={"Content-Type": "application/json",
                                                  "Authorization": f"Bearer {key}",
                                                  "Connection": "close"}, method="POST")
            with urllib.request.urlopen(req, timeout=90) as r:
                d = json.loads(r.read())
            txt = (d.get("choices") or [{}])[0].get("message", {}).get("content", "").strip()
            i, j = txt.find("{"), txt.rfind("}")
            obj = json.loads(txt[i:j + 1]) if i >= 0 and j > i else {}
            v = str(obj.get("verdict", "")).strip().upper()
            if v in ("PASS", "FAIL"):
                return {"verdict": v, "reason": str(obj.get("reason", ""))[:120],
                        "judge": JUDGE_MODEL}
            return {"verdict": "UNKNOWN", "reason": txt[:120], "judge": JUDGE_MODEL}
        except Exception as e:  # noqa: BLE001
            if k == retries - 1:
                return {"verdict": "ERROR", "reason": f"{type(e).__name__}: {str(e)[:80]}",
                        "judge": JUDGE_MODEL}
            time.sleep(1 + k)
    return {"verdict": "ERROR", "reason": "exhausted", "judge": JUDGE_MODEL}


def _load_done() -> set[tuple[str, str]]:
    done: set[tuple[str, str]] = set()
    if not OUT_FILE.exists():
        return done
    for line in OUT_FILE.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            done.add((d["task_id"], d["side"]))
        except Exception:  # noqa: BLE001
            continue
    return done


def cmd_run(limit: int) -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # 只读真实双跑日志。**绝不能读默认 TRACE_FILE**——那里混着 62 条 mock 轨迹，
    # 其答案是 "摘要#xxxx" 这类占位符，会把判分结果整个污染（已踩过一次）。
    bench = [t for t in load_traces("helix/data/logs/traces_bench.jsonl")
             if (t.task.skill or "") in FREE_SKILLS]
    traces = [t for t in bench if not (t.meta or {}).get("mock")]
    # 去重（同一 task_id 只留一条）
    seen, uniq = set(), []
    for t in traces:
        if t.task.task_id in seen:
            continue
        seen.add(t.task.task_id)
        uniq.append(t)
    if limit:
        uniq = uniq[:limit]

    done = _load_done()
    todo = [(t, s) for t in uniq for s in ("local", "cloud") if (t.task.task_id, s) not in done]
    print(f"待判 {len(todo)} 条（已完成 {len(done)}）", flush=True)

    with open(OUT_FILE, "a", encoding="utf-8") as fh:
        for i, (t, side) in enumerate(todo, 1):
            ans = getattr(t, side).answer or ""
            instruction = (t.task.text or "").split("\n\n")[0]
            source = t.task.meta.get("body") or (t.task.text or "").split("\n\n")[-1]
            r = judge(instruction, source, ans)
            rec = {"task_id": t.task.task_id, "side": side, "skill": t.task.skill,
                   "answer": ans[:400], **r}
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            if i % 10 == 0:
                print(f"  {i}/{len(todo)}  {r['verdict']}", flush=True)
    print(f"\n写入 {OUT_FILE}")
    return cmd_report()


def cmd_report() -> int:
    if not OUT_FILE.exists():
        raise SystemExit("还没有判分结果")
    rows = [json.loads(l) for l in OUT_FILE.read_text(encoding="utf-8").splitlines() if l.strip()]
    if not rows:
        raise SystemExit("判分结果为空")
    print(f"\n=== 自由文本语义判分（裁判 {rows[0].get('judge')}，n={len(rows)} 次判定）===")
    by = defaultdict(lambda: defaultdict(list))
    for r in rows:
        by[r["skill"]][r["side"]].append(r["verdict"])
    print(f"{'技能':10s} {'侧':>6} {'PASS':>6} {'FAIL':>6} {'UNK/ERR':>8} {'通过率':>7}")
    for sk in sorted(by):
        for side in ("local", "cloud"):
            vs = by[sk].get(side, [])
            if not vs:
                continue
            c = Counter(vs)
            n = len(vs)
            oth = c.get("UNKNOWN", 0) + c.get("ERROR", 0)
            valid = n - oth
            rate = c.get("PASS", 0) / valid if valid else None
            rs = f"{rate:.0%}" if rate is not None else "n/a"
            print(f"{sk:10s} {side:>6} {c.get('PASS',0):>6} {c.get('FAIL',0):>6} {oth:>8} {rs:>7}")
    print("\n=== FAIL 理由抽样（本地）===")
    for r in [x for x in rows if x["side"] == "local" and x["verdict"] == "FAIL"][:5]:
        print(f"  [{r['skill']}] {r['reason']}  <- {r['answer'][:60]!r}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--report", action="store_true")
    args = ap.parse_args()
    return cmd_report() if args.report else cmd_run(args.limit)


if __name__ == "__main__":
    raise SystemExit(main())
