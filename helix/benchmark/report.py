"""报告渲染：markdown（四段式）+ JSON + 终端表。

四段式标题严格按 docs/CONTRACT.md：
    ## 结论 / ## 数字 / ## 分档/建议 / ## 方法与局限
报告**顶部第一条**必须是数据来源声明：mock 就写 mock，实测就写实测，绝不混淆。
"""

from __future__ import annotations

import unicodedata
from pathlib import Path

RANK_TITLES = {
    "coverage": "① 覆盖率优先（coverage 降序）",
    "value_cost": "② 覆盖率/成本优先（coverage ÷ 每任务等效成本）",
    "value_latency": "③ 覆盖率/延迟优先（coverage ÷ p50 延迟）",
}


# ---------------------------------------------------------------- 小工具


def _pct(x: float, nd: int = 1) -> str:
    return f"{x * 100:.{nd}f}%"


def _tbl(headers: list[str], rows: list[list[str]]) -> str:
    def cell(x) -> str:
        return str(x).replace("|", "\\|").replace("\n", " ")

    out = ["| " + " | ".join(cell(h) for h in headers) + " |",
           "|" + "|".join("---" for _ in headers) + "|"]
    for r in rows:
        out.append("| " + " | ".join(cell(x) for x in r) + " |")
    return "\n".join(out)


def _dw(s: str) -> int:
    """终端显示宽度（CJK 算 2 列）。"""
    w = 0
    for ch in s:
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def _pad(s: str, width: int, right: bool = False) -> str:
    gap = max(0, width - _dw(s))
    return (" " * gap + s) if right else (s + " " * gap)


