#!/usr/bin/env python3
"""瓦片代价标定：用真实形状的输入测量每个瓦片的真实收益与代价。

为什么必须做这件事：`adapters.METAS` 里的 gain/cost 绝大部分是 dsh-ago 的旧记录，
而组合器（`compose`）的**全部正确性**都建立在"等效成本算得准"上。
代价表错了，分阶段贪心与划分拟阵的近似保证就失去意义。

## 方法：单瓦片消融

对每条输入 x，跑两次：
  baseline = 原样（无瓦片）
  with_t   = 只应用瓦片 t

    gain(t) = mean_x [ tokens(baseline) − tokens(with_t) ]
    cost(t) = mean_x [ max(0, tokens(with_t) − tokens(baseline)) ]
    ms(t)   = 瓦片自身耗时
    breaks(t) = prefix_hash 是否改变

`gain` 单位是**等效 token**（净省）——这正是 `TileMeta.gain` 的口径。
`saves_tokens`（若为负 = 净增）就是 −cost。

## 语料：按真实 agent 会话形状生成

短（3 条）→ 中（10 条，1 工具输出）→ 长（26 条，3 出口）→ 超长（40 条，20KB 日志）。
每条都在头/中/尾埋三处事实，用来同时检查"压缩有没有吃掉事实"。

用法：
  python3 -m helix.tools.calibrate_tiles
  python3 -m helix.tools.calibrate_tiles --json helix/data/reports/tiles.cost.json
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.gateway.contract import ChatRequest  # noqa: E402
from helix.gateway.sca import pipeline as sca_pipeline  # noqa: E402
from helix.gateway.sca.adapters import (  # noqa: E402
    METAS,
    PRESET_ALIASES,
    build_registry,
    ir_to_request,
    request_to_ir,
)
from helix.gateway.sca.ir import estimate_tokens  # noqa: E402

# ---------------------------------------------------------------- 语料

FACTS = {"头": "AURORA-7731", "中": "5000", "尾": "8 核"}
FILLER = [
    "我们讨论了排期和依赖关系，暂时没有结论。",
    "设计稿还需要再评审一轮，主要是交互细节。",
    "测试环境已经就绪，等提测通知。",
    "文档结构要统一，章节编号下周补齐。",
    "上次的复盘结论是沟通成本偏高。",
    "接口字段命名要跟后端再对一次。",
]


def _log(n_lines: int) -> str:
    return "\n".join(f"[debug] step={i} stage=pipeline elapsed=minor ok=true msg=noop"
                     for i in range(n_lines))


def _config_json(n_fields: int) -> str:
    return "{\n" + ",\n".join(f'  "field_{i}": "value_{i}"' for i in range(n_fields)) + "\n}"


def _tool_pair(cid: str, name: str, out: str) -> list[dict]:
    return [{"role": "assistant", "content": "",
             "tool_calls": [{"id": cid, "type": "function",
                             "function": {"name": name, "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": cid, "content": out, "name": name}]


def _filler(n: int) -> list[dict]:
    return [{"role": "user" if i % 2 else "assistant",
             "content": FILLER[i % len(FILLER)]} for i in range(n)]


def corpus() -> list[tuple[str, list[dict]]]:
    head = [{"role": "user", "content": f"项目代号是 {FACTS['头']}，先记一下。"},
            {"role": "assistant", "content": "好的。"}]
    mid = [{"role": "user", "content": f"预算批了 {FACTS['中']} 美元。"},
           {"role": "assistant", "content": "收到。"}]
    tail = [{"role": "user", "content": f"服务器 {FACTS['尾']}。"},
            {"role": "assistant", "content": "明白。"}]
    probe = [{"role": "user", "content": "总结代号、预算、核数。"}]
    sysmsg = [{"role": "system", "content": "你是助手，记住关键数值，回答简洁。"}]

    short = sysmsg + head + mid + tail + probe
    medium = sysmsg + head + _filler(3) + mid + _tool_pair("c1", "read_log", _log(30)) \
        + _filler(2) + tail + probe
    long = (sysmsg + head + _filler(4) + mid
            + _tool_pair("c1", "read_log", _log(40))
            + _filler(14)
            + _tool_pair("c2", "dump_config", _config_json(50))
            + _filler(4) + tail + probe)
    xlong = (sysmsg + head + _filler(4) + mid
             + _tool_pair("c1", "read_log", _log(120))
             + _filler(20)
             + _tool_pair("c2", "dump_config", _config_json(120))
             + _filler(10)
             + _tool_pair("c3", "read_log", _log(120))
             + _filler(6) + tail + probe)
    return [("短(3条)", short), ("中(10条)", medium),
            ("长(26条)", long), ("超长(40条)", xlong)]


def load_corpus(path: str) -> list[tuple[str, list[dict]]]:
    """读真实语料 JSONL（每行 `{label, messages}`，由 `build_calib_corpus` 生成）。

    用真实载荷而不是合成载荷标定，是这套代价表可信的前提：合成语料是
    `[debug] step=...` 这种高重复文本，压缩率虚高，会把 `middle`/`scp` 的
    gain 抬到不真实的高度。
    """
    cases: list[tuple[str, list[dict]]] = []
    for i, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines()):
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        msgs = [m for m in (row.get("messages") or [])
                if isinstance(m, dict) and m.get("role")]
        if not msgs:
            continue
        w = row.get("weight")
        tools = row.get("tools") or []
        cases.append((row.get("label") or f"case{i}", msgs,
                      1.0 if w is None else float(w), tools))
    return cases


# ---------------------------------------------------------------- 测量


def _tokens_of(msgs: list[dict]) -> int:
    return sum(estimate_tokens(m.get("content") or "") for m in msgs)


def _norm(cases) -> list[tuple[str, list[dict], float, list[dict]]]:
    """统一成 (label, msgs, weight, tools)；2 元组缺省等权、无工具。"""
    out = []
    for c in cases:
        out.append((c[0], c[1],
                    float(c[2]) if len(c) >= 3 else 1.0,
                    list(c[3]) if len(c) >= 4 else []))
    return out


def _wmean(vals: list[float], ws: list[float]) -> float:
    tot = sum(ws)
    if tot <= 0:
        return statistics.mean(vals) if vals else 0.0
    return sum(v * w for v, w in zip(vals, ws)) / tot


def _req_tokens(req: ChatRequest) -> int:
    """一次请求的输入 token 估算：**消息 + 工具 schema**。

    工具 schema 是真实请求里的大头（72 个工具 ≈ 53,885 字符 ≈ 28K token），
    不计入就没有任何瓦片的收益能被看见（`shrink_tools`/`tools_off` 会一直是 0）。
    """
    n = 0
    for m in req.messages:
        content = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
        n += estimate_tokens(content or "")
    if req.tools:
        n += estimate_tokens(json.dumps(req.tools, ensure_ascii=False))
    return n


@dataclass
class TileStat:
    name: str
    kind: str
    gain: float = 0.0            # 平均净省 token（负 = 净增）
    tile_ms: float = 0.0         # 瓦片自身耗时
    breaks_prefix: bool = False
    #: 是否毁掉**整段**缓存（改写历史 → 从第一个改动处起失效）
    breaks_cache: bool = False
    errored: bool = False
    per_size: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"name": self.name, "kind": self.kind, "gain": round(self.gain, 1),
                "tile_ms": round(self.tile_ms, 3), "breaks_prefix": self.breaks_prefix,
                "errored": self.errored,
                "per_size": {k: round(v, 1) for k, v in self.per_size.items()}}


def measure(tiles: list[str], registry, cases) -> tuple[float, float, bool, bool, dict]:
    """返回 (平均净省 token, 平均耗时, 破头部?, 破整段缓存?, 报错?, 分档明细)。"""
    cases = _norm(cases)
    savings: list[float] = []
    times: list[float] = []
    ws: list[float] = []
    breaks = False
    breaks_cache = False
    errored = False
    per_sum: dict[str, float] = {}
    per_w: dict[str, float] = {}
    for label, msgs, w, tools in cases:
        req = ChatRequest.from_dict({"messages": msgs, "max_tokens": 64,
                                     "tools": tools})
        base_tokens = _req_tokens(req)
        ir = request_to_ir(req)
        ctx = {"request": req, "tiles": tiles}
        t0 = time.perf_counter()
        rr = sca_pipeline.run(ir, tiles, registry, ctx)
        dt = (time.perf_counter() - t0) * 1000
        out_tokens = _req_tokens(ir_to_request(rr.ir, base=req))
        saving = base_tokens - out_tokens
        savings.append(saving)
        ws.append(w)
        # 同一分档下可能有多条真实请求 → 记该档的加权均值
        per_sum[label] = per_sum.get(label, 0.0) + saving * w
        per_w[label] = per_w.get(label, 0.0) + w
        times.append(dt)
        if not rr.prefix_preserved:
            breaks = True
        if not rr.cache_preserved:
            breaks_cache = True
        if rr.errors:
            errored = True
    per = {k: per_sum[k] / per_w[k] for k in per_sum}
    return (_wmean(savings, ws), _wmean(times, ws), breaks, breaks_cache, errored, per)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="helix/data/reports/tiles.cost.json")
    ap.add_argument("--corpus", default="",
                    help="真实语料 JSONL（build_calib_corpus 的输出）；缺省用合成语料")
    args = ap.parse_args()

    registry = build_registry()
    cases = load_corpus(args.corpus) if args.corpus else corpus()
    print(f"{'真实（请求前缀）' if args.corpus else '合成'}语料 {len(cases)} 条：")
    by_b: dict[str, list[int]] = {}
    for c in _norm(cases):
        label, msgs, _, tools = c
        chars = sum(len(str(m.get('content') or '')) for m in msgs)
        tchars = len(json.dumps(tools, ensure_ascii=False)) if tools else 0
        tokens = _tokens_of(msgs) + (estimate_tokens(json.dumps(tools, ensure_ascii=False))
                                     if tools else 0)
        by_b.setdefault(label, []).append(chars + tchars)
        print(f"  {label:3s} {len(msgs):>4} 条 / {chars:>7}+{tchars:>5} 字符 / "
              f"{tokens:>6} token(估)")
    for label, sizes in by_b.items():
        print(f"  [{label}] n={len(sizes)} 字符 "
              f"{min(sizes)}~{max(sizes)}（中位 {int(statistics.median(sizes))}）")

    # 基线
    base_savings, base_ms, *_ = measure([], registry, cases)
    print(f"\n基线（无瓦片）: 净省 {base_savings:+.0f} token, {base_ms:.1f}ms")

    stats: list[TileStat] = []
    for name, meta in METAS.items():
        if meta.kind.value == "persist":      # 落库不进 token 优化，跳过
            continue
        g, ms, brk, brk_cache, err, per = measure([name], registry, cases)
        stats.append(TileStat(name=name, kind=meta.kind.value, gain=g, tile_ms=ms,
                              breaks_prefix=brk, breaks_cache=brk_cache,
                              errored=err, per_size=per))

    stats.sort(key=lambda s: s.gain, reverse=True)
    labels = list(dict.fromkeys(c[0] for c in _norm(cases)))
    print(f"\n{'瓦片':16s} {'类型':9s} {'净省token':>10s} {'耗时ms':>8s} {'破头':>5s} "
          f"{'破缓存':>6s} {'报错':>4s}  分档（{'/'.join(labels)}）")
    print("-" * 112)
    for s in stats:
        sizes = "/".join(f"{s.per_size.get(k, 0):+.0f}" for k in labels)
        print(f"{s.name:16s} {s.kind:9s} {s.gain:>+10.0f} {s.tile_ms:>8.1f} "
              f"{'YES' if s.breaks_prefix else '-':>5s} "
              f"{'YES' if s.breaks_cache else '-':>6s} "
              f"{'!' if s.errored else '-':>4s}  {sizes}")

    # 预设组合
    print(f"\n{'预设':12s} {'净省token':>10s} {'耗时ms':>8s}")
    print("-" * 34)
    preset_rows = {}
    for name, names in PRESET_ALIASES.items():
        avail = [n for n in names if n in registry.names()]
        g, ms, brk, brk_cache, err, _ = measure(avail, registry, cases)
        preset_rows[name] = {"gain": g, "ms": ms, "breaks": brk,
                             "breaks_cache": brk_cache, "names": avail}
        print(f"{name:12s} {g:>+10.0f} {ms:>8.1f}")

    # 建议的 METAS 更新
    print("\n=== 与当前 METAS 声明的偏差（括号内为声明值）===")
    drift = []
    for s in stats:
        declared = METAS[s.name].gain
        if abs(s.gain - declared) > max(20.0, 0.25 * max(1.0, abs(declared))):
            drift.append((s.name, declared, s.gain))
            print(f"  {s.name:16s} 声明 {declared:>+7.0f} → 实测 {s.gain:>+7.0f}")
    if not drift:
        print("  无显著偏差")

    out = {
        "corpus_kind": "real" if args.corpus else "synthetic",
        "corpus_path": args.corpus,
        "corpus": [{"label": k, "msgs": len(m),
                    "chars": sum(len(str(x.get('content') or '')) for x in m),
                    "tools": len(t)}
                   for k, m, _w, t in _norm(cases)],
        "tiles": [s.to_dict() for s in stats],
        "presets": {k: {"gain": round(v["gain"], 1), "ms": round(v["ms"], 2),
                        "breaks_prefix": v["breaks"]} for k, v in preset_rows.items()},
        "drift": [{"name": n, "declared": d, "measured": round(g, 1)} for n, d, g in drift],
    }
    p = Path(args.json)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果 -> {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
