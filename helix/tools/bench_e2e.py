#!/usr/bin/env python3
"""长短任务基准：质量 / 延迟 / 省多少 token —— 三个数，真调上游。

## 为什么要有这个

前面十一轮做的都是"零件级"测量（单瓦片收益、模型对账、命中率）。
用户最终只关心三件事：**答得对不对、多快、省了多少 token**，
而且要**长短任务分开看**——压缩在长任务上省得多，但可能把关键事实压掉；
短任务本来就没多少可压，压了反而可能亏延迟。

所以这里做的是**端到端**对比：同一批可判定任务，三个变体各跑一遍。

## 变体

| 变体 | 做什么 |
|---|---|
| `baseline` | 原样直传（不经 SCA），代表"没有上下文代数" |
| `sca` | 走 `Gateway._build_body`（compose 选瓦片 + 保证层 + 升级链） |
| `compress` | 只开中间压缩（`sca_mode=compress`，即 `middle`），单瓦片对照 |
| `scp` | 只开 SCP 两消息协议（最激进的塑形），用来看"极限压缩"的质量代价 |

**变体必须逐任务交错执行**（同一任务内打乱变体顺序）：否则先跑的变体把
prompt 写进云端缓存，后跑的变体白拿命中，延迟和成本就不可比了。

## 任务：答案必须可判定

每个任务埋一个**唯一事实**（needle），问题只能靠它回答。判分是
`expect` 里任一串出现在回答中（不区分大小写）。这样质量是客观的，
不需要请模型当裁判。

* 短任务：3–4 条消息、约 2–4K token（真实对话形状）
* 长任务：20+ 条消息、含大段工具输出、约 40–80K token

## 指标

* **质量**：正确数 / 总数；另外单独统计"空回答"与"退化（只回标点/复读）"
* **延迟**：p50 / p90 / 均值（墙钟毫秒，含网络）
* **token**：`usage.prompt_tokens` 之和（这是计费口径），以及
  `prompt_tokens_details.cached_tokens` 之和；相对 baseline 的节省比例

用法：
  set -a; . /root/.helix_cloud.env; set +a
  python3 -m helix.tools.bench_e2e                     # 全量
  python3 -m helix.tools.bench_e2e --per-bucket 2      # 快速冒烟
  python3 -m helix.tools.bench_e2e --json helix/data/reports/bench_e2e.json
"""

from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.gateway.config import GatewayConfig  # noqa: E402
from helix.gateway.contract import ChatRequest  # noqa: E402
from helix.gateway.router import RouteDecision  # noqa: E402
from helix.gateway.server import Gateway  # noqa: E402

OUT = Path("helix/data/reports/bench_e2e.json")
VARIANTS = ("baseline", "sca", "compress", "scp")


# ---------------------------------------------------------------- 任务构造


def _log_block(seed: int, lines: int, tag: str = "step",
               needle: str = "", at_ratio: float = 0.4) -> str:
    """生成一段日志。`needle` 会被插到 **40% 位置**——不是开头。

    为什么必须埋中段：压缩类瓦片通常保留"头（system/首条）+ 尾（最近几条）"，
    丢的是中间。needle 放开头的话，任何压缩都能保住它，基准就测不出质量差异，
    只会得到一片 100% 的假象（第一版就是这么错的）。
    """
    rnd = random.Random(seed)
    out = []
    at = int(lines * at_ratio)
    for i in range(lines):
        if needle and i == at:
            out.append(f"[{tag}] t={i:04d} 注意：本次事故编号 {needle}，"
                       f"已登记到事后复盘。")
        out.append(f"[{tag}] t={i:04d} id={rnd.randrange(10**6):06d} "
                   f"ok={rnd.choice(['true', 'false'])} "
                   f"ms={rnd.randrange(1, 900)} note=build stage {i % 7}")
    return "\n".join(out)


