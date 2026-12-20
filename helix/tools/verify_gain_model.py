#!/usr/bin/env python3
"""校验"收益模型"本身：预测的组合收益 vs 实测的组合收益。

为什么需要这个工具：标定只给出**单瓦片消融**的收益，而组合器要把多个瓦片叠加。
如果假设收益可加，就会系统性高估——实测印证过高估 165%。

这里对每条真实请求算三个数：

  additive   Σ gain_at(ctx)                       —— 加性假设（旧的隐含模型）
  marginal   Σ gain_at(ctx)·coverage_factor       —— 质量通道覆盖后的边际收益（新模型）
  actual     tokens_before − tokens_after         —— 真跑一遍管线

然后按预设（`compress` / `lean` / `chat` …）比较误差。**误差才是模型的质量指标**，
单个瓦片的数字再准，叠加错了整个组合优化就失去意义。

用法：
  python3 -m helix.tools.verify_gain_model
  python3 -m helix.tools.verify_gain_model --corpus helix/data/raw/calib_real.jsonl --limit 8
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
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
from helix.gateway.sca.compose import (  # noqa: E402
    _expand,
    mass_of,
    rate_of,
)
from helix.gateway.sca.ir import estimate_tokens  # noqa: E402

DEFAULT_CORPUS = Path("helix/data/raw/calib_real.jsonl")

#: 重点校验的预设（互斥组结构不同，误差来源也不同）
PRESETS = ("compress", "lean", "chat", "hybrid", "frugal")


def _req_tokens(req: ChatRequest) -> int:
    n = sum(estimate_tokens(getattr(m, "content", "") or "") for m in req.messages)
    if req.tools:
        n += estimate_tokens(json.dumps(req.tools, ensure_ascii=False))
    return n


def predict(names: list[str], ctx_tokens: float,
            mass: dict[str, float]) -> tuple[float, float]:
    """返回 (加性预测, 次模覆盖预测)。

    次模：`f(S) = Σ_b mass[b]·max_{t∈S} rate(t)`，与顺序无关；
    加性：`Σ gain_at(ctx)`，就是旧模型隐含的假设。
    """
    additive = 0.0
    rates: dict[str, float] = {}
    for name in names:
        meta = METAS.get(name)
        if meta is None:
            continue
        additive += meta.gain_at(ctx_tokens)
        rate = rate_of(meta)
        for bucket in _expand(meta):
            if rate > rates.get(bucket, 0.0):
                rates[bucket] = rate
    marginal = sum(mass.get(b, 0.0) * r for b, r in rates.items())
    # 无 targets 的瓦片（facts/prefix/cache…）收益是加性的，单独补回
    for name in names:
        meta = METAS.get(name)
        if meta is None or _expand(meta):
            continue
        marginal += meta.gain_at(ctx_tokens)
    return additive, marginal


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", default=str(DEFAULT_CORPUS))
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 条（0 = 全部）")
    args = ap.parse_args()

    reg = build_registry()
    rows = [json.loads(x) for x in
            Path(args.corpus).read_text(encoding="utf-8").splitlines() if x.strip()]
    if args.limit:
        rows = rows[:args.limit]
    if not rows:
        print("语料为空", file=sys.stderr)
        return 2

    print(f"语料 {len(rows)} 条真实请求；逐预设比较 加性 / 边际 / 实测\n")
    header = f"{'预设':10s} {'加性预测':>10s} {'边际预测':>10s} {'实测':>10s} " \
             f"{'加性误差':>9s} {'边际误差':>9s}"
    print(header)
    print("-" * len(header))
    summary = {}
    for preset in PRESETS:
        names = [n for n in PRESET_ALIASES.get(preset, ()) if n in reg.names()]
        adds: list[float] = []
        margs: list[float] = []
        acts: list[float] = []
        for r in rows:
            req = ChatRequest.from_dict({"messages": r["messages"], "max_tokens": 64,
                                         "tools": r.get("tools") or []})
            ir = request_to_ir(req)
            ctx = float(ir.context_tokens)
            mass = mass_of(ir)
            add, marg = predict(names, ctx, mass)
            rr = sca_pipeline.run(ir, names, reg, {"request": req, "tiles": names})
            actual = ctx - float(_req_tokens(ir_to_request(rr.ir, base=req)))
            adds.append(add)
            margs.append(marg)
            acts.append(actual)
        a, m, act = statistics.mean(adds), statistics.mean(margs), statistics.mean(acts)
        # 相对误差按实测绝对值归一（实测可能为一小段，避免除零）
        denom = max(1.0, abs(act))
        ea = (a - act) / denom
        em = (m - act) / denom
        summary[preset] = {"additive": a, "marginal": m, "actual": act,
                           "err_additive": ea, "err_marginal": em, "tiles": names}
        print(f"{preset:10s} {a:>10,.0f} {m:>10,.0f} {act:>10,.0f} "
              f"{ea:>+9.1%} {em:>+9.1%}")

    print("\n=== 判据 ===")
    worst_a = max(abs(v["err_additive"]) for v in summary.values())
    worst_m = max(abs(v["err_marginal"]) for v in summary.values())
    print(f"加性模型最大相对误差 {worst_a:.1%}；边际模型最大相对误差 {worst_m:.1%}")
    if worst_m < worst_a:
        print("→ 边际模型**更接近实测**：收益确实不可加，通道覆盖折算方向正确")
    else:
        print("→ 边际模型没有改善：通道划分或折算方式需要重新考虑")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
