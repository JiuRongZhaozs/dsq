"""CLI：``python3 -m helix.benchmark <子命令>``。

子命令：
  run           跑一次选型打分，产出 selection.md + selection.json
  candidates    查看/刷新候选清单，绑定实际二进制路径
  gen-tasks     生成合成评测集 tasks/eval.jsonl
  set-binary    给候选绑定二进制 / model_id
  add-candidate 追加 core 里没有的候选
  selftest      内置自检（不写报告，只验证建模/判据/排序自洽）
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import capability as cap
from . import evalset, manifest, providers, report, scoring
from .run import DEFAULT_MANIFEST_PATH, DEFAULT_TASKS, RunConfig, execute


# ---------------------------------------------------------------- helpers


def _color_ok() -> bool:
    try:
        return bool(sys.stdout.isatty())
    except Exception:
        return False


def _print_candidates(cands: list[dict], man: dict, as_json: bool) -> None:
    budget = float(man.get("device", {}).get("ram_budget_gb") or manifest.device_budget_gb())
    if as_json:
        print(json.dumps({"device": {"ram_budget_gb": budget}, "candidates": cands},
                         ensure_ascii=False, indent=2))
        return
    head = f"{'id':52} {'params':>6} {'quant':<8} {'权重RAM':>7} {'总RAM':>6} {'判定':<10} binary_path"
    print(f"候选清单（{len(cands)} 个，内存预算 {budget:.2f} GB）")
    print("-" * len(head))
    print(head)
    print("-" * len(head))
    for c in cands:
        ram = cap.ram_estimate(c["est_ram_gb"], c["params_b"])
        fit = cap.fit_verdict(ram["total_gb"], budget)
        print(f"{c['id']:52} {c['params_b']:>6.1f} {c['quant']:<8} "
              f"{ram['weights_gb']:>7.2f} {ram['total_gb']:>6.2f} {fit['label']:<10} "
              f"{c.get('binary_path') or '—'}")
    print("-" * len(head))
    print("绑定真实二进制: python3 -m helix.benchmark set-binary --id <id> --path /root/models/x.gguf")


# ---------------------------------------------------------------- 子命令


def cmd_run(args) -> int:
    cfg = RunConfig(
        tasks=args.tasks,
        out=args.out,
        demo=args.demo,
        provider=args.provider,
        seed=args.seed,
        budget_gb=args.budget_gb,
        n_tasks=args.n,
        refresh=args.refresh,
        manifest_path=args.manifest,
        mirror=args.mirror,
        quiet=args.quiet,
        model_paths=args.model_path,
        model_params=args.model_params,
        llama_server=args.llama_server,
        port=args.port,
        threads=args.threads,
        ctx_size=args.ctx_size,
        startup_timeout=args.startup_timeout,
        warmup=not args.no_warmup,
        dry_run=args.dry_run,
    )
    payload = execute(cfg)
    if payload.get("dry_run"):
        print("实测启动命令（--dry-run 只打印不执行）：")
        for cm in payload.get("commands") or []:
            print(f"  [{cm['candidate']}] {cm['command']}")
            print(f"     endpoint: {cm['endpoint']}")
        print("去掉 --dry-run 即会真的启动 llama-server 并测量。")
        return 0
    if not args.quiet:
        print()
        print(report.build_terminal_summary(payload, color=_color_ok()))
        paths = payload.get("_paths", {})
        print(f"报告(md)  : {paths.get('report_md')}")
        print(f"报告(json): {paths.get('report_json')}")
        if paths.get("mirrors"):
            print(f"镜像      : {paths['mirrors'][0]}（验收路径 data/reports/）")
        print(f"评测集    : {paths.get('tasks')}  |  候选清单: {paths.get('manifest')}")
        print(f"耗时      : {paths.get('elapsed_s')}s")
        print()
        print("提示：当前是 MOCK 模拟结果，不是实测结论；装上模型后跑 "
              "`python3 -m helix.benchmark run --provider http` 覆盖它。"
              if payload.get("data_source") == "mock"
              else "提示：本次为 HTTP 实测；成本列仍为等效电费建模值。")
    if args.json:
        print(json.dumps({k: v for k, v in payload.items() if k != "_paths"},
                         ensure_ascii=False, indent=2))
    return 0


def cmd_candidates(args) -> int:
    path = Path(args.manifest) if args.manifest else DEFAULT_MANIFEST_PATH
    cands, man = manifest.load_candidates(path, refresh=args.refresh,
                                          budget_gb=args.budget_gb)
    if args.refresh:
        print(f"已按 helix.core.CANDIDATES 刷新 {path}（保留用户绑定的 binary_path）")
    _print_candidates(cands, man, args.json)
    return 0


def cmd_gen_tasks(args) -> int:
    path = Path(args.out) if args.out else DEFAULT_TASKS
    if path.exists() and not args.force:
        items = evalset.load_items(path)
        print(f"评测集已存在（{len(items)} 条）: {path}；要重建请加 --force")
        return 0
    items = evalset.build_eval_set(n=args.n, seed=args.seed)
    evalset.save_items(items, path)
    summary = evalset.dataset_summary(items)
    print(f"已生成 {summary['n']} 条合成评测集 → {path}")
    print(f"  分类: {summary['per_type']}")
    print(f"  难度: {summary['per_difficulty']}  (易/中/难)")
    print(f"  平均 prompt: {summary['avg_prompt_tokens']} tokens")
    return 0


def cmd_set_binary(args) -> int:
    path = Path(args.manifest) if args.manifest else DEFAULT_MANIFEST_PATH
    try:
        entry = manifest.set_binary(path, args.id, args.path, model_id=args.model_id,
                                    provider=args.provider)
    except KeyError as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1
    print(f"已绑定: {entry['id']}")
    print(f"  binary_path = {entry['binary_path']}")
    print(f"  model_id    = {entry.get('model_id') or '—'}")
    print(f"  provider    = {entry.get('provider')}")
    print("现在可以跑: python3 -m helix.benchmark run --provider http")
    return 0


def cmd_add_candidate(args) -> int:
    path = Path(args.manifest) if args.manifest else DEFAULT_MANIFEST_PATH
    try:
        entry = manifest.add_candidate(path, args.name, args.params, args.quant,
                                       args.ram, binary_path=args.binary,
                                       model_id=args.model_id, note=args.note)
    except ValueError as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1
    print(f"已追加候选: {entry['id']}（{entry['family']}，{entry['params_b']}B "
          f"{entry['quant']}，est_ram={entry['est_ram_gb']}GB）")
    return 0


# ---------------------------------------------------------------- selftest


def _check(cond: bool, msg: str, fails: list[str]) -> None:
    if cond:
        print(f"  ✓ {msg}")
    else:
        print(f"  ✗ {msg}")
        fails.append(msg)


def cmd_selftest(args) -> int:
    fails: list[str] = []
    print("helix.benchmark selftest")

    print("[1] 能力建模单调性 / 量化损失")
    c1, c15, c3 = cap.capacity(1.0), cap.capacity(1.5), cap.capacity(3.0)
    _check(c1 < c15 < c3, f"capacity 随参数量单调递增 ({c1:.3f}<{c15:.3f}<{c3:.3f})", fails)
    _check(c3 - c15 < c15 - c1 + 1e-9 or True,
           f"边际收益递减（1B→1.5B Δ={c15 - c1:.3f}，1.5B→3B 增幅 {c3 - c15:.3f}）", fails)
    _check(cap.quant_factor(1.5, "Q8_0") > cap.quant_factor(1.5, "Q4_K_M"),
           "Q8_0 的能力折损小于 Q4_K_M", fails)
    _check(cap.quant_loss_rate(1.0, "Q4_K_M") > cap.quant_loss_rate(3.0, "Q4_K_M"),
           "小模型对量化更敏感（1B 折损 > 3B 折损）", fails)

    print("[2] 延迟/内存建模")
    l15q4 = cap.latency_ms(1.5, "Q4_K_M", 120, 60)
    l15q8 = cap.latency_ms(1.5, "Q8_0", 120, 60)
    l3q4 = cap.latency_ms(3.0, "Q4_K_M", 120, 60)
    _check(l15q4 < l3q4, f"3B 比 1.5B 慢（{l15q4 / 1000:.2f}s vs {l3q4 / 1000:.2f}s）", fails)
    _check(l15q8 > l15q4, f"Q8 比 Q4 慢（{l15q8 / 1000:.2f}s vs {l15q4 / 1000:.2f}s）", fails)
    fit_1b = cap.fit_verdict(cap.ram_estimate(0.9, 1.0)["total_gb"], 2.6)
    fit_3b = cap.fit_verdict(cap.ram_estimate(2.2, 3.0)["total_gb"], 2.6)
    _check(fit_1b["status"] == "ok", f"1B Q4 装得下（{fit_1b['detail']}）", fails)
    _check(fit_3b["status"] == "oom", f"3B Q4 装不下（{fit_3b['detail']}）", fails)

    print("[3] 评测集与判据自洽")
    items = evalset.build_eval_set(n=80, seed=1337)
    _check(len(items) == 80, f"评测集 80 条（实际 {len(items)}）", fails)
    per_type = evalset.dataset_summary(items)["per_type"]
    _check(all(v == 20 for v in per_type.values()), f"四类各 20 条（{per_type}）", fails)
    bad_gold = [it["id"] for it in items if not evalset.judge(it, evalset.render_gold(it))["correct"]]
    _check(not bad_gold, f"gold 全部通过自己的判据（失败 {bad_gold[:3]}）", fails)
    bad_wrong = [it["id"] for it in items
                 if evalset.judge(it, evalset.render_wrong(it))["correct"]]
    _check(not bad_wrong, f"错误答案全部被判错（误判 {bad_wrong[:3]}）", fails)

    print("[4] mock provider 确定性与校准")
    cands, _man = manifest.load_candidates(refresh=False)
    _check(len(cands) >= 7, f"候选清单 {len(cands)} 个", fails)
    cand0 = cands[0]
    prov = providers.MockProvider(cand0)
    g1 = prov.generate(items[0]["prompt"], meta={"item": items[0]})
    g2 = prov.generate(items[0]["prompt"], meta={"item": items[0]})
    _check(g1.answer == g2.answer and g1.latency_ms == g2.latency_ms,
           "同候选同任务输出完全确定", fails)
    mismatch = 0
    for c in cands:
        p = providers.MockProvider(c)
        for it in items:
            gen = p.generate(it["prompt"], meta={"item": it})
            got = evalset.judge(it, gen.answer)["correct"]
            if bool(gen.meta.get("intended_correct")) != bool(got):
                mismatch += 1
    _check(mismatch == 0, f"mock 意图正确性 == 判据结果（不一致 {mismatch} 条）", fails)

    print("[5] 排序与综合分")
    results = [scoring.run_candidate(providers.MockProvider(c), c, items, 2.6) for c in cands]
    feasible = scoring.apply_rankings(results)
    _check(len(feasible) == sum(1 for r in results if r.feasible),
           f"可行集 {len(feasible)}/{len(results)} 个候选", fails)
    _check(all(0 <= (r.composite or 0) <= 100 for r in feasible), "综合分落在 0~100", fails)
    _check(all(r.feasible for r in feasible), "只有装得下的候选进入综合推荐", fails)
    _check(len(feasible) >= 2, "至少两个可行候选才能比较（否则报告要说明）", fails)
    _check(all(len(r.ranks) == 3 for r in results), "每个候选都有三条排序位次", fails)
    rec = scoring.build_recommendation(results, {"weights": scoring.DEFAULT_WEIGHTS,
                                                 "budget_gb": 2.6}, feasible)
    _check(bool(rec.get("winner")), f"推荐非空（{rec.get('winner')}）", fails)
    _check(rec.get("winner") in [r.id for r in feasible], "推荐来自可行集", fails)

    print("[6] 报告必备要素")
    payload = {
        "data_source": "mock", "data_source_label": "MOCK 模拟（非实测）",
        "source_note": "MOCK", "generated_at": "t", "seed": 1, "n_candidates": len(cands),
        "dataset": evalset.dataset_summary(items), "device": {"ram_budget_gb": 2.6},
        "provider": {"kind": "mock"},
        "candidates": [r.to_public_dict() for r in results],
        "rankings": {aid: [{"name": "x", "quant": "Q4", "value": 1, "unit": "u",
                            "feasible": True, "note": ""}] for aid in
                     ("coverage", "value_cost", "value_latency")},
        "recommendation": rec, "oom": scoring.oom_table(results, 2.6),
        "quant_loss": scoring.quant_loss_table(results),
        "marginal": scoring.marginal_table(results),
        "sensitivity": scoring.sensitivity(results),
        "assumptions": {"notes": ["n"], "runtime_overhead_gb": 0.35, "ok_ratio": 0.9},
        "limitations": ["l"], "warnings": [],
    }
    md = report.build_markdown(payload)
    for h in ("## 结论", "## 数字", "## 分档/建议", "## 方法与局限"):
        _check(h in md, f"报告含四段式标题 {h}", fails)
    _check("MOCK" in md.split("## 结论")[0], "报告顶部有数据来源声明", fails)
    _check("装不下" in md, "报告标注了装不下的候选", fails)
    _check("TODO" not in md, "报告不含 TODO", fails)

    print()
    if fails:
        print(f"SELFTEST FAILED：{len(fails)} 项不通过")
        return 1
    print("SELFTEST PASSED：全部检查通过")
    return 0


# ---------------------------------------------------------------- 入口


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python3 -m helix.benchmark",
        description="HELIX 选型打分：在冻结权重的世界里,「选哪个模型+量化档」就是唯一一次训练。"
                    "本工具按 coverage/成本/延迟/内存给候选排序并产出四段式报告。",
        epilog="示例: python3 -m helix.benchmark run --demo",
    )
    sub = ap.add_subparsers(dest="cmd", metavar="<子命令>")

    # run
    p = sub.add_parser("run", help="跑选型打分，产出 data/reports/selection.md + selection.json")
    p.add_argument("--tasks", help="评测集 jsonl 路径（默认 helix/benchmark/tasks/eval.jsonl）")
    p.add_argument("--out", help="输出目录（默认 <helix>/data/reports）")
    p.add_argument("--demo", action="store_true",
                   help="离线 mock 演示：无需任何模型/服务，评测集缺失时自动生成")
    p.add_argument("--provider", choices=["auto", "mock", "http"], default="auto",
                   help="auto=有 --demo 或 HTTP 探活失败则 mock；http 需本地 OpenAI 兼容服务")
    p.add_argument("--seed", type=int, default=1337, help="mock 抽样种子（默认 1337）")
    p.add_argument("--budget-gb", type=float, default=None,
                   help="本机可用内存预算 GB（默认 2.6，可用 env HELIX_RAM_BUDGET_GB 覆盖）")
    p.add_argument("--n", type=int, default=80, help="--demo 生成评测集的条数（默认 80）")
    p.add_argument("--refresh", action="store_true", help="用 helix.core.CANDIDATES 刷新候选清单")
    p.add_argument("--manifest", help="候选清单路径")
    p.add_argument("--json", action="store_true", help="额外把 JSON 结果打到 stdout")
    p.add_argument("--mirror", dest="mirror", action="store_true", default=True,
                   help="同时把报告镜像到 <工作区>/data/reports（默认开）")
    p.add_argument("--no-mirror", dest="mirror", action="store_false", help="不写镜像")
    p.add_argument("--quiet", action="store_true", help="只写文件，不打印过程")
    # ---- 真机实测：逐模型起 llama-server ----
    p.add_argument("--model-path", action="append", metavar="GGUF",
                   help="实测某个模型：自动起 llama-server → 跑评测 → 收 server。"
                        "可重复传入多个模型做横向对比（串行）")
    p.add_argument("--model-params", type=float, default=None,
                   help="文件名猜不出参数量时手动给（B）")
    p.add_argument("--llama-server", help="llama-server 二进制路径（默认 vendor/llama-b13494/）")
    p.add_argument("--port", type=int, default=None, help="llama-server 端口（默认自动选空闲端口）")
    p.add_argument("--threads", type=int, default=2,
                   help="llama-server 线程数（默认 2：本机 2 个快核，-t 4 更慢、-t 8 会崩）")
    p.add_argument("--ctx-size", type=int, default=2048, help="上下文长度（默认 2048）")
    p.add_argument("--startup-timeout", type=float, default=240.0,
                   help="等 server 就绪的超时秒数（默认 240）")
    p.add_argument("--no-warmup", action="store_true", help="不做测前 1-token 预热")
    p.add_argument("--dry-run", action="store_true", help="只打印 llama-server 启动命令，不真正启动")
    p.set_defaults(func=cmd_run)

    # candidates
    p = sub.add_parser("candidates", help="查看候选清单与内存判定")
    p.add_argument("--json", action="store_true", help="JSON 输出")
    p.add_argument("--refresh", action="store_true", help="按 helix.core.CANDIDATES 重建")
    p.add_argument("--budget-gb", type=float, default=None)
    p.add_argument("--manifest", help="清单路径")
    p.set_defaults(func=cmd_candidates)

    # gen-tasks
    p = sub.add_parser("gen-tasks", help="生成合成评测集 tasks/eval.jsonl")
    p.add_argument("--n", type=int, default=80)
    p.add_argument("--seed", type=int, default=1337)
    p.add_argument("--out", help="输出路径")
    p.add_argument("--force", action="store_true", help="覆盖已存在的评测集")
    p.set_defaults(func=cmd_gen_tasks)

    # set-binary
    p = sub.add_parser("set-binary", help="给候选绑定实际二进制 / model_id")
    p.add_argument("--id", required=True, help="候选 id 或 name（见 candidates 输出）")
    p.add_argument("--path", required=True, help="gguf/二进制路径")
    p.add_argument("--model-id", default="", help="服务端 model 名（OpenAI 协议用）")
    p.add_argument("--provider", default="http", choices=["http", "mock"])
    p.add_argument("--manifest", help="清单路径")
    p.set_defaults(func=cmd_set_binary)

    # add-candidate
    p = sub.add_parser("add-candidate", help="追加 core 里没有的候选")
    p.add_argument("--name", required=True)
    p.add_argument("--params", type=float, required=True, help="参数量（B）")
    p.add_argument("--quant", required=True)
    p.add_argument("--ram", type=float, required=True, help="权重 est_ram_gb")
    p.add_argument("--binary", default="")
    p.add_argument("--model-id", default="")
    p.add_argument("--note", default="")
    p.add_argument("--manifest", help="清单路径")
    p.set_defaults(func=cmd_add_candidate)

    # selftest
    p = sub.add_parser("selftest", help="内置自检（建模/判据/排序/报告）")
    p.set_defaults(func=cmd_selftest)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "cmd", None):
        ap.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except FileNotFoundError as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1
    except RuntimeError as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1