@dataclass
class Task:
    tid: str
    bucket: str            # "short" | "long"
    messages: list[dict]
    question: str
    expect: tuple[str, ...]
    #: 埋的事实（报告里做可读性说明用）
    needle: str = ""

    def req(self, model: str) -> ChatRequest:
        msgs = list(self.messages) + [{"role": "user", "content": self.question}]
        # ⚠️ max_tokens 必须够大：被测模型是**推理模型**，reasoning token 也算在
        # completion 里。给 48 时 reasoning 就吃满了，content 直接为空
        # （第一版踩过：空答率 100%，不是压缩的锅）。
        return ChatRequest.from_dict({"messages": msgs, "max_tokens": 512,
                                      "temperature": 0.0, "model": model,
                                      "session": f"bench-{self.tid}"})


def make_tasks(per_bucket: int) -> list[Task]:
    """构造可判定任务。每个任务一个唯一 needle，问题只能靠它答出来。"""
    tasks: list[Task] = []

    # ── 短任务：真实对话形状，2–4K token ──────────────────────────
    for i in range(per_bucket):
        code = f"ZEPHYR-{1000 + i * 37}"
        budget = 3000 + i * 250
        msgs = [
            {"role": "system", "content": "你是助理，只回答被问到的内容。"},
            {"role": "user", "content": "先说个别的：排期和依赖关系怎么排比较好？"},
            {"role": "assistant", "content": "建议按依赖拓扑排序，关键路径优先。"},
            {"role": "user", "content": "顺便看下这段构建日志（预算 "
                                        f"{budget} 美元那次的）：\n"
                                        + _log_block(i, 120, needle=code)},
            {"role": "assistant", "content": "日志里有若干 ok=false 的步骤，构建偏慢。"},
        ]
        q = "日志里出现的事故编号是什么？只回答编号本身。"
        expect = (code,)
        tasks.append(Task(tid=f"S{i}", bucket="short", messages=msgs,
                          question=q, expect=expect, needle=expect[0]))

    # ── 阳性对照：needle 埋**尾部** ────────────────────────────────
    #
    # 压缩类瓦片一般保留"头（system/首条）+ 尾（最近几条）"，丢中段。
    # 所以尾部 needle 是**应该无损**的：如果连它都被压丢，说明瓦片/基准有 bug，
    # 而不是"压缩本来就有损"。有这一组，才能把"压缩的代价"和"实现的 bug"分开。
    for i in range(per_bucket):
        code = f"VEGA-{5000 + i * 29}"
        msgs = [
            {"role": "system", "content": "你是助理，只回答被问到的内容。"},
            {"role": "user", "content": "看下这段构建日志：\n"
                                        + _log_block(i, 120)},
            {"role": "assistant", "content": "日志里有若干失败步骤。"},
            {"role": "user", "content": f"最新一条登记：本次事故编号 {code}。"},
        ]
        tasks.append(Task(tid=f"C{i}", bucket="control", messages=msgs,
                          question="最新登记的事故编号是什么？只回答编号本身。",
                          expect=(code,), needle=code))

    # ── 长任务：大段工具输出，40–80K token ────────────────────────
    for i in range(per_bucket):
        code = f"ORION-{7000 + i * 53}"
        msgs = [
            {"role": "system", "content": "你是助理，只回答被问到的内容。"},
            {"role": "user", "content": "请逐段分析这些构建日志。"},
        ]
        # 中间塞进多轮工具输出（这是 agent 会话的真实形状）。
        # needle 只放在**第 3 段**的中段——不在开头也不在结尾，
        # 这样才真的检验"压缩有没有吃掉中段事实"。
        for k in range(6):
            cid = f"c{i}_{k}"
            msgs.append({"role": "assistant", "content": "",
                         "tool_calls": [{"id": cid, "type": "function",
                                         "function": {"name": "read_log",
                                                      "arguments": "{}"}}]})
            msgs.append({"role": "tool", "tool_call_id": cid,
                         "content": _log_block(i * 100 + k, 900,
                                               needle=code if k == 2 else "",
                                               at_ratio=0.4)})
            msgs.append({"role": "user",
                         "content": f"第 {k + 1} 段看完了，继续。"})
        msgs.append({"role": "user", "content": "好了，先到这里。"})
        tasks.append(Task(tid=f"L{i}", bucket="long", messages=msgs,
                          question="日志里出现的事故编号是什么？只回答编号本身。",
                          expect=(code,), needle=code))

    return tasks


