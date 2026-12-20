#!/usr/bin/env python3
"""实验：**表达力是不是瓶颈？**

背景（P2 现状，见 `helix/docs/P2_RESULT.md`）：
    两个 `decision_list` 工件（`classify.json` 从样例归纳、`classify_knowledge.json`
    凭知识授权）在 262 条未见样本上"一致才提交"：覆盖 38.2%、精确率 95.0%（点估计），
    但 95% 单侧下界只有 90.1%——**没达标**。
    5 个错误几乎全是语用歧义（"请大家确认**是否**参加"判成咨询、
    "这让我怎么接受？"反问式投诉判成咨询）。

假设 H1：**表达力不够**——`decision_list` 只会"子串 any/all/none + 单正则"，
        换成更强的字符串判据（长度闸门 / min_hits / 加权证据 / 多正则）就能继续往上推。

本脚本要做的就是把 H1 当作可被证伪的命题来测：

    三种策略，同一套 5 折切分、同一套评价口径
      A 基线   ：现有两工件 strict 一致（固定工件，不拟合）
      B 扩展   ：单个 `extended_list` 工件，**参数只在训练折上搜**
      C 三方   ：两工件 + 扩展工件，三方 strict 一致
      D 诊断   ：三方 any 一致（允许部分弃权，覆盖率优先，仅作对照）

方法学铁律（脚本里逐条落实，报告里逐条交代）：
  1. **5 折交叉验证**，切分由固定种子决定，可复现；
  2. 扩展工件的**参数（ngram 长度/证据阈值/是否加权…）只在训练折上，
     用训练折内部的 4 折交叉验证挑**，测试折一个样本都不参与选择；
  3. 必须报 **95% 单侧下界**：0 错时 α^(1/n)，否则 Wilson 下界；
     另附 Clopper–Pearson 精确下界做稳健性对照（Wilson 是近似，偏乐观一丝）；
  4. 明确回答"是否达标 ≥95% 下界"；
  5. 提升不显著就直说**表达力不是瓶颈**——脚本只负责把数字摆出来，
     结论由数字决定，不由期望决定。

过拟合是如何被暴露的（不是嘴上说说）：
  * **训练折 vs 测试折**同口径对照：一个能记住训练折、测试折却不涨的工件，
    说明"能表达"但"学不到"，瓶颈在信息量不在表达力；
  * **标签打乱对照**：把 gold 随机置换后重跑整条流水线，精确率应塌到 1/4 附近；
    如果还是很高，说明流程里有泄漏，结论作废；
  * **新增覆盖的精确率**单独统计：整体精确率的小幅波动常常只是"多提交了几条碰巧对"；
  * **McNemar 精确检验**：同一批样本上配对比较覆盖率与正确率，给出 p 值。

用法::

    python3 -m helix.tools.exp_expressivity            # 完整 5 折
    python3 -m helix.tools.exp_expressivity --quiet    # 只打印汇总
"""

from __future__ import annotations

import argparse
import glob
import itertools
import json
import math
import random
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.artifacts import load as load_decision_list  # noqa: E402
from helix.artifacts import normalize  # noqa: E402
from helix.artifacts.ensemble import DeterministicLayer  # noqa: E402
from helix.artifacts.extended import ExtendedList  # noqa: E402
from helix.core import ALPHA, DATA_DIR  # noqa: E402
from helix.metrics.textutil import render_table  # noqa: E402

# ---------------------------------------------------------------------------
# 常量：切分、网格、目标。**全部在跑之前固定**，跑完不改。
# ---------------------------------------------------------------------------
SEED = 20241219          # 切分与标签打乱都用它
K_FOLDS = 5
INNER_FOLDS = 4
TARGET = 0.95            # 精度目标（也是"达标"线）
MIN_INNER_COMMITS = 5    # 训练折内部至少提交这么多条，否则视为退化解不参与择优
MAX_INDUCED_CUES = 32    # 单条规则最多几个关键词（控制单条规则宽度）
MAX_EXCLUDES = 16        # 单条规则最多几个排除词
LOG_ODDS_UNIT = 2.0      # weighted 模式下"一个证据单位"的阈值（见 _weights）

LABELS = ("投诉", "咨询", "表扬", "其他")

RAW_GLOB = "classify_extra*.jsonl"
DATA_DIR_RAW = DATA_DIR / "raw"
ART_DIR = DATA_DIR / "artifacts"


# ---------------------------------------------------------------------------
# 统计工具
# ---------------------------------------------------------------------------
def wilson_lower(ok: int, n: int, alpha: float = ALPHA) -> float | None:
    """单侧 Wilson 下界（z 取单侧 95% 分位 1.6449）。"""
    if n <= 0:
        return None
    z = 1.6448536269514722
    p = ok / n
    denom = 1.0 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(max(0.0, p * (1 - p) / n + z * z / (4 * n * n)))
    return max(0.0, (centre - margin) / denom)


def cp_lower(ok: int, n: int, alpha: float = ALPHA) -> float | None:
    """Clopper–Pearson 单侧精确下界：解 P(X ≥ ok | p) = alpha。"""
    if n <= 0:
        return None
    if ok <= 0:
        return 0.0

    def sf(p: float) -> float:
        # P(X >= ok) —— 对 p 单调递增（p 越大越容易够到 ok 个成功）
        acc = 0.0
        for i in range(0, ok):
            acc += math.comb(n, i) * (p ** i) * ((1 - p) ** (n - i))
        return 1.0 - acc

    # 找 P(X >= ok | p) = alpha 的那个 p：p 比它大时观测到的成功数才「不太稀奇」
    lo, hi = 0.0, 1.0
    for _ in range(90):
        mid = (lo + hi) / 2
        if sf(mid) < alpha:
            lo = mid
        else:
            hi = mid
    return lo


def precision_lower_bound(wrong: int, commit: int, alpha: float = ALPHA) -> float | None:
    """任务口径：0 错 → alpha**(1/n)（精确分布）；否则 Wilson 下界。"""
    if commit <= 0:
        return None
    if wrong == 0:
        return alpha ** (1.0 / commit)
    return wilson_lower(commit - wrong, commit, alpha)


