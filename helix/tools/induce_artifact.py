#!/usr/bin/env python3
"""P2 决胜实验：云端归纳决策列表工件 → 本地确定性执行 → 测精确率。

这是整个项目的分水岭。要回答的问题只有一个：

    在云端完全不参与执行的前提下，一个由云端离线归纳的确定性规则表，
    能不能在**没见过的**任务上把证书精确率推到 ≥95%？

如果能：本地化成立，通往真自主的路打通。
如果不能：说明这类任务在确定性规则下不可行，应当诚实收缩目标。

协议（防自欺）：
  * 训练/测试**按标签分层切分**，测试集只用于最终评估；
  * 工件在测试集上的表现**只测一次**，不回调参数再测；
  * 与两个基线对比：本轮 1.5B 模型、以及"全部弃权"；
  * 弃权（abstain）不算错——它交给云端，是精度换覆盖率的合法手段。

用法:
  python3 -m helix.tools.induce_artifact --skill classify --seed 0
  python3 -m helix.tools.induce_artifact --skill classify --report-only
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.artifacts import ArtifactInvalid, DecisionList, load  # noqa: E402
from helix.core import DATA_DIR, load_traces, save_json  # noqa: E402

OUT_DIR = DATA_DIR / "artifacts"
TRACES = "helix/data/logs/traces_bench.jsonl"

SYS = """你是 HELIX 的"工件作者"。任务：把标注样本归纳成一个**确定性判定规则表**，
让它在本地以纯字符串匹配执行，不调用任何模型。

必须只输出一个 JSON 对象，不要代码块围栏，不要解释：
{
  "kind": "decision_list",
  "skill": "<技能名>",
  "labels": [...],
  "rules": [
    {"id": "r1", "any": ["词1","词2"], "label": "标签A"},
    {"id": "r2", "all": ["词3","词4"], "label": "标签B"},
    {"id": "r3", "none": ["词5"], "any": ["词6"], "label": "标签C"}
  ],
  "on_no_match": "abstain"
}

硬性要求：
1. 条件只允许 any / all / none 三个键，值都是字符串数组（做子串匹配，不区分大小写）；
2. 规则按顺序匹配，第一条命中即定标签；
3. **精度优先于覆盖率**：宁可弃权（on_no_match="abstain"），也不要用宽松规则去猜；
4. 每条规则必须能让你自己确信"命中它就应该判这个标签"；
5. 最多 30 条规则，关键词尽量短而判别力强（中文 2–4 字）；
6. **不要记忆训练样本里出现过的具体短语**。要用**言语行为特征**：
   - 投诉 ≈ 负面评价 + 受损 + 要求解决（坏了/退/慢/差/没人管/什么时候给个准信）
   - 咨询 ≈ 疑问句 + 求信息（吗/呢/怎么/请问/能不能/是多少/需要哪些）
   - 表扬 ≈ 正面评价（很好/顺手/耐心/及时/满意/点赞）
   - 其他 ≈ 陈述、指令、提醒，既无负面诉求也无求信息（提醒我/定在/明天上午）
   纯陈述句优先判"其他"，不要因为出现某个名词就判成别的类。
