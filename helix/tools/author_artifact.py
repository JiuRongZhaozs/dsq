#!/usr/bin/env python3
"""凭「知识」授权工件：不喂样例，只给任务定义，让云端写确定性规则。

为什么这条路重要：
    从 35 条样例归纳规则，实测只能到 85.7% 精确率——瓶颈是数据量（n=1）。
    但 `投诉/咨询/表扬/其他` 是**通用任务**，云端本来就知道怎么判。
    所以真正该做的不是"从少量样本归纳"，而是"**把世界知识编译成规则**"。
    如果这条路成立，n=1 的数据瓶颈就被绕开了。

协议（与 induce_artifact 一致，防自欺）：
    * 三段划分：训练/验证/测试，按标签分层
    * 授权时**只看任务定义，不看任何样例**
    * 修复循环只看**验证集**的错误，测试集只碰一次
    * 与"从样例归纳"的工件对比，取更优者

用法:
  python3 -m helix.tools.author_artifact --skill classify
  python3 -m helix.tools.author_artifact --skill classify --rounds 3
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.artifacts import load  # noqa: E402
from helix.core import DATA_DIR, load_traces, save_json  # noqa: E402
from helix.tools.induce_artifact import (  # noqa: E402
    _feedback,
    evaluate,
    parse_json,
    stratified_split3,
)

OUT_DIR = DATA_DIR / "artifacts"
TRACES = "helix/data/logs/traces_bench.jsonl"

#: 任务定义（知识），刻意**不含任何样本**
BRIEFS: dict[str, str] = {
    "classify": """任务：把一句中文客服/办公场景的话，判成四类之一。

类别语义：
- 投诉：用户在表达受损、不满，或要求解决问题。典型信号是负面评价 + 具体损失 + 催促/追责。
  例如"坏了/退了/慢了/错了/没人管/催了三次/到底什么时候给个准信"。
- 咨询：用户在提问、求信息，通常带疑问语气。典型信号是"吗/呢/怎么/请问/能不能/多少/哪些/多久/是不是"。
- 表扬：用户在正面评价，通常带正向词。典型信号是"很好/不错/顺手/耐心/及时/满意/点赞/省事/辛苦"。
- 其他：既无负面诉求、也无求信息、也无明显褒扬，多为陈述句或指令句。
  例如"提醒我三点开会""定在周五""帮我记一下"。

判别顺序建议（按误判代价从高到低）：
1. 先找疑问信号 → 咨询
2. 再找负面+诉求信号 → 投诉
3. 再找正向评价 → 表扬
4. 剩下是陈述/指令 → 其他

**关键陷阱**：祈使词（帮我/请把/麻烦）在四类里都会出现，不能单独当判据；
必须结合"是否有疑问"和"是否负面"来判断。
""",
}


def _cloud() -> tuple[str, str, str]:
    url = os.getenv("HELIX_CLOUD_URL", "").rstrip("/")
    key = os.getenv("HELIX_CLOUD_KEY", "")
    model = os.getenv("HELIX_AUTHOR_MODEL", "MiniMax-M4")
    if not (url and key):
        raise SystemExit("缺少 HELIX_CLOUD_URL / HELIX_CLOUD_KEY")
    return url, key, model


SYS = """你是 HELIX 的"工件作者"。你要把任务知识编译成一份**确定性规则表**，
由本地以纯字符串匹配执行，不调用任何模型。

只输出一个 JSON 对象，不要代码块围栏，不要解释：
{
  "kind": "decision_list",
  "skill": "<技能名>",
  "labels": [...],
  "rules": [
    {"id": "r1", "any": ["词1","词2"], "label": "标签A"},
    {"id": "r2", "all": ["词3","词4"], "label": "标签B"},
    {"id": "r3", "any": ["词5"], "none": ["词6"], "label": "标签C"}
  ],
  "on_no_match": "abstain"
}

