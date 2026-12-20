"""编排：生成/读取评测集 → 逐候选跑 provider → 打分排序 → 写报告。

所有数字都从这一次执行里现算，不读任何缓存结论；mock 与实测走**完全相同**的
打分代码路径，唯一的区别是 provider 与报告顶部的数据来源声明。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from helix.core import REPORTS_DIR, ensure_dirs
from helix.core.config import WORKSPACE

from . import capability as cap
from . import evalset, manifest, providers, report, scoring

BENCH_DIR = Path(__file__).resolve().parent
DEFAULT_TASKS = BENCH_DIR / "tasks" / "eval.jsonl"
DEFAULT_MANIFEST_PATH = BENCH_DIR / "manifests" / "candidates.json"
MIRROR_DIR = WORKSPACE / "data" / "reports"


@dataclass
class RunConfig:
    tasks: str | Path | None = None
    out: str | Path | None = None
    demo: bool = False
    provider: str = "auto"
    seed: int = 1337
    budget_gb: float | None = None
    n_tasks: int = 80
    refresh: bool = False
    manifest_path: str | Path | None = None
    weights: dict | None = None
    mirror: bool = True
    quiet: bool = False
    # ---- 实测（llama-server）----
    model_paths: list[str] | None = None      # 逐个模型跑：起 server → 跑 → 收 server
    model_params: float | None = None         # 文件名猜不到参数量时手动给
    llama_server: str | None = None           # llama-server 二进制路径
    port: int | None = None                   # 0/None = 自动挑空闲端口
    threads: int = 4
    ctx_size: int = 2048
    startup_timeout: float = 240.0
    warmup: bool = True
    dry_run: bool = False


def _source_text(kind: str, fallback_reason: str) -> tuple[str, str, list[str]]:
    warnings: list[str] = []
    if kind == "http":
        label = "实测（HTTP provider · OpenAI 兼容本地服务）"
        note = (
            "本次结果是 **实测**：延迟为真机 wall-clock（含 HTTP 往返），coverage 为判据通过率。\n"
            "成本列仍是**等效电费建模值**（helix.core.COST_TABLE 把本地单价记为 0），不是账单。"
        )
    else:
        label = "MOCK 模拟（非实测）"
        note = (
            "本次结果是 **MOCK 模拟（非实测）**：候选能力档由 `params_b` 与 `quant` 建模生成，"
            "延迟 / 能耗 / 内存均为模型估计值，评测任务是**合成任务**而非真实流量。\n"
            "它只能回答「在没有真机模型时应该先试哪个」，**不能当作实测结论引用**。\n"
            "候选间比较用**共同随机数**耦合（同一条任务对所有候选共用同一个分位），"
            "因此排序本身可复现；但绝对覆盖率仍有约 ±5.6pp 的任务抽样误差（80 条二项分布）。\n"
            "**延迟校准提醒**：本机真机实测（llama-server，-t 2）只有 **3.76 tok/s 生成 / "
            "7.5 tok/s 预填**（-t 4 为 2.67 tok/s，-t 8 崩到 0.58 tok/s——本机只有 2 个快核），"
            "qwen2.5-1.5b Q4_K_M 跑一次最小结构化抽取实测约 **25.4 秒**；而本 mock 的延迟常数是 "
            "13 tok/s @1.5B Q4。**mock 的 p50/p99 约低估真实延迟 1 个数量级**，"
            "只能用于候选之间的相对排序，不能当作绝对耗时/耗电预算。"
        )
    if fallback_reason:
        warnings.append(fallback_reason)
    return label, note, warnings


def candidate_from_model_path(path: str | Path, cfg: "RunConfig",
                              known: list[dict]) -> dict:
    """把 --model-path 变成一个候选：优先复用清单里已绑定的条目，否则现场构造。

    现场构造时 RAM 用**文件实际大小**（GGUF 权重≈常驻内存），参数量/量化档从
    文件名猜（qwen2.5-1.5b-instruct-Q4_K_M.gguf → 1.5B / Q4_K_M）。
    """
    p = Path(path).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"--model-path 指向的模型不存在: {p}")
    resolved = p.resolve()
    for c in known:
        bp = c.get("binary_path")
        if bp and Path(bp).expanduser().resolve() == resolved:
            c = dict(c)
            c["binary_path"] = str(resolved)
            return c
    size_gb = resolved.stat().st_size / 1e9
    quant = providers.guess_quant_from_name(resolved.name)
    params = float(cfg.model_params) if cfg.model_params else providers.guess_params_from_name(resolved.name)
    name = resolved.stem
    return {
        "id": f"{name}::{quant}",
        "name": name,
        "family": manifest.candidate_family(name),
        "params_b": params,
        "quant": quant,
        "est_ram_gb": round(size_gb, 2),
        "binary_path": str(resolved),
        "model_id": resolved.stem,
        "provider": "http",
        "origin": "adhoc",
        "note": "由 --model-path 现场构造（RAM=文件大小，参数量/量化档从文件名推断）",
    }


def _assumptions(budget_gb: float) -> dict:
    return {
        "runtime_overhead_gb": cap.RUNTIME_OVERHEAD_GB,
        "ok_ratio": cap.OK_RATIO,
        "kv_model": f"{cap.KV_BASE_GB} GB + {cap.KV_PER_B_GB} GB/B × (ctx/2048)",
        "notes": [
            f"能力档：logistic 饱和 `cap(p)=0.94/(1+e^(-1.45(p-1.25)))`，量化折损 = "
            f"基础折损 × 小模型放大（Q4_K_M 基础 5%，1B 放大到 ~7.3%，3B 收到 ~3.8%）；"
            f"家族天赋矩阵（qwen/llama/gemma/smollm × 抽取/分类/改写/推理）是假设值。",
            f"延迟：decode ≈ {cap.BASE_TOK_S:g} tok/s @1.5B Q4_K_M，与 1/(参数量×每权重字节) 成正比；"
            f"prefill = decode 的 {cap.PREFILL_RATIO:g} 倍；固定开销 {cap.FIXED_OVERHEAD_MS:g} ms；"
            f"叠加 ±15% 抖动与 4% 长尾（×1.9，模拟冷启动/降频），p99 因此高于 p50。",
            f"能耗：{cap.POWER_IDLE_W:g} W 空闲 + {cap.POWER_PER_GB_W:g} W/GB 权重流式读取，"
            f"× 延迟；电价假设 {cap.KWH_PRICE_USD} USD/kWh。",
            f"内存：权重取 core 的 est_ram_gb，加运行时 {cap.RUNTIME_OVERHEAD_GB} GB 与 KV cache；"
            f"合计 ≤ 预算的 {int(cap.OK_RATIO * 100)}% 记为「装得下」，≤100% 记为「临界」，否则「装不下」。",
            "综合分：三条指标在**装得下的候选**内 min-max 归一后加权 "
            "coverage 0.5 / 成本 0.3 / 延迟 0.2（可调，报告附敏感性表）。",
            "覆盖率判据：严格可执行——JSON 字段精确比对（金额容差 1e-6）、标签互斥、"
            "关键词 + 字数上限、推理取末位数字。",
        ],
    }


def _limitations(kind: str, n_tasks: int, budget_gb: float, warnings: list[str]) -> list[str]:
    import math

    n = max(1, n_tasks)
    ci = 1.96 * math.sqrt(0.25 / n) * 100      # 最坏情况（p=0.5）的二项 95% 半宽
    lims = [
        ("**数据来源是 MOCK 模拟，不是实测**：能力档、延迟、能耗都来自建模；"
         "真实排序可能不同，必须用 `--provider http` 复跑确认。"
         if kind == "mock" else
         "**延迟是单请求串行实测**，没有测并发、热降频与内存峰值；coverage 的样本量见下条。"),
        "真机实测（llama-server，本机 2 个快核）：-t 2 = 3.76 tok/s 生成 / 7.5 tok/s 预填，"
        "-t 4 = 2.67 tok/s，-t 8 = 0.58 tok/s（线程超订反而崩）；qwen2.5-1.5b Q4_K_M "
        "一次最小结构化抽取约 25.4s。mock 的 13 tok/s 延迟常数明显偏乐观，"
        "**p50/p99 只能做相对比较**；实测请用 `--model-path`（默认 -t 2、测前预热）。",
        f"评测集是 **{n} 条合成任务**，不是线上真实流量采样；覆盖率 95% 置信半宽约 ±{ci:.0f}pp"
        f"（最坏情况 p=0.5），因此 2pp 以内的差别不要当结论。p99 在 {n} 条样本上等价于最大值，置信度低。",
        "成本列是**等效电费代理**（功耗×延迟×电价），不是真实账单；"
        "COST_TABLE 里本地成本是 0，所以这条排序回答的是「电池与时间谁更贵」，不是「美元谁更贵」。",
        "量化折损常数（Q4_K_M 5%、Q8_0 1.2%、Q3_K_M 11%）与家族天赋矩阵是公开经验量级 + 假设，"
        "**没有在本机标定**；它们只影响 mock 模拟，实测模式下自动失效。",
        f"内存预算是 {budget_gb} GB 的静态可用值，未考虑 GPU 后端、mmap 换页、系统压缩内存；"
        "「装得下」的判定偏乐观（按权重+运行时+KV 估算，不是实测 RSS 峰值）。",
        "选型只覆盖 1B~3B 的 CPU 推理档；没有测 7B 级（本机内存不允许），也没有测多模态/embedding 模型。",
    ]
    if kind == "http":
        lims.append("HTTP 模式下所有候选共用同一个 endpoint：若没有为每个候选切换服务端模型，"
                    "各候选实测数字不可比（报告会给出警告）。")
    return lims


def resolve_tasks(cfg: RunConfig, log) -> tuple[list[dict], Path, bool]:
    """确定评测集：显式 --tasks 优先；否则用默认路径，缺失时由 --demo 生成。"""
    path = Path(cfg.tasks) if cfg.tasks else DEFAULT_TASKS
    items = evalset.load_items(path)
    generated = False
    if not items and cfg.tasks and not cfg.demo:
        raise FileNotFoundError(
            f"--tasks 指定的评测集不存在或为空: {path}（加 --demo 可现场生成）")
    if not items:
        # --demo（或默认路径缺失）时现场生成合成评测集，报告里会注明 synthetic
        items = evalset.build_eval_set(n=cfg.n_tasks, seed=cfg.seed)
        evalset.save_items(items, path)
        generated = True
        if not cfg.quiet:
            log(f"[benchmark] 评测集不存在，已生成 {len(items)} 条 → {path}")
    return items, path, generated


def _ranking(results: list[scoring.CandidateResult], aid: str) -> list[dict]:
    """构造三条排序的条目。单位都换算成人能读的量，别输出 1e12 这种数字。"""
    if aid == "coverage":
        ordered = sorted(results, key=lambda r: (-r.coverage, r.ram["total_gb"]))
        val = lambda r: round(r.coverage * 100, 1)                    # noqa: E731
        unit = "%"
        note = lambda r: "" if r.feasible else "⛔ 装不下，不可选"      # noqa: E731
    elif aid == "value_cost":
        ordered = sorted(results, key=lambda r: -r.value_cost)
        val = lambda r: (round(r.coverage / (r.cost_usd * 1e6), 3)     # noqa: E731
                         if r.cost_usd > 0 else 0.0)
        unit = "覆盖/µ$"
        note = lambda r: ("" if not r.feasible else                    # noqa: E731
                          f"花 1 µ$ 换回 {r.coverage / (r.cost_usd * 1e6):.3f} 覆盖率"
                          f"（≈{r.coverage / (r.cost_usd * 1e6) * 100:.0f}pp）")
    else:
        ordered = sorted(results, key=lambda r: -r.value_latency)
        val = lambda r: round(r.value_latency, 3)                      # noqa: E731
        unit = "覆盖/s"
        note = lambda r: ("" if not r.feasible else                    # noqa: E731
                          f"p50 每快 1s，多换回 {r.value_latency:.3f} 覆盖率")
    out = []
    for r in ordered:
        out.append({
            "id": r.id,
            "name": r.candidate.get("name"),
            "quant": r.candidate.get("quant"),
            "value": val(r),
            "unit": unit,
            "feasible": r.feasible,
            "fit_label": r.fit.get("label"),
            "note": note(r),
        })
    return out


def execute(cfg: RunConfig, log=print) -> dict:
    ensure_dirs()
    t_start = time.time()
    budget_gb = cfg.budget_gb if cfg.budget_gb is not None else manifest.device_budget_gb()
    log(f"[benchmark] 内存预算 {budget_gb:.2f} GB | provider={cfg.provider} | demo={cfg.demo}")

    # 1) 评测集
    items, tasks_path, generated = resolve_tasks(cfg, log)

    # 2) 候选 + manifest
    man_path = Path(cfg.manifest_path) if cfg.manifest_path else DEFAULT_MANIFEST_PATH
    candidates, man = manifest.load_candidates(man_path, refresh=cfg.refresh,
                                               budget_gb=budget_gb)
    if not candidates:
        raise RuntimeError("候选清单为空：检查 helix/benchmark/manifests/candidates.json")
    if man.get("device", {}).get("ram_budget_gb") not in (None, budget_gb):
        man.setdefault("device", {})["ram_budget_gb"] = budget_gb

    # 3) provider（--model-path 优先级最高：真机实测）
    server_runs: list[dict] = []
    if cfg.model_paths:
        if cfg.provider == "mock":
            raise RuntimeError("--model-path 与 --provider mock 冲突：实测请去掉 --provider mock")
        kind = "http"
        candidates = [candidate_from_model_path(mp, cfg, candidates) for mp in cfg.model_paths]
        if cfg.dry_run:
            cmds = []
            for c in candidates:
                srv = providers.LlamaServer(
                    c["binary_path"], binary=cfg.llama_server, port=cfg.port,
                    ctx=cfg.ctx_size, threads=cfg.threads,
                    startup_timeout=cfg.startup_timeout)
                cmds.append({"candidate": c["id"], "command": " ".join(srv.command()),
                             "endpoint": srv.base_url})
            log("[benchmark] dry-run：只打印命令，不启动 server")
            for cm in cmds:
                log("  $ " + cm["command"])
            return {"dry_run": True, "commands": cmds,
                    "_paths": {"elapsed_s": round(time.time() - t_start, 2)}}
        label = "实测（llama-server 真机推理）"
        source_note = (
            "本次结果是 **实测**：llama-server 在真机上推理，延迟为 wall-clock（含 HTTP 往返），"
            "coverage 为判据通过率（与 mock 完全相同的判据）。\n"
            "手机上 2.6 GB 内存装不下两个模型，所以**每个候选单独起 server、串行测**；"
            "测前做了 1-token 预热。\n"
            "成本列仍是**等效电费建模值**（COST_TABLE 把本地单价记为 0），不是账单。"
        )
        warnings = []
    else:
        kind, fallback_reason = providers.resolve_provider_kind(cfg.provider, cfg.demo,
                                                                candidates, cfg.seed)
        label, source_note, warnings = _source_text(kind, fallback_reason)
    if kind == "http":
        distinct = {c.get("model_id") or c.get("binary_path") or c.get("name") for c in candidates}
        if len(distinct) < len(candidates):
            warnings.append(
                "HTTP 实测：多个候选共用同一 endpoint / 没有绑定各自的 model_id，"
                "如果服务端只加载了一个模型，各候选的数字实际是同一个模型（不可比）。"
            )
    log(f"[benchmark] 数据来源: {label}")

    # 4) 逐候选跑
    results: list[scoring.CandidateResult] = []
    provider_desc: dict = {}
    for i, c in enumerate(candidates, 1):
        t0 = time.time()
        if cfg.model_paths:
            srv = providers.LlamaServer(
                c["binary_path"], binary=cfg.llama_server, port=cfg.port,
                ctx=cfg.ctx_size, threads=cfg.threads,
                startup_timeout=cfg.startup_timeout,
                log_path=BENCH_DIR / "logs" / f"llama-server-{i}.log")
            try:
                with srv:
                    if cfg.warmup:
                        srv.warmup(c)
                    prov = srv.provider(c)
                    provider_desc = prov.describe()
                    res = scoring.run_candidate(prov, c, items, budget_gb)
            finally:
                server_runs.append(srv.describe())
            res.candidate = {**c, "server": srv.describe()}
        else:
            prov = providers.provider_for(kind, c, seed=cfg.seed)
            if i == 1:
                provider_desc = prov.describe()
            res = scoring.run_candidate(prov, c, items, budget_gb)
        dt = time.time() - t0
        results.append(res)
        if not cfg.quiet:
            log(f"[benchmark] ({i}/{len(candidates)}) {c['name']} {c['quant']}: "
                f"coverage={res.coverage * 100:.1f}% p50={res.p50_ms / 1000:.2f}s "
                f"errors={res.errors} / {dt:.2f}s")
        if not res.feasible:
            warnings.append(
                f"{c['name']} {c['quant']} 的估算内存 {res.ram['total_gb']:.2f} GB 超过"
                f"预算 {budget_gb:.2f} GB，不参与综合推荐。"
            )

    # 5) 排序 + 分析
    weights = dict(cfg.weights or scoring.DEFAULT_WEIGHTS)
    feasible = scoring.apply_rankings(results, weights)
    # 报告里的顺序 = 装得下的按综合分降序，装不下的按 coverage 降序垫底
    oom_results = sorted([r for r in results if not r.feasible], key=lambda r: -r.coverage)
    results = feasible + oom_results
    feasible = [r for r in feasible if r.feasible] or feasible
    rankings = {aid: _ranking(results, aid) for aid in ("coverage", "value_cost", "value_latency")}
    rankings["weights"] = weights
    rankings["budget_gb"] = budget_gb
    rec = scoring.build_recommendation(results, rankings, feasible)
    oom = scoring.oom_table(results, budget_gb)
    payload = {
        "schema": 1,
        "report": "selection",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "data_source": kind,
        "data_source_label": label,
        "source_note": source_note,
        "provider": provider_desc,
        "seed": cfg.seed,
        "weights": weights,
        "device": {**man.get("device", {}), "ram_budget_gb": budget_gb,
                   "cpu": "8 核 ARM（真机）", "runtime": "proot Ubuntu 24.04"},
        "dataset": {**evalset.dataset_summary(items), "path": str(tasks_path),
                    "generated": generated, "synthetic": True},
        "n_candidates": len(results),
        "n_feasible": len(feasible),
        "candidates": [r.to_public_dict() for r in results],
        "rankings": rankings,
        "recommendation": rec,
        "quant_loss": scoring.quant_loss_table(results),
        "marginal": scoring.marginal_table(results),
        "dominated": scoring.dominated_candidates(results),
        "oom": oom,
        "sensitivity": scoring.sensitivity(results),
        "warnings": warnings,
        "servers": server_runs,
        "assumptions": _assumptions(budget_gb),
        "limitations": _limitations(kind, len(items), budget_gb, warnings),
    }

    # 6) 落盘（canonical: helix.data.reports；镜像: <workspace>/data/reports）
    out_dir = Path(cfg.out) if cfg.out else REPORTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    md = report.build_markdown(payload)
    md_path = out_dir / "selection.md"
    json_path = out_dir / "selection.json"
    md_path.write_text(md, encoding="utf-8")
    report_json = report.build_json(payload)
    import json as _json
    json_path.write_text(_json.dumps(report_json, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")

    mirrors: list[str] = []
    if cfg.mirror:
        try:
            target = MIRROR_DIR.resolve()
            if target != out_dir.resolve():
                target.mkdir(parents=True, exist_ok=True)
                (target / "selection.md").write_text(md, encoding="utf-8")
                (target / "selection.json").write_text(
                    _json.dumps(report_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                mirrors = [str(target / "selection.md"), str(target / "selection.json")]
        except OSError as e:      # 镜像只是为了兼容验收路径，失败不影响主产物
            warnings.append(f"镜像写入 {MIRROR_DIR} 失败：{e}")

    payload["_paths"] = {
        "report_md": str(md_path),
        "report_json": str(json_path),
        "mirrors": mirrors,
        "tasks": str(tasks_path),
        "manifest": str(man_path),
        "elapsed_s": round(time.time() - t_start, 2),
    }
    return payload