"""


def _cloud() -> tuple[str, str]:
    url = os.getenv("HELIX_CLOUD_URL", "").rstrip("/")
    key = os.getenv("HELIX_CLOUD_KEY", "")
    # 工件作者必须是非纯推理模型：推理模型的长输出会被 reasoning token 吃光，
    # content 变成空字符串（已在裁判模块踩过一次）。
    model = os.getenv("HELIX_AUTHOR_MODEL", "MiniMax-M4")
    if not (url and key):
        raise SystemExit("缺少 HELIX_CLOUD_URL / HELIX_CLOUD_KEY")
    return url, key, model


def ask(prompt: str, max_tokens: int = 2000, retries: int = 3) -> str:
    url, key, model = _cloud()
    payload = prompt
    last: Exception | None = None
    for k in range(retries):
        try:
            # 推理模型会把 max_tokens 吃在 reasoning 上，content 变空。
            # 空内容时**指数放大预算**重试，这是唯一可靠的绕法。
            body = json.dumps({"model": model,
                               "messages": [{"role": "system", "content": SYS},
                                            {"role": "user", "content": payload}],
                               "max_tokens": max_tokens * (2 ** k),
                               "temperature": 0.2}).encode()
            req = urllib.request.Request(url + "/chat/completions", data=body,
                                         headers={"Content-Type": "application/json",
                                                  "Authorization": f"Bearer {key}",
                                                  "Connection": "close"}, method="POST")
            with urllib.request.urlopen(req, timeout=75) as r:
                raw = r.read()
            d = json.loads(raw)
            msg = (d.get("choices") or [{}])[0].get("message", {})
            out = (msg.get("content") or msg.get("reasoning_content") or "").strip()
            if out:
                return out
            last = RuntimeError("空响应")
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(1.0)
    raise RuntimeError(f"云端调用失败: {type(last).__name__}: {last}")


def parse_json(text: str) -> dict:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1].rsplit("```", 1)[0]
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        raise ArtifactInvalid("输出里没有 JSON 对象")
    return json.loads(t[i:j + 1])


def stratified_split(rows: list, ratio: float, seed: int) -> tuple[list, list]:
    by: dict[str, list] = defaultdict(list)
    for r in rows:
        by[r["gold"]].append(r)
    rnd = random.Random(seed)
    train, test = [], []
    for gold, items in by.items():
        items = items[:]
        rnd.shuffle(items)
        k = max(1, int(round(len(items) * ratio)))
        train.extend(items[:k])
        test.extend(items[k:])
    rnd.shuffle(train)
    rnd.shuffle(test)
    return train, test


def _feedback(art: DecisionList, rows: list, limit: int = 12) -> str:
    """把训练集上的错判与漏判整理成给云端看的具体反馈。"""
    fp, miss = [], []
    for r in rows:
        label, rule = art.run(r["text"])
        if label is not None and label != r["gold"]:
            fp.append(f"- 「{r['text'][:60]}」 规则 {rule} 判成 {label}，应为 {r['gold']}")
        elif label is None:
            miss.append(f"- 「{r['text'][:60]}」 未命中任何规则，应为 {r['gold']}")
    out = []
    if fp:
        out.append("错判（最该修）：\n" + "\n".join(fp[:limit]))
    if miss and len(out) < 3:
        out.append("漏判样例：\n" + "\n".join(miss[:limit]))
    return "\n\n".join(out) if out else "无错误"


def stratified_split3(rows: list, seed: int) -> tuple[list, list, list]:
    """训练/验证/测试 三段划分（按标签分层）。

    为什么必须三段：只用训练集反馈的编译循环会**过拟合到训练集**
    （实测训练 96.9% 精确 → 测试 81.8%）。验证集用来做模型选择与错误反馈，
    测试集只碰一次。这是最基本的 ML 卫生，不是可选项。
    """
    by: dict[str, list] = defaultdict(list)
    for r in rows:
        by[r["gold"]].append(r)
    rnd = random.Random(seed)
    tr, va, te = [], [], []
    for _, items in by.items():
        items = items[:]
        rnd.shuffle(items)
        n = len(items)
        k1 = max(1, int(round(n * 0.5)))
        k2 = max(1, int(round(n * 0.75)))
        tr.extend(items[:k1])
        va.extend(items[k1:k2])
        te.extend(items[k2:])
    for x in (tr, va, te):
        rnd.shuffle(x)
    return tr, va, te


def evaluate(art: DecisionList, rows: list) -> dict:
    n = len(rows)
    commit = wrong = 0
    per_label: dict[str, dict] = defaultdict(lambda: {"n": 0, "commit": 0, "wrong": 0})
    for r in rows:
        gold = r["gold"]
        d = per_label[gold]
        d["n"] += 1
        label, rule = art.run(r["text"])
        if label is None:
            continue
        commit += 1
        d["commit"] += 1
        if label != gold:
            wrong += 1
            d["wrong"] += 1
    return {
        "n": n, "commit": commit, "wrong": wrong,
        "coverage": commit / n if n else None,
        "precision": (commit - wrong) / commit if commit else None,
        "by_label": {k: dict(v) for k, v in per_label.items()},
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skill", default="classify")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--ratio", type=float, default=0.5)
    ap.add_argument("--report-only", action="store_true")
    ap.add_argument("--iterations", type=int, default=3)
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    art_path = OUT_DIR / f"{args.skill}.json"
    rep_path = OUT_DIR / f"{args.skill}.report.json"

    traces = [t for t in load_traces(TRACES) if (t.task.skill or "") == args.skill]
    def _clean(t) -> str:
        b = (t.task.meta.get("body") or t.task.text or "").strip()
        # 出题器曾把指令回显进正文；这类行不能进训练集（会教出记忆型规则）
        if b.startswith("技能【") or "中选一个输出" in b or "只从【" in b:
            return ""
        return b

    rows = [{"text": _clean(t),
             "full": t.task.text,
             "gold": t.task.meta.get("gold", ""),
             "local": t.local.answer, "local_ok": t.outcome.get("local_correct")}
            for t in traces if t.task.meta.get("gold") and _clean(t)]
    if not rows:
        raise SystemExit(f"无 {args.skill} 轨迹")
    train, val, test = stratified_split3(rows, args.seed)
    print(f"{args.skill}: 总 {len(rows)}  训练 {len(train)}  验证 {len(val)}  测试 {len(test)}")
    print("测试标签分布:", dict(Counter(r['gold'] for r in test)))

    if not args.report_only:
        labeled = "\n".join(f"- {r['text'][:70]} => {r['gold']}" for r in train[:14])
        prompt = (f"技能：{args.skill}\n标签集合：{sorted(set(r['gold'] for r in rows))}\n\n"
                  f"标注样本：\n{labeled}\n\n请归纳规则表。")
        art = None
        last_err = ""
        feedback = ""
        best = None
        for it in range(1, args.iterations + 1):
            prompt_it = prompt + (f"\n\n上一版工件在训练集上出现这些错误，请针对性修正：\n{feedback}"
                                  if feedback else "")
            raw = ask(prompt_it)
            try:
                d = parse_json(raw); d.setdefault("skill", args.skill)
                cand = load(d)
            except Exception as e:  # noqa: BLE001
                last_err = f"{type(e).__name__}: {e}"
                print(f"  迭代 {it}: 不合法 {last_err}；原始输出前 200 字: {raw[:200]!r}")
                continue
            tr = evaluate(cand, train)
            vr = evaluate(cand, val)
            print(f"  迭代 {it}: {len(cand.rules)} 条规则 | 训练 覆盖 {tr['coverage']:.0%} "
                  f"精确 {(tr['precision'] or 0):.1%} | **验证 覆盖 {vr['coverage']:.0%} "
                  f"精确 {(vr['precision'] or 0):.1%}**")
            # 用验证集选模型，绝不用测试集
            score = (vr["precision"] or 0) * 0.7 + vr["coverage"] * 0.3
            if best is None or score > best[0]:
                best = (score, cand, vr)
            feedback = _feedback(cand, val)
            if (vr["precision"] or 0) >= 0.95:
                print("  验证集已达标，提前停止")
                break
        if best:
            art = best[1]
            print(f"\n选用训练集综合分最高的版本（{len(art.rules)} 条规则）")
        if art is None:
            raise SystemExit("三次都没生成合法工件")
        save_json(art_path, art.to_dict())
        print(f"写入 {art_path}")

    if not art_path.exists():
        raise SystemExit(f"找不到工件 {art_path}，去掉 --report-only")
    art = load(json.loads(art_path.read_text(encoding="utf-8")))

    print("\n=== 工件在【测试集】上的表现（只测一次，不回调）===")
    r = evaluate(art, test)
    print(f"  覆盖率   {r['coverage']:.0%}  ({r['commit']}/{r['n']})")
    print(f"  精确率   {r['precision']:.1%}" if r["precision"] is not None else "  精确率 n/a")
    print(f"  错判     {r['wrong']} 条")

    # 基线：同一测试集上，本地 1.5B 模型（弱标注来自双跑判分）
    lc = [r2["local_ok"] for r2 in test if r2["local_ok"] is not None]
    if lc:
        print(f"\n  对照·本地模型：覆盖率 100%，准确率 {sum(lc)/len(lc):.1%}")

    print("\n=== 分标签 ===")
    print(f"{'标签':6s} {'n':>3} {'提交':>4} {'错':>3}")
    for k, v in sorted(r["by_label"].items()):
        print(f"{k:6s} {v['n']:>3} {v['commit']:>4} {v['wrong']:>3}")

    verdict = ("达标：可以用于真自主" if (r["precision"] or 0) >= 0.95
               else "未达标：精确率低于 95%，不能用于真自主")
    print(f"\n=== 判定 ===\n  {verdict}")
    save_json(rep_path, {"skill": args.skill, "seed": args.seed,
                         "n_train": len(train), "n_val": len(val), "n_test": len(test),
                         "test": r, "verdict": verdict})
    print(f"  报告 -> {rep_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