def binom_two_sided(b: int, c: int) -> float:
    """McNemar 精确检验（两双侧）：H0 下 discordant 对半开。"""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2 ** n)
    return min(1.0, 2.0 * tail)


def fisher_veto_p(kept_ok: int, kept_err: int, drop_ok: int, drop_err: int) -> float:
    """单侧 Fisher 精确检验：H1 = 否决（丢掉的那部分）更偏好错误的样本。

    超几何：总 N、错误共 kept_err+drop_err 个、保留 kept 个，
    返回 P(保留下来的错误数 ≤ 观测值)。
    """
    n = kept_ok + kept_err + drop_ok + drop_err
    total_err = kept_err + drop_err
    kept = kept_ok + kept_err
    if n == 0 or kept == 0 or total_err == 0:
        return 1.0
    num = sum(math.comb(total_err, k) * math.comb(n - total_err, kept - k)
              for k in range(0, kept_err + 1))
    return num / math.comb(n, kept)


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------
def load_rows() -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    paths = sorted(glob.glob(str(DATA_DIR_RAW / RAW_GLOB)))
    if not paths:
        raise SystemExit(f"没有找到数据：{DATA_DIR_RAW / RAW_GLOB}")
    for p in paths:
        for line in Path(p).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            rows.append({"text": d["text"], "gold": d["gold"], "src": Path(p).stem})
    return rows


def stratified_folds(pairs: Sequence[tuple[int, str]], k: int, seed: int) -> list[list[int]]:
    """按 gold 分层、种子固定、轮转发牌的 k 折切分。"""
    rng = random.Random(seed)
    by: dict[str, list[int]] = {}
    for idx, gold in pairs:
        by.setdefault(gold, []).append(idx)
    folds: list[list[int]] = [[] for _ in range(k)]
    for lab in sorted(by):
        bucket = sorted(by[lab])
        rng.shuffle(bucket)
        # 每个标签错开起点，避免"同一批文本总落在同一折"
        offset = (sorted(by).index(lab) * 3) % k
        for j, idx in enumerate(bucket):
            folds[(j + offset) % k].append(idx)
    for f in folds:
        f.sort()
    return folds


def complement(idxs: Sequence[int], all_ids: Sequence[int]) -> list[int]:
    drop = set(idxs)
    return [i for i in all_ids if i not in drop]


# ---------------------------------------------------------------------------
# 归纳器：**只看训练折**，产出一个 extended_list 工件（dict）
# ---------------------------------------------------------------------------
_FEATS: dict[tuple[int, int], frozenset[str]] = {}


def _feats(gram: int, idx: int, text: str) -> frozenset[str]:
    key = (gram, idx)
    got = _FEATS.get(key)
    if got is None:
        t = normalize(text)
        if len(t) <= gram:
            got = frozenset([t]) if t else frozenset()
        else:
            got = frozenset(t[i:i + gram] for i in range(len(t) - gram + 1))
        _FEATS[key] = got
    return got


@dataclass(frozen=True)
class Params:
    """归纳器超参。整个集合在代码里固定，是**先验**的搜索空间，不是事后挑的。"""

    gram: int = 3            # 字符 n-gram 长度
    min_count: int = 2       # 一个 n-gram 在训练折至少出现几次才考虑
    min_purity: float = 0.92  # 归属某一标签的最低纯度
    min_hits: int = 1        # any 里至少命中几个（=1 就退化成旧 decision_list 的 any）
    evidence: str = "any"    # any | weighted
    exclusion: bool = False  # 是否附加 none（对立标签的独占证据）
    len_gate: bool = True    # 是否按归一化字符数加长度闸门

    def label(self) -> str:
        return (f"g{self.gram}/c{self.min_count}/p{self.min_purity:.2f}"
                f"/h{self.min_hits}/{self.evidence[0]}/{int(self.exclusion)}{int(self.len_gate)}")


GRID: list[Params] = [
    Params(gram=g, min_count=c, min_purity=p, min_hits=h, evidence=e,
           exclusion=x, len_gate=l)
    for g, c, p, h, e, x, l in itertools.product(
        (2, 3), (2, 3), (0.85, 0.92), (1, 2),
        ("any", "weighted"), (False, True), (False, True))
]


def _weights(cues: list[tuple[str, int, float]]) -> list[tuple[str, float]]:
    """把纯度折成对数证据：w = log(purity/(1-purity))，越高越接近"独占信号"。"""
    out: list[tuple[str, float]] = []
    for gram, _cnt, purity in cues:
        p = min(max(purity, 0.5001), 0.9999)
        w = math.log(p / (1 - p))
        out.append((gram, round(min(w, 8.0), 3)))
    return out


def _len_gate(label_lens: dict[str, list[int]], lab: str, all_lens: list[int]) -> dict[str, int]:
    """只在该标签的长度分布**明显窄于**全局时才开闸门（保守）。"""
    mine = sorted(label_lens[lab])
    glob_ = sorted(all_lens)
    if len(mine) < 20 or len(glob_) < 20:
        return {}
    lo = max(0, mine[int(0.05 * len(mine))] - 4)
    hi = mine[min(len(mine) - 1, int(0.95 * len(mine)))] + 4
    glo = glob_[int(0.05 * len(glob_))]
    ghi = glob_[min(len(glob_) - 1, int(0.95 * len(glob_)))]
    out: dict[str, int] = {}
    if lo > glo + 8:
        out["min_len"] = lo
    if hi < ghi - 8:
        out["max_len"] = hi
    return out