# ---------------------------------------------------------------- 上游调用


def _url(base: str) -> str:
    base = (base or "").rstrip("/")
    return base + ("/chat/completions" if base.endswith("/v1")
                   else "/v1/chat/completions")


@dataclass
class CallResult:
    ok: bool = False
    text: str = ""
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    ms: float = 0.0
    error: str = ""


def post(url: str, key: str, body: dict) -> CallResult:
    data = json.dumps(body, ensure_ascii=False).encode()
    req = urllib.request.Request(
        url, data=data,
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json"})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        return CallResult(error=f"HTTP {e.code}: {e.read()[:160]!r}",
                          ms=(time.perf_counter() - t0) * 1000)
    except Exception as e:  # noqa: BLE001
        return CallResult(error=f"{type(e).__name__}: {e}",
                          ms=(time.perf_counter() - t0) * 1000)
    ms = (time.perf_counter() - t0) * 1000
    usage = d.get("usage") or {}
    detail = usage.get("prompt_tokens_details") or {}
    try:
        text = str(d["choices"][0]["message"]["content"] or "")
    except (KeyError, IndexError, TypeError):
        text = ""
    return CallResult(ok=True, text=text.strip(),
                      prompt_tokens=int(usage.get("prompt_tokens") or 0),
                      cached_tokens=int(detail.get("cached_tokens") or 0),
                      completion_tokens=int(usage.get("completion_tokens") or 0),
                      ms=ms)


# ---------------------------------------------------------------- 变体执行


def build_gateway(mode: str) -> Gateway:
    url = os.environ.get("HELIX_CLOUD_URL", "").strip()
    key = os.environ.get("HELIX_CLOUD_KEY", "").strip()
    if not (url and key):
        raise SystemExit("缺少 HELIX_CLOUD_URL / HELIX_CLOUD_KEY；"
                         "先 set -a; . /root/.helix_cloud.env; set +a")
    cfg = GatewayConfig(
        cloud_url=url, cloud_key=key,
        cache_enabled=False, context_mode="direct", route_policy="off",
        memory_enabled=False,                    # 隔离：只测上下文塑形
        sca_enabled=(mode != "baseline"),
        sca_mode={"sca": "auto", "compress": "compress", "scp": "scp"}[mode],
        mode="hybrid",
        # 基准任务是**单发冷请求**：没有上一轮的前缀可保护，所以命中率设 0
        # （否则会给破前缀记一笔并不存在的代价，参见第十轮报告的"冷热必须分开算"）。
        sca_token_budget=400_000.0, sca_max_local_ms=0.0,
        sca_assurance_required=(),               # 基准只测 token 塑形
        sca_prefix_horizon=96.0, sca_cache_hit_rate=0.0,
    )
    gw = Gateway(cfg, artifact_layer=None)
    gw.cfg = cfg
    return gw