硬性要求：
1. 条件只能用 any / all / none，值为字符串数组（子串匹配，忽略大小写）；
2. 规则按序匹配，第一条命中即定标签；
3. **精度优先**：宁可弃权，也不要写宽松规则去猜；
4. 每条规则必须有一个**正向锚点**（any 或 all 非空），不能只靠 none 兜底；
5. 关键词要短而判别力强（中文 2–4 字），避免跨类别通用词。
"""


def ask(brief: str, label_hint: str, feedback: str, max_tokens: int = 1500,
        retries: int = 3) -> str:
    url, key, model = _cloud()
    prompt = (f"标签集合：{label_hint}\n\n任务定义：\n{brief}\n\n"
              + (f"上一版在你不知道的验证集上出现这些错误，请针对性修正规则"
                 f"（不要为具体句子打补丁，要改判据）：\n{feedback}\n\n" if feedback else "")
              + "请输出规则表 JSON。")
    for k in range(retries):
        try:
            body = json.dumps({"model": model,
                               "messages": [{"role": "system", "content": SYS},
                                            {"role": "user", "content": prompt}],
                               "max_tokens": min(max_tokens * (2 ** min(k, 3)), 12000),
                               "temperature": 0.2}).encode()
            req = urllib.request.Request(url + "/chat/completions", data=body,
                                         headers={"Content-Type": "application/json",
                                                  "Authorization": f"Bearer {key}",
                                                  "Connection": "close"}, method="POST")
            with urllib.request.urlopen(req, timeout=60) as r:
                d = json.loads(r.read())
            out = ((d.get("choices") or [{}])[0].get("message", {}) or {}).get("content", "")
            if (out or "").strip():
                return out.strip()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.0)
    raise RuntimeError("云端始终未返回可解析内容（推理模型可能吃光了 max_tokens）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skill", default="classify")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    brief = BRIEFS.get(args.skill)
    if not brief:
        raise SystemExit(f"没有 {args.skill} 的任务定义，请先在 BRIEFS 里补")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out or (OUT_DIR / f"{args.skill}_knowledge.json"))

    rows = []
    for t in load_traces(TRACES):
        if (t.task.skill or "") != args.skill:
            continue
        b = (t.task.meta.get("body") or t.task.text or "").strip()
        if not b or b.startswith("技能【") or "中选一个输出" in b:
            continue
        rows.append({"text": b, "gold": t.task.meta.get("gold", "")})
    if not rows:
        raise SystemExit(f"无 {args.skill} 轨迹")

    train, val, test = stratified_split3(rows, args.seed)
    labels = sorted({r["gold"] for r in rows})
    print(f"{args.skill}: 总 {len(rows)}  训练 {len(train)}  验证 {len(val)}  测试 {len(test)}")
    print(f"标签: {labels}\n")

    best = None
    feedback = ""
    for rnd in range(1, args.rounds + 1):
        raw = ask(brief, "/".join(labels), feedback)
        try:
            d = parse_json(raw)
        except Exception as e:  # noqa: BLE001
            print(f"  轮 {rnd}: 输出不是 JSON（{e}），重试")
            continue
        d.setdefault("kind", "decision_list")
        d.setdefault("skill", args.skill)
        d.setdefault("labels", labels)
        try:
            art = load(d)
        except Exception as e:  # noqa: BLE001
            print(f"  轮 {rnd}: 工件不合法（{e}）")
            feedback = f"上一次输出不合法：{e}"
            continue
        vr = evaluate(art, val)
        print(f"  轮 {rnd}: {len(art.rules)} 条规则 | 验证 覆盖 {vr['coverage']:.0%} "
              f"精确 {(vr['precision'] or 0):.1%} 错 {vr['wrong']}/{vr['commit']}")
        score = (vr["precision"] or 0) * 0.75 + vr["coverage"] * 0.25
        if best is None or score > best[0]:
            best = (score, art, vr)
            # 每轮即落盘：工具调用可能被中断，不能只在最后写
            save_json(out_path, art.to_dict())
            print(f"    （已落盘 {out_path.name}）", flush=True)
        feedback = _feedback(art, val)
        if (vr["precision"] or 0) >= 0.95:
            print("  验证集已达标，提前停止")
            break

    if best is None:
        raise SystemExit("所有轮次都失败")
    art = best[1]
    save_json(out_path, art.to_dict())
    print(f"\n选用验证集综合分最高版本（{len(art.rules)} 条规则）-> {out_path}")

    print("\n=== 最终评估（测试集只碰一次）===")
    res = {}
    for name, split in (("训练", train), ("验证", val), ("测试", test)):
        e = evaluate(art, split)
        res[name] = e
        print(f"  {name}: 覆盖 {e['coverage']:.0%}  精确 {(e['precision'] or 0):.1%}  "
              f"错 {e['wrong']}/{e['commit']}")

    # 与"从样例归纳"的工件对比
    induced = OUT_DIR / f"{args.skill}.json"
    if induced.exists():
        try:
            ia = load(json.loads(induced.read_text(encoding="utf-8")))
            e = evaluate(ia, test)
            print(f"\n  对比·从样例归纳: 测试 覆盖 {e['coverage']:.0%} 精确 {(e['precision'] or 0):.1%}")
        except Exception:  # noqa: BLE001
            pass

    te = res["测试"]
    verdict = ("达标（≥95%）" if (te["precision"] or 0) >= 0.95
               else f"未达标：精确率 {(te['precision'] or 0):.1%} < 95%")
    print(f"\n=== 判定 ===\n  {verdict}")
    save_json(OUT_DIR / f"{args.skill}_knowledge.report.json",
              {"skill": args.skill, "seed": args.seed,
               "n_train": len(train), "n_val": len(val), "n_test": len(test),
               "splits": res, "verdict": verdict})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