def induce(rows: Sequence[dict[str, str]], train_ids: Sequence[int],
           p: Params) -> dict[str, Any] | None:
    """在 train_ids 这些样本上归纳一个 extended_list 工件。

    只用这些样本的 text/gold；不看任何其它样本。返回 None 表示"学不出任何规则"。
    """
    counts: dict[str, dict[str, int]] = {}
    label_lens: dict[str, list[int]] = {lab: [] for lab in LABELS}
    all_lens: list[int] = []
    for i in train_ids:
        gold = rows[i]["gold"]
        t = normalize(rows[i]["text"])
        all_lens.append(len(t))
        label_lens.setdefault(gold, []).append(len(t))
        for g in _feats(p.gram, i, rows[i]["text"]):
            d = counts.get(g)
            if d is None:
                counts[g] = {gold: 1}
            else:
                d[gold] = d.get(gold, 0) + 1

    cues: dict[str, list[tuple[str, int, float]]] = {lab: [] for lab in LABELS}
    for gram, per_label in counts.items():
        total = sum(per_label.values())
        if total < p.min_count:
            continue
        dom, dom_n = max(per_label.items(), key=lambda kv: (kv[1], kv[0]))
        purity = dom_n / total
        if purity < p.min_purity or dom not in cues:
            continue
        cues[dom].append((gram, dom_n, purity))

    for lab in cues:
        cues[lab].sort(key=lambda x: (-x[2], -x[1], x[0]))
        cues[lab] = cues[lab][:MAX_INDUCED_CUES]

    # 规则顺序：让"证据更硬"的标签先判（纯度高的 cue 决定优先级）
    order = sorted(LABELS, key=lambda lab: (
        -max((c[2] for c in cues[lab]), default=0.0),
        -len(cues[lab]),
        lab,
    ))

    rules: list[dict[str, Any]] = []
    for lab in order:
        mine = cues[lab]
        if len(mine) < p.min_hits:
            continue
        rule: dict[str, Any] = {"id": f"r_{lab}", "label": lab}
        if p.evidence == "weighted":
            w = dict(_weights(mine))
            rule["weighted"] = w
            rule["threshold"] = round(LOG_ODDS_UNIT * p.min_hits, 3)
        else:
            rule["any"] = [g for g, _, _ in mine]
            rule["min_hits"] = p.min_hits
        if p.exclusion:
            mine_set = {g for g, _, _ in mine}
            ex = sorted({g for other in LABELS if other != lab
                         for g, cnt, pur in cues[other]
                         if pur >= 0.999 and cnt >= p.min_count and g not in mine_set})
            if ex:
                rule["none"] = ex[:MAX_EXCLUDES]
        if p.len_gate:
            rule.update(_len_gate(label_lens, lab, all_lens))
        rules.append(rule)

    if not rules:
        return None
    return {
        "kind": "extended_list", "skill": "classify", "labels": list(LABELS),
        "rules": rules, "on_no_match": "abstain",
        "meta": {"induced_from": len(train_ids), "params": p.label()},
    }


def _safe_load(obj: dict[str, Any] | None) -> ExtendedList | None:
    if obj is None:
        return None
    try:
        return ExtendedList.from_dict(obj)
    except Exception as e:  # noqa: BLE001 —— 归纳器产出的工件必须过校验，不过就是 bug
        raise SystemExit(f"归纳器产出了非法工件（{e}）：{json.dumps(obj, ensure_ascii=False)[:400]}")


# ---------------------------------------------------------------------------
# 评价
# ---------------------------------------------------------------------------
@dataclass
class Tally:
    commit: int = 0
    wrong: int = 0

    @property
    def errors(self) -> int:
        return self.wrong

    @property
    def precision(self) -> float | None:
        return (self.commit - self.wrong) / self.commit if self.commit else None

    def __add__(self, other: "Tally") -> "Tally":
        return Tally(self.commit + other.commit, self.wrong + other.wrong)


def tally_extended(art: ExtendedList | None, rows: Sequence[dict[str, str]],
                   ids: Sequence[int]) -> Tally:
    t = Tally()
    if art is None:
        return t
    for i in ids:
        lab, _ = art.run(rows[i]["text"])
        if lab is None:
            continue
        t.commit += 1
        if lab != rows[i]["gold"]:
            t.wrong += 1
    return t


def tally_layer(layer: DeterministicLayer, rows: Sequence[dict[str, str]],
                ids: Sequence[int]) -> Tally:
    t = Tally()
    for i in ids:
        res = layer.resolve(rows[i]["text"])
        if not res.hit:
            continue
        t.commit += 1
        if res.label != rows[i]["gold"]:
            t.wrong += 1
    return t


# ---------------------------------------------------------------------------
# 主实验
# ---------------------------------------------------------------------------
@dataclass
class StrategyResult:
    name: str
    key: str
    total: int = 0
    commit: int = 0
    wrong: int = 0

    @property
    def coverage(self) -> float | None:
        return self.commit / self.total if self.total else None

    @property
    def precision(self) -> float | None:
        return (self.commit - self.wrong) / self.commit if self.commit else None

    def lb(self) -> float | None:
        return precision_lower_bound(self.wrong, self.commit)

    def cp(self) -> float | None:
        return cp_lower(self.commit - self.wrong, self.commit)

    def ok(self) -> bool:
        v = self.lb()
        return v is not None and v >= TARGET


def build_grid_objects():
    dl_induct = load_decision_list(_read_json(ART_DIR / "classify.json"))
    dl_know = load_decision_list(_read_json(ART_DIR / "classify_knowledge.json"))
    return dl_induct, dl_know


def _read_json(p: Path) -> dict[str, Any]:
    return json.loads(p.read_text(encoding="utf-8"))


def select_params(rows: Sequence[dict[str, str]],
                  train_ids: Sequence[int]) -> tuple[Params, dict[str, Any]]:
    """在训练折内部再切 4 折挑参数。测试折不参与。"""
    pairs = [(i, rows[i]["gold"]) for i in train_ids]
    inner = stratified_folds(pairs, INNER_FOLDS, SEED + 1)
    scored: list[tuple[Params, Tally, int]] = []
    for p in GRID:
        agg = Tally()
        rules = 0
        for f in inner:
            tr = complement(f, train_ids)
            art = _safe_load(induce(rows, tr, p))
            agg = agg + tally_extended(art, rows, f)
            rules += len(art.rules) if art else 0
        scored.append((p, agg, rules))

    eligible = [s for s in scored
                if s[1].precision is not None
                and s[1].precision >= TARGET
                and s[1].commit >= MIN_INNER_COMMITS]
    if eligible:
        best = max(eligible, key=lambda s: (s[1].commit, s[1].precision or 0.0, -s[2]))
        note = "达标候选里覆盖最多"
    else:
        best = max(scored, key=lambda s: (s[1].precision or -1.0, s[1].commit, -s[2]))
        note = "没有候选达到训练折精度目标，退化为精度最高者"
    p, agg, _rules = best
    meta = {
        "params": p.label(),
        "params_obj": p,
        "note": note,
        "inner_commit": agg.commit,
        "inner_wrong": agg.wrong,
        "inner_precision": agg.precision,
        "inner_coverage": agg.commit / len(train_ids) if train_ids else None,
        "inner_eligible": len(eligible),
        "n_grid": len(GRID),
    }
    return p, meta


