"""报告渲染：p0.md（CONTRACT 四段式）+ p0.json。

约定：markdown 二级标题固定为
    ## 结论 / ## 数字 / ## 分档/建议 / ## 方法与局限
方便汇总脚本直接切片。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

from helix.core import REPORTS_DIR, WORKSPACE, save_json

REPORT_NAME = "p0.md"
JSON_NAME = "p0.json"
MIRROR_DIR = WORKSPACE / "data" / "reports"

TIER_LABEL = {
    "A": "Plan A（本地化 + 技能结晶）",
    "B": "Plan B（局部本地化 + 本地验证层）",
    "C": "Plan C（只做本地验证器/路由器）",
    "N/A": "无法分档（数据不足）",
}

# markdown 表格只列 n>=此值的簇；更小的碎片簇（多是重试/聚类噪声）只在
# json 里保留明细，避免报告被几十个 n=1 的行淹没。
MIN_TABLE_N = 3


# ---------------------------------------------------------------- 小工具

def _f(x: Any, nd: int = 4) -> str:
    if x is None:
        return "—"
    if isinstance(x, bool):
        return "是" if x else "否"
    return f"{x:.{nd}f}"


def _pct(x: Any, nd: int = 1) -> str:
    if x is None:
        return "—"
    return f"{x * 100:.{nd}f}%"


def _cell(s: Any, limit: int = 64) -> str:
    """表格单元格清洗：去管道符/换行，超长截断。"""
    t = str(s or "").replace("|", "\\|").replace("\n", " ").strip()
    return t[:limit] + ("…" if len(t) > limit else "") if t else "（空）"


def _split_tail(clusters: list[dict]) -> tuple[list[dict], list[dict]]:
    body = [c for c in clusters if c["n"] >= MIN_TABLE_N]
    tail = [c for c in clusters if c["n"] < MIN_TABLE_N]
    return body, tail


def _tail_note(tail: list[dict], what: str = "簇") -> str:
    if not tail:
        return ""
    total = sum(c["n"] for c in tail)
    return (f"> 另有 {len(tail)} 个 n<{MIN_TABLE_N} 的碎片{what}（合计 {total} 条，"
            f"多为重试/聚类噪声或单次任务），不在上表列出，明细见 p0.json。")


def _ratio_str(cost: dict) -> str:
    r = cost.get("ratio") or {}
    if not r:
        return "不可判定（云端成本为 0 或无数据）"
    return f"{_f(r.get('c_L'))} : 1 : {_f(r.get('c_v'))}"


def _tier_of_rho(rho: float | None) -> str:
    if rho is None:
        return "N/A"
    if rho > 0.70:
        return "A"
    if rho >= 0.40:
        return "B"
    return "C"


def _conf_rho(res: dict) -> str:
    sens = res["rho_rep"]["sensitivity"]
    values = [s["rho"] for s in sens if s["rho"] is not None]
    n = res["source"]["n_traces"]
    if not values:
        return "无"
    spread = max(values) - min(values)
    if spread > 0.30:
        return (f"中低：tau 从 {sens[0]['tau']} 到 {sens[-1]['tau']} 时 ρ 在 "
                f"{min(values):.2f}~{max(values):.2f} 之间摆动（跨度 {spread:.2f}）")
    if n < 200:
        return f"中低：n={n} < G0 要求 200，tau 敏感性小但样本不足"
    return "中高：n≥200 且 tau 敏感性可控"


def _conf_hs(res: dict) -> str:
    hs = res["hs"]
    if not hs.get("h_s_available"):
        task_vals = [c["h_s_task"] for c in hs["clusters"] if c["n"] >= 2]
        task_min = min(task_vals, default=None)
        if task_min is None:
            return ("无：输入没有 model 输出，答案侧 H_s 不可判定；"
                    "样本里也无重复簇，任务侧 H_s_task 无从比较")
        return ("无：输入没有 model 输出，答案侧 H_s 不可判定；"
                f"只能参考任务侧 H_s_task（n≥2 的簇最低 {_f(task_min)}）")
    n_train = hs["n_trainable"]
    low = [c for c in hs["clusters"] if c.get("h_s") is not None
           and c["h_s"] < hs["h0"]]
    if not hs["clusters"]:
        return "无"
    if n_train:
        return f"中：{n_train} 个簇同时满足 H_s<{hs['h0']} 且 n≥{hs['n_min']}"
    return (f"中低：{len(low)} 个簇 H_s<{hs['h0']}，但无一达到 n≥{hs['n_min']}；"
            "「值得训练」为空是样本量约束，不是行为不集中")


def _conf_kappa(res: dict) -> str:
    k = res["kappa"]
    if k.get("value") is None:
        return "无：没有可比较的本地/云端答案对"
    return ("中低：代理口径（模板相似 + 数字/标识符实体 Jaccard），"
            f"n={k['n_pairs']}，无法识别语义等价的不同表述")


def _conf_pl(res: dict) -> str:
    p = res["p_L"]
    if p.get("value") is None:
        return "无：没有任何可用标注"
    ws = p.get("weak_share")
    if ws is None:
        return "低"
    if ws > 0.30:
        return f"中低：弱标注占 {ws:.0%}，p_L 依赖模板一致代理，可能被低估"
    return f"中：弱标注占 {ws:.0%}，其余来自显式标注"


def _conf_cost(res: dict) -> str:
    c = res["cost"]
    if c.get("c_A") is None:
        return "无：没有成本数据"
    if not c.get("c_A"):
        return "低：云端成本为 0（日志未记录 token/成本），成本比不可判定"
    bases = c.get("bases", {})
    a_basis = bases.get("c_A", {})
    measured = a_basis.get("measured", 0)
    total = sum(a_basis.values())
    if total == 0:
        return "低：无成本记录"
    return (f"中：云端成本实测 {measured}/{total} 条，其余按 COST_TABLE×token 估算；"
            "本地电费/折旧按 0 处理")


# ---------------------------------------------------------------- 主渲染

def render_markdown(res: dict) -> str:
    src = res["source"]
    cfg = res["config"]
    rho = res["rho_rep"]
    hs = res["hs"]
    kappa = res["kappa"]
    pl = res["p_L"]
    cost = res["cost"]
    tier = res["tier"]
    n = src["n_traces"]
    mode = src["mode"]
    syn = "（**合成 demo 数据**，只验证管线，不代表真实手机负载）" if mode == "synthetic" else ""

    L: list[str] = []
    A = L.append
    A("# HELIX P0 五数报告")
    A("")
    A(f"- 生成时间：`{res['generated_at']}`")
    mock = src.get("n_mock") or 0
    mock_note = (f"，**其中 {mock}/{n} 条来自 mock 适配器（meta.mock=true）**"
                 if mock else "")
    has_out = bool(src.get("has_model_output", True))
    what = "双跑轨迹" if has_out else "任务（纯任务清单，无 model 输出）"
    A(f"- 数据源：`{src['traces_path'] or '(内存)'}`，n={n} 条{what}"
      f"{mode and f'，mode={mode}'}{mock_note}{syn}")
    A(f"- 分档口径：ρ_rep（tau={cfg['tau']}，取前 {cfg['top_k']} 簇）；"
      f"阈值 A>{0.70:.2f} / B {0.40:.2f}~{0.70:.2f} / C<{0.40:.2f}")
    A(f"- 判定结果：**{TIER_LABEL.get(tier['code'], tier['code'])}**")

    # ------------------------------------------------------------ 结论
    A("")
    A("## 结论")
    A("")
    A(f"> {tier['headline']}")
    A("")
    if mode == "synthetic":
        A("> ⚠️ 本次数据由 `demo` 子命令合成（11 个任务族、长尾分布、标注三态混合），"
          "**五个数字只证明管线与口径可用，不能作为机型/方案的决策依据**。")
        A("")
    elif mock:
        A(f"> ⚠️ 本次 n={n} 条轨迹里有 {mock} 条来自 mock 适配器（`meta.mock=true`），"
          "答案/成本/延迟都是合成的，**五数只能验证管线，不能作为机型/模型选型依据**。")
        A("")
    if not has_out and n:
        A("> ℹ️ 本次输入**只有任务文本**（无 model 输出）：只能算 ρ_rep 与任务侧 "
          "H_s_task；p_L / κ / 答案侧 H_s / 成本比 = N/A。"
          "要补齐后四个数，需用 `helix.runner` 对同一批任务做双跑。")
        A("")
    A("| # | 数字 | 值 | 一句话判读 | 置信度 |")
    A("|---|---|---|---|---|")
    A(f"| 1 | ρ_rep（重复度） | {_f(rho['value'])} | 前 {rho['top_k']} 个簇覆盖 "
      f"{_pct(rho['value'])} 的调用，共 {rho['n_clusters']} 个簇 | {_conf_rho(res)} |")
    h_vals = [c["h_s"] for c in hs["clusters"] if c.get("h_s") is not None]
    h_min = min(h_vals, default=None)
    task_vals = [c["h_s_task"] for c in hs["clusters"] if c["n"] >= 2]
    task_min = min(task_vals, default=None)
    if has_out:
        low_n = len([c for c in hs["clusters"] if c.get("h_s") is not None
                     and c["h_s"] < hs["h0"]])
        A(f"| 2 | H_s（目标行为熵） | 最低 {_f(h_min)}；可训 {hs['n_trainable']} 个 | "
          f"H_s<{hs['h0']} 的簇 {low_n} 个，但满足 n≥{hs['n_min']} 的 "
          f"{hs['n_trainable']} 个 | {_conf_hs(res)} |")
        A(f"| 3 | κ（符号压缩保真） | {_f(kappa.get('value'))} | "
          f"门禁 {kappa['gate']} → "
          f"{'通过' if kappa.get('gate_pass') else '不通过（符号信道关闭）'} | "
          f"{_conf_kappa(res)} |")
        A(f"| 4 | p_L（本地成功率） | {_f(pl.get('value'))} | "
          f"有标注 {pl.get('n_labeled', 0)}/{n} 条，弱标注占 "
          f"{_pct(pl.get('weak_share'))} | {_conf_pl(res)} |")
        A(f"| 5 | 成本比 c_L:c_A:c_v | {_ratio_str(cost)} | "
          f"a={_f(cost.get('a'))} vs 阈值 {_f(cost.get('threshold_a'))} → "
          f"投机{'划算' if cost.get('worthwhile') else '不划算/不可判定'} | "
          f"{_conf_cost(res)} |")
    else:
        A(f"| 2 | H_s（目标行为熵） | N/A（缺 model 输出）；任务侧 H_s_task 最低 "
          f"{_f(task_min)} | 只有输入侧数据，无法判断「值不值得训练」 | {_conf_hs(res)} |")
        A("| 3 | κ（符号压缩保真） | N/A（无本地/云端答案对） | "
          "缺数据 ≠ 压缩失真，符号信道暂按关闭处理 | 无 |")
        A(f"| 4 | p_L（本地成功率） | N/A（无标注、无弱标注素材） | "
          f"0/{n} 条有标注，需跑双跑才有 p_L | 无 |")
        A("| 5 | 成本比 c_L:c_A:c_v | N/A（无 token/cost 记录） | "
          "投机是否划算需 c_A 与 a=p_L，两者皆缺 | 无 |")
    A("")
    gates = res["gates"]
    A("**门禁自检（G0）**")
    A("")
    A("| 门禁 | 要求 | 实际 | 结果 |")
    A("|---|---|---|---|")
    A(f"| G0 样本量 | ≥{gates['G0_min_traces']['need']} 条 | {gates['G0_min_traces']['have']} 条 | "
      f"{'✅ 通过' if gates['G0_min_traces']['pass'] else '❌ 未达'} |")
    k_gate = gates["kappa_min"]["pass"]
    k_txt = ("— N/A（无比较对）" if k_gate is None
             else ("✅ 通过" if k_gate else "❌ 关闭符号信道"))
    A(f"| κ 符号信道 | ≥{gates['kappa_min']['need']} | {_f(gates['kappa_min']['have'])} | "
      f"{k_txt} |")
    s_gate = gates["n_min_per_skill"]["pass"]
    s_txt = ("— N/A（缺答案侧数据）" if s_gate is None
             else ("✅ 至少 1 个可训技能" if s_gate else "❌ 暂无技能可训"))
    A(f"| 单技能样本 | n≥{gates['n_min_per_skill']['need']} | "
      f"最大簇 {gates['n_min_per_skill']['max_cluster']} | {s_txt} |")
    if res["warnings"]:
        A("")
        A("**需要注意**")
        A("")
        for w in res["warnings"]:
            A(f"- {w}")

    # ------------------------------------------------------------ 数字
    A("")
    A("## 数字")
    A("")
    unit = "轨迹" if has_out else "任务（无 model 输出）"
    A(f"样本量统一说明：n={n} 条{unit}"
      + ("；**未达 G0=200**，所有数字只能看方向。" if n < 200 else "（已达 G0=200 下限）。"))

    # 1 -----------------------------------------------------------
    A("")
    A(f"### 1. ρ_rep = {_f(rho['value'])} —— 任务重复度"
      + ("" if has_out else "（本输入唯一完整可算的数字）"))
    A("")
    A(f"- **数值**：{_f(rho['value'])}（tau={cfg['tau']}，前 {rho['top_k']} 个簇覆盖 "
      f"{rho['covered']}/{rho['n']} 条调用；全库共 {rho['n_clusters']} 个簇）")
    A(f"- **怎么算**：对每条任务文本取 {cfg['n_perm']} 维 MinHash 签名 → "
      f"{cfg['lsh_bands']}×{cfg['lsh_rows']} LSH 分桶得候选对 → 候选对里 Jaccard≥tau 则并查集合并 → "
      f"按簇大小降序取前 {rho['top_k']} 个，簇大小之和 / 总调用数。"
      f"聚类方式本次为 `{rho['pair_mode']}`（{rho['n_candidate_pairs']} 个候选对，"
      f"{rho['n_accepted_pairs']} 个通过阈值）。")
    A(f"- **样本量**：n={rho['n']}，簇数 {rho['n_clusters']}，最大簇 {max(rho['top_sizes'] or [0])}；"
      f"达到 50% 覆盖需要 {rho['clusters_needed_for_50pct']} 个簇，"
      f"70% 覆盖需要 {rho['clusters_needed_for_70pct']} 个簇。")
    A(f"- **置信度/局限**：{_conf_rho(res)}。聚类是文本近似重复（词级 3-shingle），"
      "语义同、措辞不同的任务未必同簇 → 偏向**低估**重复度；并查集传递闭包可能单链合并。")
    A("")
    A("**tau 敏感性表**（这是决定分档的关键敏感性，必须看）")
    A("")
    A("| tau | ρ_rep | 簇数 | 前5簇大小 | LSH 召回估计（仅 lsh 模式有效） | 若按此 tau 分档 |")
    A("|---|---|---|---|---|---|")
    for s in rho["sensitivity"]:
        sizes = ",".join(str(x) for x in s["top_sizes"]) or "—"
        t = _tier_of_rho(s["rho"])
        mark = " ← **采用**" if abs(s["tau"] - cfg["tau"]) < 1e-9 else ""
        A(f"| {s['tau']:.2f}{mark} | {_f(s['rho'])} | {s['n_clusters']} | {sizes} | "
          f"{_f(s['lsh_recall_at_tau'], 3)} | {t}（{TIER_LABEL.get(t, t)}） |")
    A("")
    A(f"> 读法：tau={cfg['tau']} 是首轮默认值。表里若不同 tau 给出不同档位，说明"
      "「重复度」这一结论本身对聚类口径敏感，应取更保守的那一档来排期。")

    # 2 -----------------------------------------------------------
    A("")
    A("")
    A(f"### 2. H_s —— 按簇的目标行为熵（决定「值不值得训练」）")
    A("")
    if has_out:
        A(f"- **数值**：{len(hs['clusters'])} 个簇逐个算 H_s（归一化熵，0=行为完全一致）；"
          f"最低 {_f(h_min)}，`H0={hs['h0']}` 为可训阈值。")
        A(f"- **怎么算**：簇内每条轨迹取云端答案（参考行为）的模板 `template_of`（数字/标点抹成占位符，"
          f"截断 24 字符）→ `normalized_entropy(labels) = H/lg(n)`。"
          f"共 {sum(c['n_from_cloud'] for c in hs['clusters'])} 个标签来自云端答案，"
          f"其余 {sum(c['n_solution'] - c['n_from_cloud'] for c in hs['clusters'])} 个因云端失败退回本地答案。")
        A(f"- **样本量**：各簇 n 见下表；可训判定 = `H_s < {hs['h0']}` **且** `n ≥ {hs['n_min']}`。")
        A(f"- **置信度/局限**：{_conf_hs(res)}。注意 `normalized_entropy` 除以 `lg(n)`，"
          "n 越大的簇 H_s 机械性偏低，所以下表同时给 raw nats 与模板数，两者一起看。")
        A("")
        body, tail = _split_tail(hs["clusters"])
        A("| 簇 | 任务示例（首 22 字） | n | 占比 | H_s | raw H(nats) | 模板数 | 主模板占比 | p_L | 判定 |")
        A("|---|---|---|---|---|---|---|---|---|---|")
        for c in body:
            A(f"| #{c['cluster_id']} | `{_cell(c['example_task'], 22)}` | {c['n']} | "
              f"{_pct(c['share'])} | {_f(c['h_s'], 3)} | {_f(c['h_raw_nats'], 3)} | "
              f"{c['n_templates']} | {_pct(c['top_template_share'])} | {_f(c['p_l'])} | "
              f"{c['verdict']} |")
        note = _tail_note(tail)
        if note:
            A("")
            A(note)
        A("")
        A(f"**值得训练（H_s < {hs['h0']} 且 n ≥ {hs['n_min']}）**："
          + ("" if hs["trainable"]
             else f"（无：没有任何簇同时满足 H_s<{hs['h0']} 且 n≥{hs['n_min']}；"
                  "见下方「低熵但样本不足」与「不值得训练」两栏）"))
        if hs["trainable"]:
            for c in hs["trainable"]:
                A(f"- 簇 #{c['cluster_id']}（n={c['n']}，H_s={_f(c['h_s'], 3)}，"
                  f"主模板占比 {_pct(c['top_template_share'])}）：`{_cell(c['example_task'], 40)}`")
        A("")
        A(f"**低熵但样本不足（H_s < {hs['h0']} 但 n < {hs['n_min']}）—— 下一批要补采的技能候选**："
          + ("" if hs["underpowered"] else "（无）"))
        if hs["underpowered"]:
            A("")
            A("| 簇 | 任务示例 | n | 缺口 | H_s | 主模板 |")
            A("|---|---|---|---|---|---|")
            under_body, under_tail = _split_tail(hs["underpowered"])
            for c in under_body:
                A(f"| #{c['cluster_id']} | `{_cell(c['example_task'], 20)}` | {c['n']} | "
                  f"还差 {c['shortfall_to_n_min']} 条 | {_f(c['h_s'], 3)} | "
                  f"`{_cell(c['top_template'], 40)}` |")
            note = _tail_note(under_tail, "低熵簇")
            if note:
                A("")
                A(note)
        A("")
        A("**不值得训练（H_s ≥ H0）**：" + ("" if hs["not_trainable"] else "（无）"))
        if hs["not_trainable"]:
            A("")
            A("| 簇 | 任务示例 | n | H_s | 模板数 | 判读 |")
            A("|---|---|---|---|---|---|")
            not_body, not_tail = _split_tail(hs["not_trainable"])
            for c in not_body:
                A(f"| #{c['cluster_id']} | `{_cell(c['example_task'], 20)}` | {c['n']} | "
                  f"{_f(c['h_s'], 3)} | {c['n_templates']} | 行为分散，集中训练会退化成背模板 |")
            note = _tail_note(not_tail)
            if note:
                A("")
                A(note)
    else:
        task_txt = (f"最低 {_f(task_min)}（n≥2 的簇）" if task_min is not None
                    else "N/A（样本里没有重复簇，无从比较）")
        A(f"- **数值**：N/A —— 答案侧 H_s 需要 model 输出；本输入只有任务文本，"
          f"无法判定「值不值得训练」。可算的任务侧代理 H_s_task {task_txt}。")
        A(f"- **怎么算**：有双跑日志时取簇内云端答案模板算 `normalized_entropy(labels)`；"
          f"本输入缺答案，改对簇内**任务文本模板**算同口径熵，记为 H_s_task（任务侧代理）。")
        A(f"- **样本量**：n={n} 条任务，{len(hs['clusters'])} 个簇；"
          f"可训判定（H_s<{hs['h0']} 且 n≥{hs['n_min']}）无法执行。")
        A(f"- **置信度/局限**：{_conf_hs(res)}。H_s_task 只说明「同一簇里任务说法是否集中」，"
          "不代表答案是否集中：说法集中但答案可能发散。")
        A("")
        body, tail = _split_tail(hs["clusters"])
        small_note = ""
        if not body and hs["clusters"]:
            body = hs["clusters"][:10]
            small_note = (f"> 所有簇都 <{MIN_TABLE_N} 条（长尾任务，无重复），"
                          "下表按簇大小列出前 10 个供核对。")
        A("| 簇 | 任务示例（首 22 字） | n | 占比 | H_s_task | 任务模板数 | 主任务模板占比 | 判定 |")
        A("|---|---|---|---|---|---|---|---|")
        for c in body:
            A(f"| #{c['cluster_id']} | `{_cell(c['example_task'], 22)}` | {c['n']} | "
              f"{_pct(c['share'])} | {_f(c['h_s_task'], 3)} | {c['n_task_templates']} | "
              f"{_pct(c['top_task_template_share'])} | {c['verdict']} |")
        note = _tail_note(tail)
        if small_note:
            A("")
            A(small_note)
        elif note:
            A("")
            A(note)
        A("")
        A(f"**值得训练（H_s < {hs['h0']} 且 n ≥ {hs['n_min']}）**：不可判定 —— "
          "缺答案侧 H_s 与 p_L，无法证明任何技能可训。")
        A("")
        A("**不值得训练**：不可判定 —— 原因同上（缺 model 输出，不是行为发散）。")
        A("")
        A("**任务侧候选（n≥3，按 H_s_task 升序；只表示「输入像同一技能」）**：")
        by_task = sorted([c for c in hs["clusters"] if c["n"] >= MIN_TABLE_N],
                         key=lambda c: c["h_s_task"])[:5]
        if by_task:
            for c in by_task:
                A(f"- 簇 #{c['cluster_id']}（n={c['n']}，H_s_task={_f(c['h_s_task'], 3)}，"
                  f"主任务模板占比 {_pct(c['top_task_template_share'])}）："
                  f"`{_cell(c['example_task'], 40)}`")
        else:
            A("- （无 n≥3 的簇）")

    # 3 -----------------------------------------------------------
    A("")
    A(f"### 3. κ = {_f(kappa.get('value')) if kappa.get('value') is not None else 'N/A'} "
      "—— 符号压缩保真度")
    A("")
    if kappa.get("value") is not None:
        A(f"- **数值**：Cohen κ = {_f(kappa.get('value'))}，原始一致率 "
          f"{_pct(kappa.get('p_observed'))}，机会一致率 {_pct(kappa.get('p_expected'))}；"
          f"门禁 `KAPPA_MIN={kappa['gate']}` → "
          f"{'通过，允许符号信道' if kappa.get('gate_pass') else '**不通过**，按计划关闭符号压缩信道'}。")
        A("- **怎么算**：逐对比较本地答案与云端答案是否「支撑同一决策」的代理："
          f"模板序列相似度（difflib）≥ {kappa['thresholds']['template_sim_min']} "
          f"**且** 关键实体集合 Jaccard ≥ {kappa['thresholds']['entity_jaccard_min']} 记为一致；"
          "实体 = 数字（金额/日期/百分比）+ 标识符（文件名/变量名）。"
          "κ 用模板作为类别做机会校正：κ=(p_o-p_e)/(1-p_e)。")
        A(f"- **样本量**：有效答案对 {kappa['n_pairs']}/{n}，排除 {kappa['n_excluded']} 条"
          "（单侧调用失败或答案为空）。平均模板相似度 "
          f"{_f(kappa.get('mean_template_similarity'))}，平均实体 Jaccard "
          f"{_f(kappa.get('mean_entity_jaccard'))}。")
        A(f"- **置信度/局限**：{_conf_kappa(res)}。它把「压缩丢信息」和「本地模型能力不足」"
          "混在一个数里，只能当作**上限**参考；中文实体无法可靠识别，无数字/标识符的答案"
          "退化为纯模板比较。")
    else:
        A("- **数值**：N/A —— 没有本地/云端答案对；**缺数据 ≠ 压缩失真**，不能当成 κ=0。")
        A("- **怎么算**：κ 需要逐对比较本地答案与云端答案（模板相似 + 实体 Jaccard）；"
          "本输入只有 task.text，没有 model 输出，无从比较。")
        A(f"- **样本量**：0/{n} 条有两侧答案（全部是纯任务）。")
        A(f"- **置信度/局限**：无。无法验证门禁 `KAPPA_MIN={kappa['gate']}`，"
          "符号压缩信道按关闭处理；不要引用任何 κ 数字。")

    # 4 -----------------------------------------------------------
    A("")
    A(f"### 4. p_L = {_f(pl.get('value')) if pl.get('value') is not None else 'N/A'} "
      "—— 本地成功率")
    A("")
    if pl.get("value") is not None:
        A(f"- **数值**：{_f(pl.get('value'))}"
          f"（{pl.get('n_correct', 0)}/{pl.get('n_labeled', 0)} 条标注为正确）")
        A("- **怎么算**：按优先级取标注 —— ① `outcome.local_correct`；"
          "② `outcome.verified_correct`（仅 local_commit 决策）；"
          "③ `outcome.accepted`（仅 local_commit / after_retry 决策）；"
          "④ 弱标注：本地与云端答案模板一致**且**实体 Jaccard ≥ "
          f"{cfg['entity_jaccard_min']}；本地调用失败直接记 0。")
        srcs = pl.get("sources") or {}
        A(f"- **样本量**：有标注 {pl.get('n_labeled', 0)}/{n} 条，未标注 "
          f"{pl.get('n_unlabeled', 0)} 条。标注来源：" +
          "，".join(f"{k}={v}" for k, v in sorted(srcs.items())) + "；"
          f"**弱标注占比 {_pct(pl.get('weak_share'))}**（占全体调用 "
          f"{_pct(pl.get('weak_share_of_all'))}）。")
        A(f"- **置信度/局限**：{_conf_pl(res)}。弱标注会把「语义等价但表述不同」判错，"
          "偏向低估 p_L；反之同模板不同数字会被实体 Jaccard 兜住，但实体抽取只认数字/标识符。")
        if pl.get("by_cluster"):
            A("")
            A("**按簇分层**")
            A("")
            A("| 簇 | n | 有标注 | p_L | 弱标注占比 |")
            A("|---|---|---|---|---|")
            pl_body, pl_tail = _split_tail(pl["by_cluster"])
            for c in pl_body:
                A(f"| #{c['cluster_id']} | {c['n']} | {c['n_labeled']} | "
                  f"{_f(c['p_l'])} | {_pct(c['weak_share'])} |")
            note = _tail_note(pl_tail)
            if note:
                A("")
                A(note)
    else:
        A("- **数值**：N/A —— 没有任何可用标注：既没有 outcome，也没有本地/云端答案可做弱标注。")
        A("- **怎么算**：优先级 local_correct > verified_correct > accepted > "
          "弱标注（模板+实体一致）；本输入只有 task.text，标注入不了口。")
        A(f"- **样本量**：0/{n} 条有标注（全部是纯任务）。")
        A("- **置信度/局限**：无。要得到 p_L，必须让 `helix.runner` 对同一批任务"
          "跑本地与云端两条路径并落 outcome。")

    # 5 -----------------------------------------------------------
    A("")
    A("### 5. 成本比 c_L : c_A : c_v —— 投机是否划算")
    A("")
    if cost.get("c_A"):
        A(f"- **数值**：c_L={_f(cost.get('c_L'), 8)} USD/次，c_A={_f(cost.get('c_A'), 8)}，"
          f"c_v={_f(cost.get('c_v'), 8)}；归一化 **c_L:c_A:c_v = {_ratio_str(cost)}**。"
          f"本地接受率 a={_f(cost.get('a'))}，盈亏阈值 "
          f"a*=(c_L+c_v)/c_A={_f(cost.get('threshold_a'))} → "
          f"**投机{'划算' if cost.get('worthwhile') else '不划算/不可判定'}**。")
        A("- **怎么算**：均摊 = 每条轨迹成本求和/n。成本优先用日志 `cost_usd` 实测，"
          "缺失则按 `COST_TABLE` × tokens 估算（local 单价为 0，电费/折旧不计）。"
          "c_v 默认 0（P0 证书检查是本地确定性代码，无模型调用）。"
          "投机期望成本 = c_L + c_v + (1-a)·c_A，直接云端 = c_A；"
          "由 c_L+c_v+(1-a)c_A < c_A 解出 a > (c_L+c_v)/c_A。")
        A(f"- **样本量**：n={n} 条；成本来源 c_L={cost.get('bases', {}).get('c_L')}，"
          f"c_A={cost.get('bases', {}).get('c_A')}。观测口径（双跑，两条都跑）"
          f"{_f(cost.get('measurement_cost_per_task'), 8)} USD/条；"
          f"部署口径（按 decision 只算实际发生）"
          f"{_f(cost.get('deployed_policy_cost_per_task'), 8)} USD/条。")
        A(f"- **置信度/局限**：{_conf_cost(res)}。a 直接取 p_L，忽略了「本地答对但被误升级」"
          "的概率，所以算出的节省是上限；若本地单价不为 0，见下表敏感性。")
        if cost.get("cost_sensitivity"):
            A("")
            A("**本地单价敏感性**（假设本地边际成本 = 云端单价的 x%）")
            A("")
            A("| 本地价格占云端 | c_L | 阈值 a* | a 是否超过阈值 | 相对直接上云的节省 |")
            A("|---|---|---|---|---|")
            for srow in cost["cost_sensitivity"]:
                A(f"| {_pct(srow['local_price_frac'], 0)} | {_f(srow['c_L'], 8)} | "
                  f"{_f(srow['threshold_a'])} | {'是' if srow['worthwhile'] else '否'} | "
                  f"{_pct(srow['saving_fraction'])} |")
        lat = cost.get("latency") or {}
        A("")
        A(f"**延迟**：本地 {_f(lat.get('local_ms'), 1)} ms，云端 "
          f"{_f(lat.get('cloud_ms'), 1)} ms，本地/云端 = "
          f"{_f(lat.get('local_over_cloud'))}；投机路径期望延迟 "
          f"{_f(lat.get('expected_speculative_ms'), 1)} ms（本地先跑 + 失败才升级）。")
        A("")
        A("> 成本结论的另一面：USD 上「本地写 0、验证写 0」时阈值 a* 恒为 0，"
          "投机在**钱**上几乎必然省；真正的代价是**延迟**和**错误提交风险**，"
          "所以分档建议里把延迟/κ 门禁放在成本之前。")
    else:
        A("- **数值**：N/A —— 输入没有 token/cost 数据，c_L / c_A / c_v 都不可算"
          "（不是免费，是没记录）。")
        A("- **怎么算**：成本从 `cost_usd` 或 `COST_TABLE`×tokens 均摊；"
          "纯任务清单两者都没有，因此连 a > (c_L+c_v)/c_A 的不等式都列不出来。")
        A(f"- **样本量**：0/{n} 条有成本记录。")
        A("- **置信度/局限**：无。投机是否划算需要 c_A 与 a=p_L，二者皆缺，"
          "本报告不对成本下任何结论。")

    # ------------------------------------------------------------ 分档/建议
    A("")
    A("## 分档/建议")
    A("")
    A(f"**{TIER_LABEL.get(tier['code'], tier['code'])}** —— {tier['headline']}")
    A("")
    A(f"- 依据：{tier['reason']}")
    A(f"- 置信度：{tier['confidence']}")
    A("")
    A("**三条具体建议**")
    A("")
    for i, rec in enumerate(tier["recommendations"], 1):
        A(f"{i}. {rec}")
    A("")
    A("**分档稳健性**（换 tau 会不会变档？）")
    A("")
    A("| tau | ρ_rep | 档位 |")
    A("|---|---|---|")
    for s in rho["sensitivity"]:
        t = _tier_of_rho(s["rho"])
        A(f"| {s['tau']:.2f} | {_f(s['rho'])} | {t}：{TIER_LABEL.get(t, t)} |")
    tiers = {_tier_of_rho(s["rho"]) for s in rho["sensitivity"]}
    if len(tiers) > 1:
        order = [t for t in ("A", "B", "C") if t in tiers]
        A("")
        A(f"> ⚠️ 换 tau 会跨越档位（{ ' / '.join(order) }）。当结论对口径敏感时，"
          "按**更保守**的那一档排期，并把 tau 的选取写进产品定义"
          "（同一技能不同参数是否算同一任务）。")

    # ------------------------------------------------------------ 方法与局限
    A("")
    A("## 方法与局限")
    A("")
    A("**方法（可复现，无外部依赖）**")
    A("")
    A("1. 只读 `data/logs/traces.jsonl`（唯一真源），坏行跳过；本模块不写任何第二份统计。")
    A("2. 任务文本 → MinHash 签名（64 维，blake2b 确定性）→ LSH 16×4 候选对 → "
      "Jaccard≥tau 并查集合并 → 簇。")
    A("3. 簇内云端答案 → `template_of` → `normalized_entropy` 得 H_s；"
      f"`H_s<{hs['h0']} 且 n≥{hs['n_min']}` 进「值得训练」栏。")
    A(f"4. 本地/云端答案 → 模板相似度 + 实体 Jaccard → 一致判定 → Cohen κ（门禁 {kappa['gate']}）。")
    A("5. 标注优先级 local_correct > verified_correct > accepted > 弱标注；"
      "按簇与整体分别汇总 p_L。")
    A("6. 成本由 `cost_usd` 或 `COST_TABLE`×tokens 计算；"
      "均摊后判 a > (c_L+c_v)/c_A。")
    A("7. ρ_rep 在 tau∈{0.6,0.7,0.8,0.9} 上重复聚类，输出敏感性表。")
    A("")
    A("**局限（按重要度排序）**")
    A("")
    for i, lim in enumerate(res["limitations"], 1):
        A(f"{i}. {lim}")
    A("")
    A("**复现**")
    A("")
    A("```bash")
    A("cd /root/444")
    A("python3 -m helix.analyze demo                # 无日志时自造 200 条合成轨迹跑完整流程")
    A("python3 -m helix.analyze report              # 读 data/logs/traces.jsonl 出报告")
    A("python3 -m helix.analyze report --traces <path> --out <dir>")
    A("```")
    A("")
    A(f"机器可读版本：`{JSON_NAME}`（同目录）。")
    A("")
    return "\n".join(L)


# ---------------------------------------------------------------- 落盘

def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def write_reports(res: dict, out_dir: str | Path = REPORTS_DIR,
                  mirror: bool = True) -> list[Path]:
    """写 p0.md + p0.json；默认在主数据目录与 workspace/data/reports 各写一份。

    主数据目录由 helix.core.config 决定（helix/data/reports），镜像目录是
    workspace 根的 data/reports —— 两者内容完全一致，方便按任一路径验收。
    """
    out = Path(out_dir)
    dirs = [out]
    if mirror and out.resolve() != MIRROR_DIR.resolve():
        dirs.append(MIRROR_DIR)
    md = render_markdown(res)
    written: list[Path] = []
    for d in dirs:
        _write_text(d / REPORT_NAME, md)
        save_json(d / JSON_NAME, res)
        written.extend([d / REPORT_NAME, d / JSON_NAME])
    return written