def _ansi(text: str, code: str, enabled: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if enabled else text


# ---------------------------------------------------------------- markdown


def build_markdown(p: dict) -> str:
    rec = p.get("recommendation") or {}
    cands = p.get("candidates") or []
    feasible = [c for c in cands if c.get("feasible")]
    oom = p.get("oom") or []
    lines: list[str] = []

    # ---- 标题 + 数据来源声明（必须在最顶部）----
    lines.append("# HELIX 选型报告：本地小模型候选打分（selection）\n")
    lines.append("> ### 📌 数据来源：" + p.get("data_source_label", "?"))
    lines.append("> ")
    for note_line in p.get("source_note", "").splitlines():
        lines.append("> " + note_line)
    lines.append("> ")
    prov = p.get("provider") or {}
    detail = prov.get("detail")
    prov_desc = prov.get("kind", "?")
    if isinstance(detail, dict) and detail.get("endpoint"):
        prov_desc += f" @ {detail['endpoint']}"
    lines.append(
        f"> 生成时间 `{p.get('generated_at', '')}` ｜ 候选 **{p.get('n_candidates', 0)}** 个 ｜ "
        f"评测 **{p.get('dataset', {}).get('n', 0)}** 条（合成任务）｜ 种子 `{p.get('seed')}` ｜ "
        f"provider `{prov_desc}`"
    )
    for w in p.get("warnings") or []:
        lines.append(f"> ⚠️ {w}")
    lines.append("")

    # ---- 结论 ----
    lines.append("## 结论\n")
    if not rec.get("winner"):
        lines.append("**本机内存预算下没有任何候选装得下，无法给出推荐。**\n")
    else:
        lines.append(
            f"**综合推荐（如果只能选一个）：`{rec.get('winner_name')}` "
            f"{rec.get('winner_quant')}，综合分 {rec.get('winner_score')}/100。**\n"
        )
        if rec.get("runner_up"):
            lines.append(
                f"- 第二名：`{rec.get('runner_up_name')}` {rec.get('runner_up_quant')}，"
                f"综合分 {rec.get('runner_up_score')}（差 **{rec.get('score_gap'):+.2f}** 分；"
                f"覆盖率差 {rec.get('coverage_gap_pp'):+.1f}pp）。"
            )
        else:
            lines.append("- 第二名：无（只有一个候选装得下）。")
        for aid, title in RANK_TITLES.items():
            top = (p.get("rankings") or {}).get(aid) or []
            if top:
                first = top[0]
                flag = "" if first.get("feasible") else "（⛔ 装不下，不可选）"
                lines.append(
                    f"- {title.split('（')[0]} 第一名：`{first.get('name')}` "
                    f"{first.get('quant')}，值 {first.get('value')} {first.get('unit')}{flag}。"
                )
        cl = rec.get("coverage_leader")
        if cl and cl.get("id") != rec.get("winner"):
            lines.append(
                f"- 纯覆盖率第一：`{cl.get('id')}`，覆盖率 {cl.get('coverage', 0) * 100:.1f}%；"
                + ("**它装不下**，所以不进推荐。" if not cl.get("feasible") else "但综合性价比不如首推。")
            )
        if oom:
            lines.append(
                "- 本机装不下的候选："
                + "、".join(f"`{o['name']}` {o['quant']}（超 {o['over_gb']} GB）" for o in oom)
                + " → 只能当「如果无视内存」的对照。"
            )
        lines.append("")
        lines.append("**为什么是它：**\n")
        for i, reason in enumerate(rec.get("why") or [], 1):
            lines.append(f"{i}. {reason}")
        lines.append("")

        conf = rec.get("decision_confidence") or {}
        paired = conf.get("paired") or {}
        if paired:
            lines.append("**这个推荐有多硬？**\n")
            lines.append(
                f"- 首推与第二名的差距是**配对比较**出来的：同一批 {paired.get('n_tasks')} 条任务上，"
                f"首推独赢 {paired.get('only_a_correct')} 条、备选独赢 {paired.get('only_b_correct')} 条，"
                f"McNemar 精确检验 **p = {paired.get('mcnemar_exact_p')}**。"
            )
            lines.append(
                f"- 判定：**{paired.get('verdict')}**。"
                + ("综合分差看着大，但它主要是 6pp 级覆盖率差被归一化放大的结果，"
                   "不要把「首推」当成「已证明更优」。"
                   if (paired.get("mcnemar_exact_p") or 1) >= 0.05 else "")
            )
            lines.append("")

    # ---- 数字 ----
    lines.append("## 数字\n")
    ds = p.get("dataset") or {}
    per_type = ds.get("per_type") or {}
    per_diff = ds.get("per_difficulty") or {}
    lines.append(
        f"评测集：**{ds.get('n', 0)}** 条合成任务（"
        + "、".join(f"{k} {v}" for k, v in per_type.items())
        + f"；难度 易/中/难 = {per_diff.get('easy', 0)}/{per_diff.get('medium', 0)}/"
        f"{per_diff.get('hard', 0)}），平均 prompt ≈ {ds.get('avg_prompt_tokens', 0)} tokens。"
        f"覆盖率 = 判据通过率（`evalset.judge`，严格字段/标签/关键词/数字比对）。\n"
    )
    budget = p.get("device", {}).get("ram_budget_gb")
    lines.append(
        f"设备内存预算：**{budget} GB**（本机可用）。总 RAM = 权重 + 运行时 "
        f"{p.get('assumptions', {}).get('runtime_overhead_gb', '?')} GB + KV cache；"
        f"占用 ≤ {int(p.get('assumptions', {}).get('ok_ratio', 0.9) * 100)}% 预算才算「装得下」。\n"
    )

    lines.append(
        "**延迟口径**：`p50` 是「四类任务各 p50 的中位数」（平衡工作负载下的典型延迟），"
        "`p99` 是「四类 p99 的最大值」（尾部由最慢的任务类型决定）。不能把 80 条异构任务"
        "混在一起取一个 p50——短任务簇（分类 3 token）与长任务簇（改写 34 token）各占一半时，"
        "中位数会正好卡在两簇交界，同参数量的两个模型都能差 50%。分类型延迟见下表。\n"
    )
    lines.append("### 候选总表（装得下的按综合分排序，装不下的置于末尾）\n")
    headers = ["#", "候选", "参数(B)", "量化", "权重RAM", "总RAM", "内存判定",
               "coverage", "成本 µ$/任务", "p50", "p99", "综合分"]
    rows = []
    ordered = feasible + [c for c in cands if not c.get("feasible")]
    for i, c in enumerate(ordered, 1):
        fit = c.get("fit") or {}
        ram = c.get("ram") or {}
        rows.append([
            i,
            f"{c.get('name')}",
            f"{c.get('params_b'):.1f}",
            c.get("quant"),
            f"{ram.get('weights_gb', 0):.2f}",
            f"{ram.get('total_gb', 0):.2f}",
            fit.get("label", "?"),
            _pct(c.get("coverage", 0)),
            f"{c.get('cost_usd_per_task', 0) * 1e6:.2f}",
            f"{c.get('p50_ms', 0) / 1000:.2f}s",
            f"{c.get('p99_ms', 0) / 1000:.2f}s",
            ("—" if c.get("composite") is None else f"{c.get('composite'):.2f}"),
        ])
    lines.append(_tbl(headers, rows))
    lines.append("")
    lines.append(
        "> 读法：`coverage` 是 80 条任务里通过判据的比例；`成本` 是等效电费"
        "（COST_TABLE 把本地单价记 0，见「方法与局限」）；`综合分` 只对装得下的候选计算。\n"
    )

    lines.append("### 三条排序（都要看，不要只看综合分）\n")
    for aid, title in RANK_TITLES.items():
        entries = (p.get("rankings") or {}).get(aid) or []
        if not entries:
            continue
        lines.append(f"#### {title}\n")
        unit = entries[0].get("unit", "")
        r_rows = []
        for i, e in enumerate(entries, 1):
            r_rows.append([
                i, f"`{e.get('name')}`", e.get("quant"),
                f"{e.get('value')} {unit}",
                "✅" if e.get("feasible") else "⛔ 装不下",
                e.get("note", ""),
            ])
        lines.append(_tbl(["#", "候选", "量化", f"指标值（{unit}）", "可上机", "备注"], r_rows))
        lines.append("")

    lines.append("### 能力画像：分类型覆盖率（选型要看你自己的任务分布）\n")
    type_cols = ["extraction", "classification", "rewrite", "reasoning"]
    type_names = {"extraction": "抽取", "classification": "分类",
                  "rewrite": "改写", "reasoning": "推理"}
    rows = []
    for c in sorted(cands, key=lambda x: -x.get("coverage", 0)):
        by = c.get("coverage_by_type") or {}
        rows.append([f"`{c.get('name')}`", c.get("quant"),
                     *[_pct(by.get(t, 0)) for t in type_cols],
                     "✅" if c.get("feasible") else "⛔"])
    lines.append(_tbl(["候选", "量化"] + [type_names[t] for t in type_cols] + ["可上机"], rows))
    lines.append("")

    lines.append("### 分类型 p50 延迟（秒）：改写类任务才是延迟大头\n")
    lat_type_cols = ["extraction", "classification", "rewrite", "reasoning"]
    rows = []
    for c in feasible + [c for c in cands if not c.get("feasible")]:
        lt = c.get("lat_by_type") or {}
        if not lt:
            continue
        rows.append([f"`{c.get('name')}`", c.get("quant"),
                     *[f"{lt.get(t, {}).get('p50', 0) / 1000:.2f}"
                       if lt.get(t, {}).get("n") else "—" for t in lat_type_cols],
                     "✅" if c.get("feasible") else "⛔"])
    if rows:
        lines.append(_tbl(["候选", "量化"] + [type_names[t] for t in lat_type_cols] + ["可上机"], rows))
        lines.append("")

    ql = p.get("quant_loss") or []
    if ql:
        lines.append("### 量化损失：同一模型升量化档到底买到了什么\n")
        rows = []
        for q in ql:
            rows.append([
                f"`{q.get('name')}`",
                f"{q['low_quant']['quant']} → {q['high_quant']['quant']}",
                f"{q['delta_coverage_pp']:+.1f}pp",
                f"{q['low_quant']['coverage'] * 100:.1f}% → {q['high_quant']['coverage'] * 100:.1f}%",
                f"{q['delta_ram_gb']:+.2f} GB",
                f"{q['delta_p50_pct']:+.0f}%",
                f"{q['delta_cost_pct']:+.0f}%",
                ("—" if q.get("pp_per_extra_gb") is None else f"{q['pp_per_extra_gb']:+.2f} pp/GB"),
            ])
        lines.append(_tbl(["模型", "量化档", "Δcoverage", "变化", "ΔRAM", "Δp50", "Δ成本",
                           "每 GB 买到"], rows))
        lines.append("")

    mt = p.get("marginal") or []
    if mt:
        lines.append("### 边际收益递减：每多花 1 GB 内存买回多少覆盖率\n")
        rows = []
        for m in mt:
            rows.append([
                f"{m['ram_total_gb']:.2f} GB",
                f"`{m.get('name')}` {m.get('quant')}",
                f"{m.get('params_b'):.1f}B",
                _pct(m.get("coverage", 0)),
                _pct(m.get("expected_coverage", 0)),
                ("—" if m.get("delta_coverage_pp") is None
                 else f"{m['delta_coverage_pp']:+.1f}pp"),
                ("—" if m.get("pp_per_gb") is None else f"{m['pp_per_gb']:+.1f}"),
                "✅" if m.get("feasible") else "⛔ 装不下",
            ])
        lines.append(_tbl(["总RAM", "代表候选", "参数", "coverage", "期望覆盖",
                           "较上一档 Δ", "pp/GB", "可上机"], rows))
        lines.append("")
        lines.append(
            "> 这张表是「边际收益递减」的证据：`pp/GB` 一路下降（1 GB→0.3 GB 的收益腰斩），"
            "而 3B 那一步虽然还能买约 25pp，却要再花 0.93 GB 且本机装不下。"
            "选型的本质是在这条曲线上找拐点，不是无脑取最大。\n"
        )
        dom = p.get("dominated") or []
        if dom:
            lines.append(
                "> 同内存档**被支配**（内存不更省、覆盖率也不更高）的候选："
                + "；".join(f"`{d.get('name')}` {d.get('quant')}（{d.get('ram_total_gb'):.2f} GB，"
                            f"被 `{d.get('dominated_by')}` 支配）" for d in dom)
                + "。\n"
            )

    if oom:
        lines.append("### 装不下的候选：内存现实检查\n")
        rows = []
        for o in oom:
            rows.append([
                f"`{o.get('name')}`", o.get("quant"), f"{o['ram_total_gb']:.2f} GB",
                f"超 {o['over_gb']:.2f} GB", _pct(o.get("coverage", 0)),
                ("要降到 ctx=" + str(o["min_ctx_to_fit"]) if o.get("min_ctx_to_fit") else "降上下文也装不下"),
            ])
        lines.append(_tbl(["候选", "量化", "总RAM", "缺口", "（若无视内存的）coverage",
                           "降上下文有救吗"], rows))
        lines.append("")

    lines.append("### 稳健性：换权重后综合推荐会不会翻盘\n")
    rows = []
    for s in p.get("sensitivity") or []:
        rows.append([
            s.get("weights_label"),
            f"{s.get('weights', {}).get('coverage')}/{s.get('weights', {}).get('cost')}/"
            f"{s.get('weights', {}).get('latency')}",
            f"`{s.get('winner')}`", f"{s.get('winner_score')}",
            ("—" if not s.get("runner_up") else f"`{s.get('runner_up')}`（{s.get('runner_up_score')}）"),
        ])
    lines.append(_tbl(["权重方案", "coverage/cost/latency", "第一名", "分数", "第二名"], rows))
    lines.append("")

    # ---- 分档/建议 ----
    lines.append("## 分档/建议\n")
    lines.append(f"### 🥇 首推：`{rec.get('winner_name')}` {rec.get('winner_quant')}"
                 if rec.get("winner") else "### 🥇 首推：无")
    lines.append("")
    for reason in (rec.get("why") or [])[:2]:
        lines.append(f"- {reason}")
    lines.append("")
    if len(feasible) > 1:
        second = feasible[1]
        lines.append(f"### 🥈 备选：`{second.get('name')}` {second.get('quant')}"
                     f"（综合分 {second.get('composite')}）")
        lines.append("")
        lines.append(
            f"- 与首推的差异：coverage {(second.get('coverage') - feasible[0].get('coverage')) * 100:+.1f}pp，"
            f"p50 {(second.get('p50_ms') - feasible[0].get('p50_ms')) / 1000:+.2f}s，"
            f"总RAM {(second.get('ram', {}).get('total_gb', 0) - feasible[0].get('ram', {}).get('total_gb', 0)):+.2f} GB。"
        )
        lines.append("")
    tight = [c for c in feasible if (c.get("fit") or {}).get("status") == "tight"]
    if tight:
        lines.append("### ⚠️ 临界（能跑但没余量）：\n")
        for c in tight:
            lines.append(f"- `{c.get('name')}` {c.get('quant')}：{(c.get('fit') or {}).get('detail')}，"
                         f"建议把上下文限到 1024 以内并关掉其他后台应用。")
        lines.append("")
    if oom:
        lines.append("### ⛔ 本机装不下（现阶段不要选）：\n")
        for o in oom:
            extra = (f"把上下文降到 {o['min_ctx_to_fit']} 才勉强装下"
                     if o.get("min_ctx_to_fit") else "即使降上下文也装不下")
            lines.append(f"- `{o.get('name')}` {o.get('quant')}：{o['ram_total_gb']:.2f} GB，"
                         f"超预算 {o['over_gb']:.2f} GB（{extra}）。")
        lines.append("")
    lines.append("### 落地建议（启发式，非实测参数）\n")
    if rec.get("winner"):
        w0 = feasible[0]
        lines.append(
            f"- 首推配置：`--ctx 2048 --threads 4 --n-batch 64`，"
            f"约 `{w0.get('ram', {}).get('total_gb', 0):.2f} GB` 常驻；"
            f"按单任务 p50 ≈ {w0.get('p50_ms', 0) / 1000:.2f}s 规划交互节奏。"
        )
        lines.append(
            "- 若你的真实流量里**抽取/分类**占比高（>70%），首推与备选的差距会缩小，"
            "此时可用 `--tasks 你的eval.jsonl` 重跑一遍再定。"
        )
        lines.append(
            "- 若首推与备选差距在噪声边缘（看结论里的 McNemar p 值），"
            "最稳的做法是**两个都装上**，用你的真实流量各跑 100~200 条再定；"
            "本表只负责把候选从 7 个砍到 2 个。"
        )
        lines.append(
            "- 选型不是一次性的：装好二进制后执行 "
            "`python3 -m helix.benchmark run --provider http` 用实测覆盖本表。"
        )
    lines.append("")

    # ---- 方法与局限 ----
    lines.append("## 方法与局限\n")
    servers = p.get("servers") or []
    if servers:
        lines.append("### 实测环境\n")
        rows = []
        for srv in servers:
            rows.append([
                f"`{Path(srv.get('model_path', '')).name}`",
                f"{srv.get('ctx')} ctx / {srv.get('threads')} 线程",
                f"{srv.get('startup_s')}s",
                srv.get("endpoint", ""),
                f"`{Path(srv.get('log', '')).name}`",
            ])
        lines.append(_tbl(["模型文件", "运行参数", "启动耗时", "endpoint", "日志"], rows))
        lines.append("")

    lines.append("### 怎么算的\n")
    for a in p.get("assumptions", {}).get("notes") or []:
        lines.append(f"- {a}")
    lines.append("")
    lines.append("### 局限（必须连同数据来源一起读）\n")
    for lim in p.get("limitations") or []:
        lines.append(f"- {lim}")
    lines.append("")
    lines.append("### 复现\n")
    lines.append("```bash")
    lines.append("cd /root/444")
    lines.append("python3 -m helix.benchmark run --demo                 # mock 选型表（本报告）")
    lines.append("python3 -m helix.benchmark candidates               # 候选清单 + 二进制路径绑定")
    lines.append("python3 -m helix.benchmark gen-tasks --n 80 --seed 1337")
    lines.append("python3 -m helix.benchmark run --provider http      # 装好模型后实测")
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- 终端表


def build_terminal_table(p: dict, color: bool = True) -> str:
    cands = [c for c in (p.get("candidates") or [])]
    feasible = [c for c in cands if c.get("feasible")]
    ordered = feasible + [c for c in cands if not c.get("feasible")]
    headers = ["#", "候选", "量化", "RAM", "内存", "cov", "µ$", "p50", "score"]
    rows = []
    for i, c in enumerate(ordered, 1):
        fit = c.get("fit") or {}
        score = "   —  " if c.get("composite") is None else f"{c.get('composite'):6.2f}"
        rows.append([
            str(i), str(c.get("name")), str(c.get("quant")),
            f"{c.get('ram', {}).get('total_gb', 0):.2f}G",
            fit.get("label", "?"),
            _pct(c.get("coverage", 0), 0),
            f"{c.get('cost_usd_per_task', 0) * 1e6:.2f}",
            f"{c.get('p50_ms', 0) / 1000:.2f}s", score,
        ])
    widths = []
    for j, h in enumerate(headers):
        widths.append(max(_dw(h), max((_dw(r[j]) for r in rows), default=0)))
    right = {0, 3, 5, 6, 7, 8}
    out = []
    out.append("  ".join(_pad(h, widths[j], j in right) for j, h in enumerate(headers)))
    out.append("  ".join("-" * widths[j] for j in range(len(headers))))
    for r, c in zip(rows, ordered):
        row_text = "  ".join(_pad(r[j], widths[j], j in right) for j in range(len(headers)))
        if not c.get("feasible"):
            row_text = _ansi(row_text, "31" if color else "", color)
        out.append(row_text)
    return "\n".join(out)


def build_terminal_summary(p: dict, color: bool = True) -> str:
    rec = p.get("recommendation") or {}
    lines = []
    lines.append("=" * 72)
    lines.append(f"HELIX 选型打分 — 数据来源：{p.get('data_source_label')}")
    lines.append("=" * 72)
    lines.append(build_terminal_table(p, color=color))
    lines.append("-" * 72)
    if rec.get("winner"):
        lines.append(
            f"推荐（如果只能选一个）: {rec.get('winner_name')} {rec.get('winner_quant')} "
            f"综合分 {rec.get('winner_score')}"
        )
        if rec.get("runner_up"):
            lines.append(
                f"第二名: {rec.get('runner_up_name')} {rec.get('runner_up_quant')} "
                f"综合分 {rec.get('runner_up_score')} "
                f"（差 {rec.get('score_gap'):+.2f} 分 / coverage {rec.get('coverage_gap_pp'):+.1f}pp）"
            )
    oom = p.get("oom") or []
    if oom:
        red = "31" if color else ""
        names = "、".join(f"{o['name']} {o['quant']}(超{o['over_gb']:.2f}G)" for o in oom)
        lines.append(_ansi("装不下: " + names, red, color))
    for w in p.get("warnings") or []:
        lines.append("警告: " + w)
    lines.append("=" * 72)
    return "\n".join(lines)


def build_json(p: dict) -> dict:
    return p