def run_cv(rows: Sequence[dict[str, str]], *, quiet: bool = False) -> dict[str, Any]:
    n = len(rows)
    all_ids = list(range(n))
    folds = stratified_folds([(i, rows[i]["gold"]) for i in all_ids], K_FOLDS, SEED)

    dl_induct, dl_know = build_grid_objects()
    base_layer = DeterministicLayer([dl_induct, dl_know],
                                    names=["classify", "classify_knowledge"], mode="strict")

    strat = {
        "A": StrategyResult("A 基线：两工件 strict 一致", "A", total=n),
        "B": StrategyResult("B 单个 extended 工件", "B", total=n),
        "C": StrategyResult("C 三方 strict 一致", "C", total=n),
        "D": StrategyResult("D 三方 any 一致（诊断）", "D", total=n),
    }
    per_fold: list[dict[str, Any]] = []
    train_side: list[dict[str, Any]] = []      # 训练折同口径（过拟合诊断）
    delta = {"both": 0, "both_wrong": 0, "only_b": 0, "only_b_wrong": 0,
             "only_a": 0, "only_a_wrong": 0}
    mcnemar = {"cov": (0, 0), "acc": (0, 0)}
    layer_agree = {"agree": 0, "agree_wrong": 0}
    veto = {"kept_ok": 0, "kept_err": 0, "drop_ok": 0, "drop_err": 0}

    for fi, test_ids in enumerate(folds):
        train_ids = complement(test_ids, all_ids)
        params, sel = select_params(rows, train_ids)
        art_obj = induce(rows, train_ids, params)
        art = _safe_load(art_obj)
        if art is None:
            raise SystemExit("训练折学不出任何规则，实验无法继续（检查网格与数据）")

        trio = DeterministicLayer([dl_induct, dl_know, art],
                                  names=["classify", "classify_knowledge", "extended"],
                                  mode="strict")
        trio_any = DeterministicLayer([dl_induct, dl_know, art],
                                      names=["classify", "classify_knowledge", "extended"],
                                      mode="any")

        t_a = tally_layer(base_layer, rows, test_ids)
        t_b = tally_extended(art, rows, test_ids)
        t_c = tally_layer(trio, rows, test_ids)
        t_d = tally_layer(trio_any, rows, test_ids)
        t_train = tally_extended(art, rows, train_ids)   # 训练折：只看，不用于选择

        for key, t in (("A", t_a), ("B", t_b), ("C", t_c), ("D", t_d)):
            s = strat[key]
            s.commit += t.commit
            s.wrong += t.wrong

        # 覆盖率/正确率的配对比较（A vs B）
        ca: dict[int, str | None] = {}
        for i in test_ids:
            res = base_layer.resolve(rows[i]["text"])
            if res.hit:
                ca[i] = res.label
        cb: dict[int, str | None] = {}
        for i in test_ids:
            lab, _ = art.run(rows[i]["text"])
            if lab is not None:
                cb[i] = lab

        both = set(ca) & set(cb)
        only_b = set(cb) - set(ca)
        only_a = set(ca) - set(cb)
        for i in both:
            delta["both"] += 1
            if ca[i] != rows[i]["gold"] and cb[i] == rows[i]["gold"]:
                mcnemar["acc"] = (mcnemar["acc"][0] + 1, mcnemar["acc"][1])
            elif ca[i] == rows[i]["gold"] and cb[i] != rows[i]["gold"]:
                mcnemar["acc"] = (mcnemar["acc"][0], mcnemar["acc"][1] + 1)
            if ca[i] != rows[i]["gold"]:
                delta["both_wrong"] += 1
        for i in only_b:
            delta["only_b"] += 1
            if cb[i] != rows[i]["gold"]:
                delta["only_b_wrong"] += 1
        for i in only_a:
            delta["only_a"] += 1
            if ca[i] != rows[i]["gold"]:
                delta["only_a_wrong"] += 1
        mcnemar["cov"] = (mcnemar["cov"][0] + len(only_a), mcnemar["cov"][1] + len(only_b))

        for i in test_ids:
            rr = trio.resolve(rows[i]["text"])
            if rr.hit:
                layer_agree["agree"] += 1
                if rr.label != rows[i]["gold"]:
                    layer_agree["agree_wrong"] += 1
            # C 相对 A 的"否决选择性"：A 提交过的样本里，三方一致留下来的是哪些
            if i in ca:
                ok = ca[i] == rows[i]["gold"]
                if rr.hit:
                    veto["kept_ok" if ok else "kept_err"] += 1
                else:
                    veto["drop_ok" if ok else "drop_err"] += 1

        per_fold.append({
            "fold": fi + 1, "n": len(test_ids),
            "A": t_a, "B": t_b, "C": t_c, "D": t_d,
            "params": params, "sel": sel,
        })
        train_side.append({
            "fold": fi + 1,
            "train_n": len(train_ids),
            "train_commit": t_train.commit, "train_wrong": t_train.wrong,
            "test": t_b,
            "stats": art.stats(),
        })
        if not quiet:
            print(f"  fold {fi + 1}: 选中 {params.label()}  "
                  f"({sel['note']}, 内部覆盖 {sel['inner_commit']}/{len(train_ids)})  "
                  f"测试折 A={t_a.commit - t_a.wrong}/{t_a.commit} "
                  f"B={t_b.commit - t_b.wrong}/{t_b.commit}")

    return {
        "rows": rows, "folds": folds, "strat": strat, "per_fold": per_fold,
        "train_side": train_side, "delta": delta, "mcnemar": mcnemar,
        "agree": layer_agree, "veto": veto, "base_layer": base_layer,
        "last_art": art,
        "dl": (dl_induct, dl_know),
    }


