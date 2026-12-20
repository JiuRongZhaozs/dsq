#!/usr/bin/env python3
"""三轴测量：延迟 / 质量 / 准确率，含纯云端基线。

测什么
------
**延迟**：压缩耗时 + 上游耗时 + 端到端总耗时（分开记，否则看不出钱花在哪）
**准确率**：头/中/尾三个埋点事实各自命中率 + 总准确率
**质量**：三层（都不依赖主观判断）
  1. `fmt_ok`    —— 答案是否按"三个值、逗号分隔"的要求产出
  2. `no_halluc` —— 有没有编造不在事实里的数字/编号
  3. `judge`     —— 可选，云端裁判打 0–10 分（--judge）

对照
----
`mode=none` 就是**纯云端基线**（全量历史直送、不压缩）。
所有模式的 `vs纯云` 列都相对它算。

已知坑（本工具已处理）
--------------------
* 云端要求 `model` 必填（空串 → HTTP 400）；
* `deepseek-v4.1-flash` 是推理模型，`max_tokens` 给小了 `content` 会是空
  → 统一给 256，并在 content 空时回退读 `reasoning_content`；
* 本地压缩的**单块字数必须按 ctx 定**：ctx=1024 时约 1500 字就开始失败
  （实测 `None`），瓦片层会静默降级成规则压缩 —— 所以本地压缩要 `--ctx 2048`。

用法
----
  python3 -m helix.tools.test_recall --cloud --seeds 1                    # 规则路径
  python3 -m helix.tools.test_recall --cloud --engine --ctx 2048          # 加本地压缩
  python3 -m helix.tools.test_recall --cloud --engine --ctx 2048 --judge  # 加质量裁判
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.gateway import tiles as T  # noqa: E402
from helix.gateway.contract import ChatRequest, Message, TileContext  # noqa: E402
from helix.gateway.engine import LocalEngine  # noqa: E402
from helix.gateway.scp import ScpBuilder  # noqa: E402
from helix.gateway.upstream import CloudClient  # noqa: E402

# ---------------------------------------------------------------- 埋点

FACT_HEAD = ("代号", "AURORA-7731")
FACT_MID = ("预算", "5000")
FACT_TAIL = ("核数", "8 核")
FACTS = {"头": FACT_HEAD[1], "中": FACT_MID[1], "尾": FACT_TAIL[1]}

PROBE = "总结刚才的三个关键值：项目代号、预算、服务器核数。只输出三个值，用逗号分隔，不要解释。"

FILLER = [
    "我们讨论了排期和依赖关系，暂时没有结论。",
    "设计稿还需要再评审一轮，主要是交互细节。",
    "测试环境已经就绪，等提测通知。",
    "文档结构要统一，章节编号下周补齐。",
    "上次的复盘结论是沟通成本偏高。",
    "接口字段命名要跟后端再对一次。",
    "灰度范围先定在小流量，观察一整天。",
    "日志埋点要覆盖关键路径，别漏了异常分支。",
    "发布窗口避开工作日高峰。",
    "回滚预案要提前写好并演练一次。",
    "值班表已经排好，按周轮换。",
    "性能基线需要在同机型上重测。",
]


def _filler(n: int, seed: int) -> list[Message]:
    return [Message(role="user" if i % 2 == 0 else "assistant",
                    content=f"{FILLER[(seed * 7 + i * 3) % len(FILLER)]}（第 {i + 1} 条）")
            for i in range(n)]


@dataclass
class Case:
    name: str
    messages: list[Message]
    expected: dict[str, str] = field(default_factory=lambda: dict(FACTS))


def build(length: str, seed: int) -> Case:
    head = [Message(role="user", content=f"我们新项目立项：{FACT_HEAD[0]}是 {FACT_HEAD[1]}，先记一下。"),
            Message(role="assistant", content=f"好的，已记下{FACT_HEAD[0]} {FACT_HEAD[1]}。")]
    mid = [Message(role="user", content=f"补充一条：{FACT_MID[0]}批下来了，{FACT_MID[1]} 美元。"),
           Message(role="assistant", content=f"收到，{FACT_MID[0]} {FACT_MID[1]} 美元。")]
    tail = [Message(role="user", content=f"最后确认：服务器的{FACT_TAIL[0]}是 {FACT_TAIL[1]}。"),
            Message(role="assistant", content=f"明白，{FACT_TAIL[0]} {FACT_TAIL[1]}。")]
    sysmsg = Message(role="system", content="你是助手，回答简洁，记住用户给出的关键数值。")
    probe = [Message(role="user", content=PROBE)]

    if length == "short":
        return Case("短(≈0.3KB)", [sysmsg] + head + mid + tail + probe)

    big_log = "\n".join(f"[debug] step={i} stage=pipeline elapsed=minor ok=true msg=noop"
                        for i in range(40))
    big_json = "{\n" + ",\n".join(f'  "field_{i}": "value_{i}"' for i in range(60)) + "\n}"

    def tool_pair(cid: str, name: str, out: str) -> list[Message]:
        return [Message(role="assistant", content="",
                        tool_calls=[{"id": cid, "type": "function",
                                     "function": {"name": name, "arguments": "{}"}}]),
                Message(role="tool", content=out, tool_call_id=cid, name=name)]

    msgs = ([sysmsg] + head + _filler(4, seed) + mid
            + tool_pair("c1", "read_log", big_log) + _filler(18, seed + 1)
            + tool_pair("c2", "dump_config", big_json) + _filler(8, seed + 2)
            + tail + probe)
    return Case("长(≈10KB)", msgs)


# ---------------------------------------------------------------- 判定

def _norm(s: str) -> str:
    return (s or "").lower().replace(" ", "").replace("，", ",")


def acc_hit(answer: str, value: str) -> bool:
    a, v = _norm(answer), _norm(value)
    if not a:
        return False
    return v in a or v.replace("-", "") in a.replace("-", "")


def fmt_ok(answer: str) -> bool:
    """答案是否按"三个值、逗号分隔"产出（允许中文逗号/顿号）。"""
    a = (answer or "").strip()
    if not a:
        return False
    n = len([x for x in a.replace("，", ",").replace("、", ",").split(",") if x.strip()])
    return 2 <= n <= 4


_HALLUC_RE = None


def no_halluc(answer: str, expected: dict[str, str]) -> bool:
    """答案里除事实值外，不应出现**别的 4 位以上数字或大写编号**。"""
    import re
    a = answer or ""
    allowed = " ".join(expected.values()).lower()
    for m in re.findall(r"[A-Za-z]+-\d{3,}", a):
        if m.lower() not in allowed:
            return False
    for m in re.findall(r"\d{4,}", a):
        if m not in allowed:
            return False
    return True


def content_of(msg: dict) -> str:
    return (msg.get("content") or msg.get("reasoning_content") or "")


# ---------------------------------------------------------------- 单次测量

def measure(case: Case, mode: str, *, target_chars: int,
            cloud: CloudClient | None, cloud_model: str,
            judge: bool = False) -> dict:
    req = ChatRequest(messages=case.messages, max_tokens=64)

    if mode.startswith("scp"):
        # DSH-SCP 协议：两条消息（稳定前缀 + 增量包）
        t0 = time.perf_counter()
        b = ScpBuilder()
        b.observe_messages(case.messages)
        last_user = next((m.content for m in reversed(case.messages)
                          if m.role == "user"), "")
        frame = b.build(case.messages, task=last_user.split("总结")[0] or last_user,
                        facts_only=(mode == "scp-facts"))
        t_compress = (time.perf_counter() - t0) * 1000
        out_messages = frame.messages
        text = "\n".join(m["content"] for m in out_messages)
        tiles = ["scp:" + ("facts" if frame.facts_only else "summary")]
        chars_after = len(text)
        resolved = tiles
    else:
        tiles = [] if mode == "none" else list(T.preset(mode)[0])
        ctx = TileContext(request=req, tiles=tiles, target_chars=target_chars)
        t0 = time.perf_counter()
        out = T.run_pipeline(req, ctx)
        t_compress = (time.perf_counter() - t0) * 1000
        out_messages = [m.to_dict() for m in out.messages]
        text = "\n".join(m["content"] for m in out_messages)
        tiles = ctx.stats.get("tiles_resolved") or tiles
        chars_after = out.total_chars
        resolved = tiles

    static = {k: v.lower() in text.lower() for k, v in case.expected.items()}

    ans, toks, t_up, ok = "", 0, 0.0, True
    if cloud is not None:
        body = {"messages": out_messages,
                "max_tokens": 256, "temperature": 0.0, "model": cloud_model}
        t1 = time.perf_counter()
        r = cloud.chat(body)
        t_up = (time.perf_counter() - t1) * 1000
        if r.ok and r.body:
            try:
                ans = content_of(r.body["choices"][0]["message"])
            except (KeyError, IndexError, TypeError):
                ans = ""
            toks = int((r.usage() or {}).get("prompt_tokens") or 0)
        else:
            ok = False
            ans = f"[cloud error] {r.error[:60]}"

    acc = {k: acc_hit(ans, v) for k, v in case.expected.items()}

    score = None
    if judge and cloud is not None and ans and not ans.startswith("[cloud"):
        jb = {"messages": [
            {"role": "system", "content":
             "你是评分员。只输出一个 0-10 的整数，不要解释。评分看："
             "①是否准确回答了被问到的值 ②有无编造 ③是否遵守格式要求。"},
            {"role": "user", "content":
             f"用户问的是：项目代号、预算、服务器核数（真值分别为 "
             f"{FACT_HEAD[1]} / {FACT_MID[1]} / {FACT_TAIL[1]}）。\n"
             f"模型答：{ans.strip()[:400]}\n打分。"}],
            "max_tokens": 256, "temperature": 0.0, "model": cloud_model}
        jr = cloud.chat(jb)
        if jr.ok and jr.body:
            raw = content_of(jr.body["choices"][0]["message"])
            import re
            m = re.search(r"\b(10|[0-9])\b", raw or "")
            score = int(m.group(1)) if m else None

    return {
        "mode": mode, "task": case.name,
        "tiles": ",".join(resolved) if resolved else "-",
        "chars_before": req.total_chars, "chars_after": chars_after,
        "ratio": (chars_after / req.total_chars) if req.total_chars else 1.0,
        "t_compress": t_compress, "t_upstream": t_up, "t_total": t_compress + t_up,
        "prompt_tokens": toks, "cloud_ok": ok,
        "static": static, "accuracy": acc,
        "acc_rate": sum(acc.values()) / len(acc),
        "fmt_ok": fmt_ok(ans), "no_halluc": no_halluc(ans, case.expected),
        "judge": score, "answer": ans.strip()[:200],
    }


# ---------------------------------------------------------------- 主流程

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--modes", default="none,frugal,lean,hybrid,local")
    ap.add_argument("--seeds", type=int, default=1)
    ap.add_argument("--target-chars", type=int, default=1200)
    ap.add_argument("--cloud", action="store_true")
    ap.add_argument("--cloud-model", default="")
    ap.add_argument("--engine", action="store_true")
    ap.add_argument("--model", default="")
    ap.add_argument("--ctx", type=int, default=2048,
                    help="本地引擎上下文；压缩单块 4000 字需要 ≥2048（1024 会失败降级）")
    ap.add_argument("--judge", action="store_true", help="用云端裁判打质量分")
    args = ap.parse_args()

    modes = [m.strip() for m in args.modes.split(",") if m.strip()]

    cloud = None
    cloud_model = ""
    if args.cloud:
        url = os.getenv("HELIX_CLOUD_URL", "").rstrip("/")
        key = os.getenv("HELIX_CLOUD_KEY", "")
        cloud_model = (args.cloud_model or os.getenv("HELIX_CLOUD_MODEL", "")
                       or "MiniMax-M4")
        if not url or not key:
            print("缺少 HELIX_CLOUD_URL/KEY", file=sys.stderr)
            return 2
        cloud = CloudClient(url, key)
        print(f"云端 model={cloud_model}", file=sys.stderr)

    engine = None
    if args.engine:
        engine = LocalEngine(ctx=args.ctx)
        print(f"启动本地引擎 ctx={args.ctx} ...", file=sys.stderr)
        if not engine.start(args.model or None):
            print(f"引擎失败: {engine.status().error}", file=sys.stderr)
            return 2

        def local_compress(text: str, target: int) -> str | None:
            return engine.complete_text(
                f"压缩下面历史，只输出中文「- 」要点：保留事实/数字/路径/决策/约束；"
                f"禁止寒暄解释；不超过 {target} 字。\n---\n{text}",
                max_tokens=min(224, target + 16))

        T.configure(local_compress=local_compress)
        print(f"引擎就绪 port={engine.port}", file=sys.stderr)

    rows: list[dict] = []
    try:
        for length in ("short", "long"):
            for mode in modes:
                acc_rows = []
                for seed in range(args.seeds):
                    case = build(length, seed)
                    acc_rows.append(measure(case, mode, target_chars=args.target_chars,
                                            cloud=cloud, cloud_model=cloud_model,
                                            judge=args.judge))
                rows.append({
                    "task": acc_rows[0]["task"], "mode": mode,
                    "tiles": acc_rows[0]["tiles"],
                    "ratio": statistics.mean(r["ratio"] for r in acc_rows),
                    "t_compress": statistics.mean(r["t_compress"] for r in acc_rows),
                    "t_upstream": statistics.mean(r["t_upstream"] for r in acc_rows),
                    "t_total": statistics.mean(r["t_total"] for r in acc_rows),
                    "prompt_tokens": statistics.mean(r["prompt_tokens"] for r in acc_rows),
                    "acc_rate": statistics.mean(r["acc_rate"] for r in acc_rows),
                    "per_pos": {k: statistics.mean(1.0 if r["accuracy"][k] else 0.0
                                                   for r in acc_rows) for k in FACTS},
                    "fmt_ok": statistics.mean(1.0 if r["fmt_ok"] else 0.0 for r in acc_rows),
                    "no_halluc": statistics.mean(1.0 if r["no_halluc"] else 0.0 for r in acc_rows),
                    "judge": (statistics.mean(r["judge"] for r in acc_rows
                                              if r["judge"] is not None)
                              if args.judge else None),
                })
                print(f"  done {acc_rows[0]['task']:10s} {mode:8s}", file=sys.stderr)
    finally:
        T.configure()
        if engine is not None:
            engine.stop()

    # ---- 报表 ----
    print()
    base_tok: dict[str, float] = {}
    base_acc: dict[str, float] = {}
    for r in rows:
        if r["mode"] == "none":
            base_tok[r["task"]] = r["prompt_tokens"] or 1
            base_acc[r["task"]] = r["acc_rate"]

    w = f"{'任务':10s} {'模式':8s} {'token':>6s} {'省':>6s} {'压缩ms':>7s} {'上游ms':>7s} {'总ms':>7s} " \
        f"{'准确率':>6s} {'头':>4s} {'中':>4s} {'尾':>4s} {'格式':>5s} {'无幻觉':>6s}"
    if args.judge:
        w += f" {'裁判':>4s}"
    print(w)
    print("-" * (len(w) + 4))
    for r in rows:
        bt = base_tok.get(r["task"]) or 1
        save = 1 - (r["prompt_tokens"] or 0) / bt
        line = (f"{r['task']:10s} {r['mode']:8s} {r['prompt_tokens']:6.0f} {save:6.0%} "
                f"{r['t_compress']:7.0f} {r['t_upstream']:7.0f} {r['t_total']:7.0f} "
                f"{r['acc_rate']:6.0%} {r['per_pos']['头']:4.0%} {r['per_pos']['中']:4.0%} "
                f"{r['per_pos']['尾']:4.0%} {r['fmt_ok']:5.0%} {r['no_halluc']:6.0%}")
        if args.judge:
            line += f" {r['judge'] if r['judge'] is not None else '-':>4}"
        print(line)

    # ---- 结论 ----
    print("\n=== 结论 ===")
    long_rows = [r for r in rows if r["task"].startswith("长")]
    short_rows = [r for r in rows if r["task"].startswith("短")]
    if long_rows:
        best = min(long_rows, key=lambda r: r["prompt_tokens"] or 1e9)
        print(f"  长任务最大节省: {1 - (best['prompt_tokens'] or 0) / base_tok.get(best['task'], 1):.0%}"
              f"  （{best['mode']}，{base_tok.get(best['task'], 0):.0f} → {best['prompt_tokens']:.0f} token）")
        print(f"  是否达到 80–95%: {'✅ 是' if 0.80 <= 1 - (best['prompt_tokens'] or 0) / base_tok.get(best['task'], 1) <= 0.95 else '❌ 否'}")
    if short_rows:
        worst = max(short_rows, key=lambda r: r["prompt_tokens"] or 0)
        d = (worst["prompt_tokens"] or 0) / base_tok.get(worst["task"], 1) - 1
        print(f"  短任务最差: {worst['mode']} token {d:+.0%}（{'净增，不该用' if d > 0 else '基本持平'}）")
    accs = [r["acc_rate"] for r in rows]
    print(f"  准确率: 平均 {statistics.mean(accs):.0%}，最低 {min(accs):.0%}")
    pos = {k: statistics.mean(r["per_pos"][k] for r in rows) for k in FACTS}
    print("  按位置追回率: " + "  ".join(f"{k}={v:.0%}" for k, v in pos.items()))
    print(f"  格式合规: {statistics.mean(r['fmt_ok'] for r in rows):.0%}"
          f"   无幻觉: {statistics.mean(r['no_halluc'] for r in rows):.0%}")
    if args.judge:
        js = [r["judge"] for r in rows if r["judge"] is not None]
        if js:
            print(f"  质量裁判: 平均 {statistics.mean(js):.1f}/10，最低 {min(js)}/10")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