def run_one(mode: str, gw: Gateway | None, t: "Task", model: str,
            url: str, key: str) -> dict:
    """跑一个任务的一个变体，返回一行结果。"""
    req = t.req(model)
    if gw is None:
        body = {"model": model,
                "messages": [m.to_dict() for m in req.messages],
                "max_tokens": req.max_tokens,
                "temperature": req.temperature}
        sent_msgs = len(body["messages"])
        build_ms = 0.0
    else:
        t_build = time.perf_counter()
        body = gw._build_body(req, RouteDecision("cloud", "cloud"))
        build_ms = (time.perf_counter() - t_build) * 1000
        body["model"] = model
        body["max_tokens"] = req.max_tokens
        body["temperature"] = req.temperature
        sent_msgs = len(body.get("messages") or [])
    r = post(url, key, body)
    attempts = 1
    # 两类都要重试，否则会把"网络瞬断"错算成"质量差"：
    #   a) 传输失败（实测遇到过 RemoteDisconnected）；
    #   b) 上游偶发返回 HTTP 200 但内容为空。
    if (not r.ok or not r.text) and attempts < 3:
        time.sleep(1.0)
        r = post(url, key, body)
        attempts += 1
    if (not r.ok or not r.text) and attempts < 3:
        time.sleep(2.0)
        r = post(url, key, body)
        attempts += 1
    hit = bool(r.ok and any(e.lower() in r.text.lower() for e in t.expect))
    return {
        "task": t.tid, "bucket": t.bucket, "variant": mode,
        "ok": r.ok, "hit": hit, "empty": bool(r.ok and not r.text),
        "ms": round(r.ms, 1),
        "prompt_tokens": r.prompt_tokens,
        "cached_tokens": r.cached_tokens,
        "completion_tokens": r.completion_tokens,
        "sent_messages": sent_msgs,
        "answer": r.text[:80],
        "expect": list(t.expect),
        "attempts": attempts,
        "build_ms": round(build_ms, 2),
        "tiles": (gw.stats.last_tiles if gw is not None else ""),
        "error": r.error,
    }


# ---------------------------------------------------------------- 汇总


def summarize(rows: list[dict]) -> dict:
    out: dict[str, dict] = {}
    buckets = [b for b in ("short", "long", "control")
               if any(r["bucket"] == b for r in rows)]
    for bucket in buckets:
        for variant in VARIANTS:
            sel = [r for r in rows if r["bucket"] == bucket
                   and r["variant"] == variant]
            if not sel:
                continue
            lat = [r["ms"] for r in sel]
            lat_sorted = sorted(lat)
            def pct(p: float) -> float:
                idx = min(len(lat_sorted) - 1, int(p * (len(lat_sorted) - 1)))
                return lat_sorted[idx]
            out[f"{bucket}/{variant}"] = {
                "n": len(sel),
                "quality": round(sum(1 for r in sel if r["hit"]) / len(sel), 3),
                "empty": sum(1 for r in sel if r["empty"]),
                "errors": sum(1 for r in sel if not r["ok"]),
                "ms_p50": round(pct(0.5), 1),
                "ms_p90": round(pct(0.9), 1),
                "ms_mean": round(statistics.mean(lat), 1),
                "prompt_tokens": sum(r["prompt_tokens"] for r in sel),
                "cached_tokens": sum(r["cached_tokens"] for r in sel),
                "prompt_tokens_mean": round(
                    statistics.mean([r["prompt_tokens"] for r in sel]), 1),
            }
    # 相对 baseline 的 token 节省
    for bucket in buckets:
        base = out.get(f"{bucket}/baseline")
        if not base:
            continue
        for variant in VARIANTS:
            cur = out.get(f"{bucket}/{variant}")
            if not cur or variant == "baseline":
                continue
            b = base["prompt_tokens"] or 1
            cur["token_saved_pct"] = round(
                (base["prompt_tokens"] - cur["prompt_tokens"]) / b, 4)
    return out


def _save(path: str, rows: list[dict], tasks: list[Task]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"summary": summarize(rows), "rows": rows,
                             "tasks": [t.tid for t in tasks]},
                            ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果 -> {p}（{len(rows)} 行）", flush=True)