# ---------------------------------------------------------------------------
# 对照实验：标签打乱（泄漏探测）+ 作弊上界（in-sample 上限参考）
# ---------------------------------------------------------------------------
def shuffle_control(rows: Sequence[dict[str, str]], *, seed: int) -> dict[str, Any]:
    golds = [r["gold"] for r in rows]
    rng = random.Random(seed)
    perm = golds[:]
    rng.shuffle(perm)
    fake = [{"text": r["text"], "gold": g} for r, g in zip(rows, perm)]
    n = len(fake)
    all_ids = list(range(n))
    folds = stratified_folds([(i, fake[i]["gold"]) for i in all_ids], K_FOLDS, SEED)
    agg_b = Tally()
    dl_induct, dl_know = build_grid_objects()
    base = DeterministicLayer([dl_induct, dl_know], names=["a", "b"], mode="strict")
    a_commit = a_wrong = 0
    for test_ids in folds:
        train_ids = complement(test_ids, all_ids)
        params, _ = select_params(fake, train_ids)
        art = _safe_load(induce(fake, train_ids, params))
        agg_b = agg_b + tally_extended(art, fake, test_ids)
        t_a = tally_layer(base, fake, test_ids)
        a_commit += t_a.commit
        a_wrong += t_a.wrong
    return {"n": n, "b_commit": agg_b.commit, "b_wrong": agg_b.wrong,
            "a_commit": a_commit, "a_wrong": a_wrong}


def cheat_upper_bound(rows: Sequence[dict[str, str]]) -> dict[str, Any]:
    """在**全量**上挑参数再在**全量**上测——作弊，只用来回答"上限有多高"。"""
    all_ids = list(range(len(rows)))
    params, sel = select_params(rows, all_ids)
    art = _safe_load(induce(rows, all_ids, params))
    t = tally_extended(art, rows, all_ids)
    return {"params": params.label(), "sel": sel, "tally": t, "n": len(rows),
            "stats": art.stats() if art else None}


# ---------------------------------------------------------------------------
# 诊断：错误长什么样？是"表达不出来"还是"文本本身没信息"？
# ---------------------------------------------------------------------------
def _cosine(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / math.sqrt(len(a) * len(b))


def nn_conflict(rows: Sequence[dict[str, str]]) -> dict[str, Any]:
    """最近邻冲突率：外形最像的另一条样本，标签却不同——说明表面形态本身有歧义。"""
    n = len(rows)
    feats = [_feats(3, i, rows[i]["text"]) for i in range(n)]
    same = diff = 0
    similar_diff = 0
    top: list[tuple[float, int]] = []
    for i in range(n):
        best_s, best_j = -1.0, -1
        for j in range(n):
            if i == j:
                continue
            s = _cosine(feats[i], feats[j])
            if s > best_s:
                best_s, best_j = s, j
        top.append((best_s, best_j))
        if rows[best_j]["gold"] == rows[i]["gold"]:
            same += 1
        else:
            diff += 1
            if best_s >= 0.5:
                similar_diff += 1
    return {"n": n, "same": same, "diff": diff, "similar_diff": similar_diff,
            "top": top}


def cue_ambiguity(rows: Sequence[dict[str, str]], cues: Sequence[str]) -> list[dict[str, Any]]:
    """某个"看似决定性"的表面线索，在各标签下各出现多少次。"""
    out = []
    for cue in cues:
        dist = {lab: 0 for lab in LABELS}
        for r in rows:
            if cue in normalize(r["text"]):
                dist[r["gold"]] = dist.get(r["gold"], 0) + 1
        total = sum(dist.values())
        if not total:
            continue
        dom = max(dist.items(), key=lambda kv: (kv[1], kv[0]))
        out.append({"cue": cue, "total": total, "dist": dist,
                    "purity": dom[1] / total, "dom": dom[0]})
    return out


def baseline_errors(rows: Sequence[dict[str, str]],
                    layer: DeterministicLayer) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        res = layer.resolve(r["text"])
        if res.hit and res.label != r["gold"]:
            out.append({"text": r["text"], "gold": r["gold"], "pred": res.label,
                        "reason": res.reason})
    return out


# ---------------------------------------------------------------------------
# E：同一份知识、只把语法换强（min_hits 敏感性）——纯表达力对照，不掺新知识
# ---------------------------------------------------------------------------
def to_extended(dl, k: int) -> ExtendedList:
    """把**现有工件原样改写**成 extended_list，唯一变化是 `any` 要求命中 k 个。

    这是"同一份知识、换更强的语法"的干净对照：关键词表、规则顺序、标签、
    on_no_match 一个字都没改，只把"任意一个命中"换成"至少 k 个同时命中"。
    k=1 时语义与 decision_list 完全等价——这一行同时充当改写保真性自检
    （必须跑出与基线一模一样的 38.2% / 95.0%）。
    """
    rules: list[dict[str, Any]] = []
    for r in dl.rules:
        rule: dict[str, Any] = {"id": r.rid, "label": r.label}
        if r.any_:
            rule["any"] = list(r.any_)
            rule["min_hits"] = min(k, len(r.any_))
        if r.all_:
            rule["all"] = list(r.all_)
        if r.none_:
            rule["none"] = list(r.none_)
        if r.regex:
            rule["regex_any"] = [r.regex]
        if len(rule) <= 2:
            continue
        rules.append(rule)
    return ExtendedList.from_dict({
        "kind": "extended_list", "skill": dl.skill, "labels": list(dl.labels),
        "rules": rules, "on_no_match": dl.on_no_match,
        "meta": {"from": "decision_list", "min_hits": k},
    })


def experiment_min_hits(rows: Sequence[dict[str, str]], folds: Sequence[Sequence[int]],
                        dls: Sequence[Any]) -> dict[str, Any]:
    """k 敏感性表（全量，不挑）+ "k 在训练折上选" 的嵌套版本（无偏）。"""
    all_ids = list(range(len(rows)))
    layers: dict[int, DeterministicLayer] = {}
    for k in (1, 2, 3):
        arts = [to_extended(d, k) for d in dls]
        layers[k] = DeterministicLayer(arts, names=[f"k{k}_classify", f"k{k}_knowledge"],
                                       mode="strict")
    pooled: dict[int, Tally] = {k: tally_layer(layers[k], rows, all_ids) for k in (1, 2, 3)}
    nested = Tally()
    picks: list[int] = []
    for test_ids in folds:
        train_ids = complement(test_ids, all_ids)
        best_k, best_t = 1, None
        for k in (1, 2, 3):
            t = tally_layer(layers[k], rows, train_ids)
            if t.precision is not None and t.precision >= TARGET:
                if best_t is None or t.commit > best_t.commit:
                    best_k, best_t = k, t
        if best_t is None:
            best_k = max((1, 2, 3),
                         key=lambda k: tally_layer(layers[k], rows, train_ids).precision or -1)
        picks.append(best_k)
        nested = nested + tally_layer(layers[best_k], rows, test_ids)
    return {"pooled": pooled, "nested": nested, "picks": picks, "layers": layers}


def bench_latency(rows: Sequence[dict[str, str]], layer: DeterministicLayer,
                  art: ExtendedList, reps: int = 200) -> dict[str, float]:
    """本地执行成本：三策略逐条判定的平均微秒数（确定性层，无模型无网络）。"""
    import time as _time

    texts = [r["text"] for r in rows]
    trio = DeterministicLayer([*layer.artifacts, art], names=["a", "b", "e"], mode="strict")

    def per_call(fn) -> float:
        t0 = _time.perf_counter()
        for _ in range(reps):
            for x in texts:
                fn(x)
        dt = _time.perf_counter() - t0
        return dt / (reps * len(texts)) * 1e6

    return {
        "A": per_call(lambda x: layer.resolve(x)),
        "B": per_call(lambda x: art.run(x)),
        "C": per_call(lambda x: trio.resolve(x)),
    }


# ---------------------------------------------------------------------------
# 打印
# ---------------------------------------------------------------------------
def pct(x: float | None) -> str:
    return "N/A" if x is None else f"{x * 100:.1f}%"


def print_fold_table(res: dict[str, Any]) -> None:
    rows = []
    for f in res["per_fold"]:
        for key in ("A", "B", "C", "D"):
            t: Tally = f[key]
            rows.append([str(f["fold"]), key, str(f["n"]), str(t.commit), str(t.wrong),
                         pct(t.commit / f["n"] if f["n"] else None), pct(t.precision)])
    print(render_table(
        ["折", "策略", "n", "提交", "错", "覆盖率", "精确率"], rows,
        aligns=["right", "left", "right", "right", "right", "right", "right"]))
    print("  策略：A=两工件 strict（基线）  B=单 extended  C=三方 strict  D=三方 any")


def print_summary(res: dict[str, Any]) -> None:
    rows = []
    for key in ("A", "B", "C", "D"):
        s: StrategyResult = res["strat"][key]
        rows.append([key, str(s.commit), str(s.wrong), pct(s.coverage), pct(s.precision),
                     pct(s.lb()), pct(s.cp()),
                     "是" if s.ok() else "否"])
    print(render_table(
        ["策略", "提交", "错", "覆盖率", "精确率", "95%单侧下界", "CP精确下界", "达标≥95%"],
        rows, aligns=["left", "right", "right", "right", "right", "right", "right", "center"]))
    print(f"  下界口径：0 错 → {ALPHA}**(1/n)；否则 Wilson 单侧 95%（z=1.645）；"
          f"达标线 = 下界 ≥ {TARGET:.0%}")


def print_md_summary(res: dict[str, Any]) -> None:
    print("\n<!-- 下面的表由脚本直接输出，可直接粘进 docs -->")
    print("| 策略 | 提交 | 错 | 覆盖率 | 精确率 | 95% 单侧下界 | 达标 ≥95% |")
    print("|---|---:|---:|---:|---:|---:|:--:|")
    names = {"A": "A 基线（两工件 strict）", "B": "B 单 extended 工件",
             "C": "C 三方 strict", "D": "D 三方 any（诊断）"}
    for key in ("A", "B", "C", "D"):
        s: StrategyResult = res["strat"][key]
        print(f"| {names[key]} | {s.commit} | {s.wrong} | {pct(s.coverage)} | "
              f"{pct(s.precision)} | {pct(s.lb())} | {'✅ 是' if s.ok() else '❌ 否'} |")


INVALID_SAMPLES: list[tuple[str, dict[str, Any]]] = [
    ("空/纯空白关键词（空串 in 任何文本都为真）",
     {"rules": [{"label": "投诉", "any": ["  "]}]}),
    ("没有正向锚点（只有 none + 长度闸门）",
     {"rules": [{"label": "投诉", "none": ["a"], "min_len": 3}]}),
    ("min_hits 大于 any 关键词数（永不命中）",
     {"rules": [{"label": "投诉", "any": ["a"], "min_hits": 2}]}),
    ("未知字段（拼错会静默失效）",
     {"rules": [{"label": "投诉", "any": ["a"], "minhit": 2}]}),
    ("正则编译不过",
     {"rules": [{"label": "投诉", "regex_any": ["("]}]}),
    ("疑似灾难性回溯的嵌套量词",
     {"rules": [{"label": "投诉", "regex_any": ["(a+)+b"]}]}),
    ("阈值大于正权重之和（永不命中）",
     {"rules": [{"label": "投诉", "weighted": {"a": 1.0}, "threshold": 5.0}]}),
    ("min_len > max_len",
     {"rules": [{"label": "投诉", "any": ["a"], "min_len": 9, "max_len": 3}]}),
    ("标签不在 labels 里",
     {"labels": ["投诉", "表扬"], "rules": [{"label": "咨询", "any": ["a"]}]}),
    ("空规则数组",
     {"rules": []}),
]


def selfcheck() -> int:
    """把"加载期硬校验"逐条跑一遍：不合法的工件必须被拒绝。"""
    from helix.artifacts import ArtifactInvalid

    ok = 0
    print("加载期硬校验自检：")
    for name, body in INVALID_SAMPLES:
        obj = {"kind": "extended_list", "skill": "classify", "labels": ["投诉", "咨询", "表扬", "其他"],
               **body}
        try:
            ExtendedList.from_dict(obj)
        except ArtifactInvalid as e:
            ok += 1
            print(f"  ✅ 拒绝 {name}：{e}")
        else:
            print(f"  ❌ 竟然接受了 {name}")
    good = {"kind": "extended_list", "skill": "classify", "labels": ["投诉", "咨询"],
            "rules": [{"id": "r1", "label": "投诉", "any": ["退款", "没人管"], "min_hits": 2,
                       "max_len": 200},
                      {"id": "r2", "label": "咨询", "regex_any": ["[?？]\\s*$"],
                       "weighted": {"请问": 1.0, "多久": 1.5}, "threshold": 2.0}]}
    art = ExtendedList.from_dict(good)
    print(f"  ✅ 合法工件可加载：{art.stats()}")
    print(f"样例：{art.run('退款没人管，请问多久到账？')}  {art.run('今天天气不错')}")
    print(f"通过 {ok}/{len(INVALID_SAMPLES)} 条非法用例")
    return 0 if ok == len(INVALID_SAMPLES) else 1


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="表达力 vs 语用歧义：5 折交叉验证")
    ap.add_argument("--quiet", action="store_true", help="只打印汇总表")
    ap.add_argument("--no-controls", action="store_true", help="跳过打乱/作弊对照（省时间）")
    ap.add_argument("--selfcheck", action="store_true", help="只跑加载期硬校验自检")
    args = ap.parse_args(argv)
    if args.selfcheck:
        return selfcheck()

    rows = load_rows()
    print("=" * 78)
    print("实验：表达力是不是瓶颈？（5 折交叉验证，参数只在训练折上搜）")
    print("=" * 78)
    print(f"数据：{len(rows)} 条 {RAW_GLOB}（{sorted({r['src'] for r in rows})}）")
    dist = {lab: sum(1 for r in rows if r["gold"] == lab) for lab in LABELS}
    print(f"标签分布：{dist}")
    print(f"折数：{K_FOLDS}  切分种子：{SEED}  训练折内层折数：{INNER_FOLDS}  "
          f"参数网格：{len(GRID)} 组（代码内固定）")

    print("\n[1] 跑 5 折")
    res = run_cv(rows, quiet=args.quiet)

    print("\n[2] 每折结果")
    print_fold_table(res)

    print("\n[3] 汇总（pooled over 5 folds）与 95% 单侧下界")
    print_summary(res)
    print_md_summary(res)

    a: StrategyResult = res["strat"]["A"]
    b: StrategyResult = res["strat"]["B"]
    c: StrategyResult = res["strat"]["C"]
    d: StrategyResult = res["strat"]["D"]
    delta = res["delta"]
    print("\n[4] 诊断：新增的覆盖率是从哪来的")
    print(render_table(
        ["项", "条数", "说明"], [
            ["A/B 都提交", str(delta["both"]), f"其中 A 错 {delta['both_wrong']} 条"],
            ["只有 A 提交", str(delta["only_a"]), f"其中错 {delta['only_a_wrong']} 条"],
            ["只有 B 提交", str(delta["only_b"]),
             f"其中错 {delta['only_b_wrong']} 条"
             + (f"（精确率 {pct((delta['only_b'] - delta['only_b_wrong']) / delta['only_b'])}）"
                if delta["only_b"] else "")],
        ], aligns=["left", "right", "left"]))
    cov_p = binom_two_sided(*res["mcnemar"]["cov"])
    acc_p = binom_two_sided(*res["mcnemar"]["acc"])
    print(f"  覆盖率配对差（只有A提交 {res['mcnemar']['cov'][0]} vs 只有B提交 "
          f"{res['mcnemar']['cov'][1]}）：McNemar 精确检验 p={cov_p:.4f}")
    print(f"  正确率配对差（A对B错 {res['mcnemar']['acc'][0]} vs A错B对 "
          f"{res['mcnemar']['acc'][1]}）：McNemar 精确检验 p={acc_p:.4f}")

    v = res["veto"]
    kept = v["kept_ok"] + v["kept_err"]
    drop = v["drop_ok"] + v["drop_err"]
    vp = fisher_veto_p(v["kept_ok"], v["kept_err"], v["drop_ok"], v["drop_err"])
    print(f"\n  C 相对 A 的否决选择性（关键：表达力是不是只换了个更保守的阀门）")
    print(f"    A 提交的 {kept + drop} 条里：留下 {kept} 条（错 {v['kept_err']}），"
          f"否决 {drop} 条（错 {v['drop_err']}）")
    print(f"    错误被否决率 {v['drop_err']}/{v['drop_err'] + v['kept_err']}，"
          f"正确被否决率 {v['drop_ok']}/{v['drop_ok'] + v['kept_ok']}")
    print(f"    Fisher 单侧精确检验（否决偏好错误样本）p={vp:.4f}"
          f"{'  → 否决是有信息量的，不是随机变保守' if vp < 0.05 else '  → 无法排除随机变保守'}")

    print("\n[5] 过拟合诊断：训练折 vs 测试折（同一工件、同一口径）")
    tr_rows = []
    for t in res["train_side"]:
        st = t["test"]
        tr_rows.append([str(t["fold"]), str(t["train_n"]),
                        pct(t["train_commit"] / t["train_n"] if t["train_n"] else None),
                        pct((t["train_commit"] - t["train_wrong"]) / t["train_commit"]
                            if t["train_commit"] else None),
                        str(st.commit), pct(st.precision),
                        str(t["stats"]["rules"]), str(t["stats"]["anchors"])])
    print(render_table(
        ["折", "训练n", "训练覆盖", "训练精确", "测试提交", "测试精确", "规则数", "锚点数"],
        tr_rows, aligns=["right", "right", "right", "right", "right", "right", "right", "right"]))

    print("\n[6] 诊断：基线那几条错在什么地方")
    errs = baseline_errors(rows, res["base_layer"])
    for e in errs:
        print(f"  gold={e['gold']} pred={e['pred']}  {e['text']}")
    cues = ["是否", "吗", "？", "怎么", "请问", "谢谢", "退款", "参加", "请"]
    amb = cue_ambiguity(rows, cues)
    print("\n  关键表面线索在 262 条里的真实标签分布（纯度=1.00 才算决定性线索）：")
    print(render_table(
        ["线索", "出现", "投诉", "咨询", "表扬", "其他", "最高纯度"],
        [[a_["cue"], str(a_["total"]), str(a_["dist"]["投诉"]), str(a_["dist"]["咨询"]),
          str(a_["dist"]["表扬"]), str(a_["dist"]["其他"]), f"{a_['purity']:.2f}"]
         for a_ in amb],
        aligns=["left", "right", "right", "right", "right", "right", "right"]))

    nn = nn_conflict(rows)
    print(f"\n[7] 诊断：最近邻（字符 3-gram 余弦）外形冲突率 — "
          f"外形最像的另一条样本标签不同：{nn['diff']}/{nn['n']} "
          f"({nn['diff'] / nn['n']:.1%})，其中相似度≥0.5 的 {nn['similar_diff']} 条")

    print("\n[8] E：同一份知识、只把语法换强（min_hits=k，不掺任何新知识）")
    mh = experiment_min_hits(rows, res["folds"], res["dl"])
    print(render_table(
        ["k", "提交", "错", "覆盖率", "精确率", "95%单侧下界", "达标≥95%"],
        [[str(k), str(t.commit), str(t.wrong), pct(t.commit / len(rows)), pct(t.precision),
          pct(precision_lower_bound(t.wrong, t.commit)),
          "是" if (precision_lower_bound(t.wrong, t.commit) or 0) >= TARGET else "否"]
         for k, t in sorted(mh["pooled"].items())],
        aligns=["right", "right", "right", "right", "right", "right", "center"]))
    base_a: StrategyResult = res["strat"]["A"]
    k1 = mh["pooled"][1]
    if (k1.commit, k1.wrong) != (base_a.commit, base_a.wrong):
        raise SystemExit(
            f"改写保真性自检失败：k=1 的 extended_list 应等价 decision_list，"
            f"实测 {k1.commit}/{k1.wrong} vs {base_a.commit}/{base_a.wrong}")
    print("  ✅ 保真性自检通过：k=1 的 extended_list 与 decision_list 逐条等价")
    nt: Tally = mh["nested"]
    print(f"  k 只在训练折上选（每折选了 {mh['picks']}）：提交 {nt.commit}，错 {nt.wrong}，"
          f"覆盖 {pct(nt.commit / len(rows))}，精确 {pct(nt.precision)}，"
          f"下界 {pct(precision_lower_bound(nt.wrong, nt.commit))} → "
          f"{'达标' if (precision_lower_bound(nt.wrong, nt.commit) or 0) >= TARGET else '未达标'}")
    print("  k=1 必须与 A 完全一致（改写保真性自检）；k>1 后的错题变化：")
    errs_all = baseline_errors(rows, res["base_layer"])
    for e in errs_all:
        marks = []
        for k in (2, 3):
            res_k = mh["layers"][k].resolve(e["text"])
            marks.append("弃权" if not res_k.hit else (f"仍错→{res_k.label}"))
        print(f"    [{e['gold']}] k2={marks[0]:<8} k3={marks[1]:<8} {e['text'][:42]}")

    if not args.no_controls:
        print("\n[9] 对照：把 gold 随机打乱后重跑整条流水线（泄漏探测）")
        sh = shuffle_control(rows, seed=SEED + 7)
        print(f"  打乱后 B：提交 {sh['b_commit']}/{sh['n']}，"
              f"精确率 {pct((sh['b_commit'] - sh['b_wrong']) / sh['b_commit'] if sh['b_commit'] else None)}"
              f"（随机水平 ≈ 25%）")
        print(f"  打乱后 A：提交 {sh['a_commit']}/{sh['n']}，"
              f"精确率 {pct((sh['a_commit'] - sh['a_wrong']) / sh['a_commit'] if sh['a_commit'] else None)}")

        print("\n[10] 作弊上界：参数在**全量**上挑、也在**全量**上测（仅作上限参考，非无偏）")
        ch = cheat_upper_bound(rows)
        t: Tally = ch["tally"]
        print(f"  参数 {ch['params']}：提交 {t.commit}/{ch['n']} ({pct(t.commit / ch['n'])})，"
              f"精确率 {pct(t.precision)}  —— 这就是「表达力全开 + 见过答案」的天花板")
        print(f"  工件自检：{ch['stats']}")

    print("\n[11] 本地执行成本（确定性层，无模型无网络；越接近微秒越好）")
    lat = bench_latency(rows, res["base_layer"], res["last_art"])
    print(f"  平均每条：A（两工件 strict）{lat['A']:.1f} µs，"
          f"B（单 extended）{lat['B']:.1f} µs，C（三方 strict）{lat['C']:.1f} µs")

    print("\n[12] 结论")
    def verdict(s: StrategyResult) -> str:
        return "达标" if s.ok() else "未达标"
    print(f"  A 基线    ：覆盖 {pct(a.coverage)}，精确 {pct(a.precision)}，"
          f"下界 {pct(a.lb())} → {verdict(a)}")
    print(f"  B 单扩展  ：覆盖 {pct(b.coverage)}，精确 {pct(b.precision)}，"
          f"下界 {pct(b.lb())} → {verdict(b)}")
    print(f"  C 三方strict：覆盖 {pct(c.coverage)}，精确 {pct(c.precision)}，"
          f"下界 {pct(c.lb())} → {verdict(c)}")
    print(f"  D 三方any ：覆盖 {pct(d.coverage)}，精确 {pct(d.precision)}，"
          f"下界 {pct(d.lb())} → {verdict(d)}")
    gain = (b.precision or 0) - (a.precision or 0)
    print(f"  精确率变化 B-A = {gain * 100:+.1f}pp；"
          f"错误数 B={b.wrong}/{b.commit} vs A={a.wrong}/{a.commit}")
    print(f"  是否达标（下界≥95%）：A={verdict(a)} B={verdict(b)} C={verdict(c)} D={verdict(d)}")
    print("  注：所有数字来自上面这次真实执行；结论以 [3][5][8][9][10] 为准，不以期望为准。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