def print_table(summary: dict) -> None:
    print("\n" + "=" * 96)
    print(f"{'档位/变体':22s} {'质量':>7s} {'空答':>5s} {'p50ms':>8s} "
          f"{'p90ms':>8s} {'prompt均':>9s} {'cached均':>9s} {'省token':>8s}")
    print("-" * 96)
    for key, v in summary.items():
        saved = v.get("token_saved_pct")
        print(f"{key:22s} {v['quality']:>7.0%} {v['empty']:>5d} "
              f"{v['ms_p50']:>8.0f} {v['ms_p90']:>8.0f} "
              f"{v['prompt_tokens_mean']:>9.0f} "
              f"{(v['cached_tokens'] / max(1, v['n'])):>9.0f} "
              f"{('—' if saved is None else f'{saved:+.1%}'):>8s}")
    print("=" * 96)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-bucket", type=int, default=6)
    ap.add_argument("--variants", default=",".join(VARIANTS))
    ap.add_argument("--json", default=str(OUT))
    ap.add_argument("--warm-cache", action="store_true",
                    help="先发一遍预热，再测第二遍（模拟多轮会话里'第二轮起'的热缓存状态）")
    ap.add_argument("--warm-gap", type=float, default=1.5)
    ap.add_argument("--resume", action="store_true",
                    help="续跑：读已有 JSON，跳过已完成的 (task, variant) 并追加。"
                         "长任务一次跑几十分钟，设备空闲会被挂起，所以必须能分小批推进。")
    ap.add_argument("--max-calls", type=int, default=0,
                    help="本次最多跑多少次调用（0 = 不限）。用于把长基准切成小批。")
    args = ap.parse_args()

    url = _url(os.environ.get("HELIX_CLOUD_URL", ""))
    key = os.environ.get("HELIX_CLOUD_KEY", "")
    model = os.environ.get("HELIX_CLOUD_MODEL", "")
    if not (url and key and model):
        print("缺少云端环境变量", file=sys.stderr)
        return 2
    tasks = make_tasks(args.per_bucket)
    by_bucket = {}
    for t in tasks:
        by_bucket.setdefault(t.bucket, 0)
        by_bucket[t.bucket] += 1
    est = sum(len(t.messages) for t in tasks)
    print(f"任务 {len(tasks)} 条 {by_bucket}；上游 {url} / {model}")
    print(f"消息总数 {est}（长任务占大头，用于制造真实上下文压力）\n")

    variants = [v.strip() for v in args.variants.split(",") if v.strip()]
    gws: dict[str, Gateway | None] = {
        v: (build_gateway(v) if v != "baseline" else None) for v in variants}
    rows: list[dict] = []
    done: set[tuple[str, str]] = set()
    if args.resume:
        prev = Path(args.json)
        if prev.exists():
            try:
                old = json.loads(prev.read_text(encoding="utf-8")).get("rows") or []
                rows = [r for r in old if r.get("variant") in variants]
                done = {(r["task"], r["variant"]) for r in rows}
                print(f"续跑：已有 {len(rows)} 行，跳过 {len(done)} 个 (task,variant)")
            except Exception as e:  # noqa: BLE001
                print(f"续跑读取失败（忽略）：{e}")
    rng = random.Random(20260220)
    calls_made = 0
    for t in tasks:
        order = list(variants)
        rng.shuffle(order)          # 逐任务打乱变体顺序，抵消云端缓存的前后偏置
        print(f"── 任务 {t.tid}（{t.bucket}）变体顺序 {order} ──")
        for variant in order:
            if (t.tid, variant) in done:
                continue
            if args.max_calls and calls_made >= args.max_calls:
                print(f"\n达到本次上限 {args.max_calls} 次调用，停止（可用 --resume 续）")
                _save(args.json, rows, tasks)
                return 0
            if args.warm_cache:
                # 预热：用**同一个 body** 先发一遍并丢弃，让云端把这段前缀缓存住。
                # 这样测到的是"多轮会话里第二轮起"的真实状态。
                run_one(variant, gws[variant], t, model, url, key)
                time.sleep(args.warm_gap)
            row = run_one(variant, gws[variant], t, model, url, key)
            rows.append(row)
            calls_made += 1
            print(f"  {variant:9s} {'✅' if row['hit'] else '❌'} "
                  f"{row['ms']:7.0f}ms prompt={row['prompt_tokens']:>6} "
                  f"cached={row['cached_tokens']:>6} "
                  f"msgs={row['sent_messages']:>3} {row['answer'][:26]!r}",
                  flush=True)
        print()

    print_table(summarize(rows))
    _save(args.json, rows, tasks)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
