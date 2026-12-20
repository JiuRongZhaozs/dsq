"""评测集：200 条以内、纯标准库生成的「抽取 / 分类 / 改写 / 推理」四类任务。

本文件同时负责三件事，保证 mock 与打分用的是**同一套判据**：

* ``build_eval_set()``   生成确定性的评测集（``--demo`` 时落盘到 tasks/eval.jsonl）
* ``render_gold()``      按 gold 渲染「标准答案」（mock 答对时输出它）
* ``judge()``            判分：与 gold 一致即 coverage=1，否则 0（真实 provider 也走这里）

判据都是**严格可执行**的（JSON 字段比对 / 标签互斥 / 关键词 + 字数 / 末位数字），
不是模糊的「看起来对」，所以 mock 覆盖率可以被独立复算。

数据来源声明：本文件生成的任务是**合成任务**，不是线上真实流量采样。
"""

from __future__ import annotations

import json
import random
import re
from pathlib import Path

from .capability import (
    TYPE_CLASSIFICATION,
    TYPE_EXTRACTION,
    TYPE_KEYS,
    TYPE_REASONING,
    TYPE_REWRITE,
)

# ---------------------------------------------------------------- 难度档
D_EASY = 0.30
D_MED = 0.48
D_HARD = 0.66
DIFFICULTY_PLAN = (D_EASY, D_EASY, D_EASY, D_EASY, D_EASY, D_EASY,   # 6 易
                   D_MED, D_MED, D_MED, D_MED, D_MED, D_MED, D_MED, D_MED,  # 8 中
                   D_HARD, D_HARD, D_HARD, D_HARD, D_HARD, D_HARD)  # 6 难

CLASS_LABELS = ["退款", "物流", "发票", "账户", "其他"]

# ---------------------------------------------------------------- 素材池
EXTRACT_ENTITIES = [
    ("京东", "JD8823", "无线耳机", 199.00, 299.00, 100.00, 4, "昨天"),
    ("天猫", "TB-77120", "羽绒服", 1580.00, 1999.00, 419.00, 1, "3 月 2 日"),
    ("美团", "MT-20240311-5566", "双人套餐", 88.80, 128.00, 39.20, 1, "昨晚"),
    ("小米之家", "XM-9901", "手环", 249.00, 299.00, 50.00, 2, "上周五"),
    ("永辉超市", "YH-3388", "牛奶两箱", 136.90, 158.00, 21.10, 2, "今天上午"),
    ("星巴克", "SB-5567", "拿铁", 36.00, 38.00, 2.00, 3, "周一"),
    ("拼多多", "PDD-4402", "收纳箱", 45.50, 69.90, 24.40, 4, "前天"),
    ("肯德基", "KFC-2210", "全家桶", 120.00, 149.00, 29.00, 1, "周五晚上"),
]

CLASS_MSGS = {
    "退款": [
        "刚买的{物品}不合适，想申请退款，订单 {订单号}。",
        "收到的{物品}有质量问题，我要退货退款，订单 {订单号}。",
        "下错单了，麻烦把订单 {订单号} 的钱退回来。",
    ],
    "物流": [
        "订单 {订单号} 显示已发货 3 天没更新，什么时候能到？",
        "我的快递一直停在分拣中心，订单 {订单号}，能帮催一下吗？",
        "订单 {订单号} 写着已签收，但我没收到，请查一下配送。",
    ],
    "发票": [
        "麻烦给订单 {订单号} 开一张增值税普通发票，抬头写公司。",
        "上次买的{物品}需要开发票，电子发票发我邮箱，订单 {订单号}。",
        "订单 {订单号} 的发票抬头开错了，能作废重开吗？",
    ],
    "账户": [
        "手机号换了，登录不上账号，怎么改绑定？",
        "账号被锁定了，收不到验证码，请帮我解冻，订单 {订单号}。",
        "想注销账号并解绑银行卡，流程是什么？",
    ],
    "其他": [
        "你们 APP 的首页推荐能不能少推点广告？",
        "会员积分规则改了吗？我上周的积分对不上。",
        "能不能增加夜间模式？现在晚上看太刺眼。",
    ],
}
# 难题：一句里同时出现两个主题，gold 是**主诉**（第二个主题是干扰项）。
CLASS_HARD_TEMPLATES = [
    ("退款", "物流", "物流显示已签收但我根本没收到，而且这个{物品}质量太差，我要求退款，订单 {订单号}。"),
    ("物流", "退款", "这个{物品}我先不退了，就想知道订单 {订单号} 到底什么时候送到，已经等一周了。"),
    ("发票", "账户", "订单 {订单号} 的发票麻烦开一下；另外我换了手机号，账户登录不上也顺便看看。"),
    ("账户", "发票", "我账号登录不上，验证码收不到；另外之前订单 {订单号} 的发票也还没开。"),
    ("其他", "退款", "建议你们把退换货流程写清楚一点，这次{物品}我还是要退款，订单 {订单号}。"),
]

REWRITE_RAW = [
    "你们那个{物品}我等了半个月还没到，订单{订单号}，给个说法。",
    "订单{订单号}的钱怎么还没退回来，都一周了，快点处理。",
    "{物品}收到就是坏的，订单{订单号}，你们看着办。",
    "我要改收货地址，订单{订单号}，别发错了，赶紧的。",
]

# ---------------------------------------------------------------- 工具


# 每类任务的**典型生成长度**（token）。mock 用它来算延迟，而不是用判据答案串长度：
# 否则"答错时长答案"会把延迟错算成"模型更慢"，污染候选间的延迟对比。
EXPECTED_OUT_TOKENS = {
    TYPE_EXTRACTION: 20,
    TYPE_CLASSIFICATION: 3,
    TYPE_REWRITE: 34,
    TYPE_REASONING: 5,
}
DEFAULT_OUT_TOKENS = 12


def expected_output_tokens(item: dict) -> int:
    return int(EXPECTED_OUT_TOKENS.get((item or {}).get("type"),
                                       DEFAULT_OUT_TOKENS))


def estimate_tokens(text: str) -> int:
    """粗估 token 数（CJK ≈ 0.9 tok/字，其余 ≈ 1 tok/3.5 字符）。"""
    cjk = 0
    for ch in text:
        o = ord(ch)
        if 0x3400 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF:
            cjk += 1
    other = len(text) - cjk
    return max(1, int(cjk * 0.9 + other / 3.5 + 0.5))


def _strip_ws(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def extract_json_obj(text: str):
    """从答案里抠出 JSON 对象：纯 JSON / ```json 围栏 / 首个平衡花括号片段。

    这是 certs.schema 的「抽取」能力的本地最小实现，避免 benchmark 依赖
    尚未稳定的姊妹模块。
    """
    t = (text or "").strip()
    if not t:
        return None
    try:
        obj = json.loads(t)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", t, re.S | re.I)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    start = t.find("{")
    while start != -1:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(t)):
            ch = t[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    frag = t[start:i + 1]
                    try:
                        obj = json.loads(frag)
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        pass
                    break
        start = t.find("{", start + 1)
    return None


def _num_equal(a, b, tol: float = 1e-6) -> bool:
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


def numbers_in(text: str) -> list[float]:
    return [float(x) for x in _NUM_RE.findall(text or "")]


# ---------------------------------------------------------------- 任务生成


def _mk(item_id: str, task_type: str, difficulty: float, prompt: str,
        gold, **extra) -> dict:
    item = {
        "id": item_id,
        "type": task_type,
        "difficulty": difficulty,
        "prompt": prompt,
        "gold": gold,
    }
    item.update(extra)
    return item


def _gen_extraction(rng: random.Random, n: int) -> list[dict]:
    items = []
    for i in range(n):
        merchant, oid, thing, amount, orig, coupon, qty, when = rng.choice(EXTRACT_ENTITIES)
        diff = DIFFICULTY_PLAN[i % len(DIFFICULTY_PLAN)]
        if diff <= D_EASY:
            msg = f"{when}在{merchant}买了{thing}，订单号 {oid}，实付 {amount:.2f} 元。"
        elif diff <= D_MED:
            msg = (f"{when}在{merchant}下单{thing} {qty} 件，订单号 {oid}，"
                   f"一共支付了 {amount:.2f} 元（含运费），请核对。")
        else:
            msg = (f"{when}在{merchant}买的{thing}，原价 {orig:.2f} 元，用了一张 {coupon:.2f} 元"
                   f"优惠券，实际支付 {amount:.2f} 元，订单号 {oid}。")
        prompt = ("从下面的消息中抽取字段 amount(number 实际支付金额)、merchant(string 商户名)、"
                  "order_id(string 订单号)，只输出一个 JSON 对象，不要解释。\n消息：" + msg)
        gold = {"amount": round(amount, 2), "merchant": merchant, "order_id": oid}
        items.append(_mk(f"ext-{i:03d}", TYPE_EXTRACTION, diff, prompt, gold,
                         meta={"thing": thing, "distract_orig": orig}))
    return items


def _gen_classification(rng: random.Random, n: int) -> list[dict]:
    items = []
    keys = list(CLASS_MSGS.keys())
    for i in range(n):
        diff = DIFFICULTY_PLAN[i % len(DIFFICULTY_PLAN)]
        thing, oid = rng.choice([(e[2], e[1]) for e in EXTRACT_ENTITIES])
        if diff >= D_HARD - 1e-9:
            gold_label, distractor, tpl = CLASS_HARD_TEMPLATES[i % len(CLASS_HARD_TEMPLATES)]
            msg = tpl.format(物品=thing, 订单号=oid)
        else:
            gold_label = keys[i % len(keys)]
            tpl = CLASS_MSGS[gold_label][i % len(CLASS_MSGS[gold_label])]
            msg = tpl.format(物品=thing, 订单号=oid)
        prompt = (f"把下面的客服消息分类到 [{', '.join(CLASS_LABELS)}] 之一，"
                  f"只输出标签本身，不要解释。\n消息：{msg}")
        items.append(_mk(f"cls-{i:03d}", TYPE_CLASSIFICATION, diff, prompt, gold_label,
                         labels=list(CLASS_LABELS), meta={"msg": msg}))
    return items


def _gen_rewrite(rng: random.Random, n: int) -> list[dict]:
    items = []
    for i in range(n):
        diff = DIFFICULTY_PLAN[i % len(DIFFICULTY_PLAN)]
        thing, oid = rng.choice([(e[2], e[1]) for e in EXTRACT_ENTITIES])
        raw = REWRITE_RAW[i % len(REWRITE_RAW)].format(物品=thing, 订单号=oid)
        if diff <= D_EASY:
            must = ["订单", "退款"]
            max_chars = 60
            gold_text = (f"您好，您的订单 {oid} 已收到退款申请，"
                         f"我们会在 3 个工作日内原路退款，请留意到账通知。")
        elif diff <= D_MED:
            must = ["订单", "退款", "3个工作日"]
            max_chars = 55
            gold_text = f"您好，订单 {oid} 的退款已受理，3 个工作日内原路退回，请留意通知。"
        else:
            must = ["订单", "退款", "3个工作日", "查收"]
            max_chars = 50
            gold_text = f"您好，订单{oid}退款已受理，3个工作日内原路退回，请注意查收。"
        prompt = (f"把下面的客服回复改写成礼貌、简洁的正式回复；必须保留这些信息："
                  f"{'、'.join(must)}；总字数不超过 {max_chars} 字。只输出改写后的回复。\n原文：{raw}")
        items.append(_mk(f"rew-{i:03d}", TYPE_REWRITE, diff, prompt,
                         {"text": gold_text}, must_include=must, max_chars=max_chars,
                         meta={"raw": raw}))
    return items


def _gen_reasoning(rng: random.Random, n: int) -> list[dict]:
    items = []
    for i in range(n):
        diff = DIFFICULTY_PLAN[i % len(DIFFICULTY_PLAN)]
        price, qty = rng.choice([(12.5, 4), (8.0, 5), (19.9, 3), (6.5, 8), (25.0, 2), (3.5, 12)])
        if diff <= D_EASY:
            prompt = f"一支笔 {price:g} 元，买 {qty} 支一共多少钱？只输出数字。"
            gold = round(price * qty, 2)
        elif diff <= D_MED:
            coupon = rng.choice([5.0, 8.0, 10.0, 12.0])
            prompt = (f"一件商品 {price:g} 元，买 {qty} 件，使用 {coupon:g} 元优惠券，"
                      f"实际要付多少元？只输出数字。")
            gold = round(price * qty - coupon, 2)
        else:
            ship = rng.choice([6.0, 8.0, 10.0])
            prompt = (f"一件商品 {price:g} 元，买 {qty} 件打 9 折（乘以 0.9），"
                      f"再加 {ship:g} 元运费，一共付多少元？只输出数字。")
            gold = round(price * qty * 0.9 + ship, 2)
        items.append(_mk(f"rsn-{i:03d}", TYPE_REASONING, diff, prompt, gold,
                         meta={"price": price, "qty": qty}))
    return items


def build_eval_set(n: int = 80, seed: int = 1337) -> list[dict]:
    """生成确定性的合成评测集；n 会均分到四类（向下取整）。"""
    per = max(1, n // len(TYPE_KEYS))
    rngs = [random.Random(seed + 7919 * (k + 1)) for k in range(len(TYPE_KEYS))]
    gens = {
        TYPE_EXTRACTION: _gen_extraction,
        TYPE_CLASSIFICATION: _gen_classification,
        TYPE_REWRITE: _gen_rewrite,
        TYPE_REASONING: _gen_reasoning,
    }
    items: list[dict] = []
    for k, t in enumerate(TYPE_KEYS):
        items.extend(gens[t](rngs[k], per))
    for it in items:              # 自检：gold 必须能通过自己的判据
        ok = judge(it, render_gold(it))["correct"]
        if not ok:
            raise AssertionError(f"判据与 gold 不自洽: {it['id']} {judge(it, render_gold(it))}")
    return items


# ---------------------------------------------------------------- 渲染答案


def render_gold(item: dict) -> str:
    t = item.get("type")
    gold = item.get("gold")
    if t == TYPE_EXTRACTION:
        return json.dumps(gold, ensure_ascii=False, separators=(", ", ": "))
    if t == TYPE_CLASSIFICATION:
        return str(gold)
    if t == TYPE_REWRITE:
        return gold["text"]
    if t == TYPE_REASONING:
        return f"{float(gold):g}"
    return str(gold)


def render_wrong(item: dict, rng: random.Random | None = None) -> str:
    """渲染一个「看起来像那么回事」但判据必然不通过的答案。

    覆盖真实小模型的典型错法：抓错字段、选错标签、漏关键信息/超字数、
    算错一步（忘优惠券/加错运费）。
    """
    rng = rng or random.Random(0)
    t = item.get("type")
    gold = item.get("gold")
    if t == TYPE_EXTRACTION:
        variants = []
        # ① 抓了原价（难题的真实干扰项）
        if item.get("meta", {}).get("distract_orig"):
            variants.append(json.dumps(
                {"amount": round(item["meta"]["distract_orig"], 2),
                 "merchant": gold["merchant"], "order_id": gold["order_id"]},
                ensure_ascii=False))
        # ② 商户错
        others = [m for m in ("京东", "天猫", "美团", "小米之家", "永辉超市") if m != gold["merchant"]]
        variants.append(json.dumps(
            {"amount": gold["amount"], "merchant": rng.choice(others),
             "order_id": gold["order_id"]}, ensure_ascii=False))
        # ③ 缺字段 + 散文（JSON 抽不出来）
        variants.append(f"{gold['merchant']}，订单 {gold['order_id']}，金额"
                        f"{gold['amount']:.2f} 元。")
        return rng.choice(variants)
    if t == TYPE_CLASSIFICATION:
        others = [x for x in item.get("labels", CLASS_LABELS) if x != gold]
        return rng.choice(others)
    if t == TYPE_REWRITE:
        must = item.get("must_include") or []
        text = gold["text"]
        variants = []
        if must:   # ① 漏掉一个关键信息（换成同义但不同词的说法；忽略空白匹配）
            drop = rng.choice(must)
            pat = r"\s*".join(re.escape(ch) for ch in drop)
            variants.append(re.sub(pat, "尽快处理", text))
        # ② 啰嗦超字数
        variants.append(text + "另外我们非常重视您的反馈，后续会持续改进服务体验，感谢您的理解与支持。")
        return rng.choice(variants)
    if t == TYPE_REASONING:
        base = float(gold)
        variants = [f"{base + rng.choice([1.0, 10.0, 0.5, -2.0]):g}",
                    f"{base * 2:g}",
                    "算不出来"]
        return rng.choice(variants)
    return "我不确定。"


# ---------------------------------------------------------------- 判分


def judge(item: dict, answer: str) -> dict:
    """严格判据：返回 {"correct": bool, "reason": str}。

    coverage 就是这个函数在评测集上的均值。真实 provider 的答案也走它。
    """
    t = item.get("type")
    gold = item.get("gold")
    ans = (answer or "").strip()
    if not ans:
        return {"correct": False, "reason": "空答案"}
    if t == TYPE_EXTRACTION:
        obj = extract_json_obj(ans)
        if obj is None:
            return {"correct": False, "reason": "答案里没有可解析的 JSON 对象"}
        for key, want in gold.items():
            if key not in obj:
                return {"correct": False, "reason": f"缺字段 {key}"}
            got = obj[key]
            if key == "amount":
                if not _num_equal(got, want):
                    return {"correct": False, "reason": f"amount={got} != {want}"}
            else:
                if _strip_ws(str(got)).lower() != _strip_ws(str(want)).lower():
                    return {"correct": False, "reason": f"{key}={got} != {want}"}
        return {"correct": True, "reason": "JSON 字段全部一致"}
    if t == TYPE_CLASSIFICATION:
        labels = item.get("labels", CLASS_LABELS)
        norm = _strip_ws(ans)
        hit = [lb for lb in labels if lb in norm]
        if not hit:
            return {"correct": False, "reason": "答案不含任何合法标签"}
        if len(hit) > 1:
            return {"correct": False, "reason": f"含多个标签 {hit}，无法判定"}
        if hit[0] != gold:
            return {"correct": False, "reason": f"标签 {hit[0]} != {gold}"}
        return {"correct": True, "reason": "标签一致"}
    if t == TYPE_REWRITE:
        norm = _strip_ws(ans)
        missing = [kw for kw in (item.get("must_include") or []) if _strip_ws(kw) not in norm]
        if missing:
            return {"correct": False, "reason": f"漏关键信息 {missing}"}
        limit = int(item.get("max_chars") or 10 ** 6)
        if len(norm) > limit:
            return {"correct": False, "reason": f"字数 {len(norm)} > {limit}"}
        return {"correct": True, "reason": "关键词齐全且未超字数"}
    if t == TYPE_REASONING:
        nums = numbers_in(ans)
        if not nums:
            return {"correct": False, "reason": "答案里没有数字"}
        if not _num_equal(nums[-1], gold):
            return {"correct": False, "reason": f"末位数字 {nums[-1]:g} != {gold:g}"}
        return {"correct": True, "reason": "数字一致"}
    return {"correct": False, "reason": f"未知任务类型 {t}"}


# ---------------------------------------------------------------- 落盘 / 读取


def save_items(items: list[dict], path: str | Path) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        for it in items:
            f.write(json.dumps(it, ensure_ascii=False) + "\n")
    return p


def load_items(path: str | Path) -> list[dict]:
    p = Path(path)
    items: list[dict] = []
    if not p.exists():
        return items
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        for ln, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict) or not obj.get("prompt"):
                continue
            obj.setdefault("id", f"line-{ln}")
            obj.setdefault("type", TYPE_EXTRACTION)
            obj.setdefault("difficulty", 0.5)
            items.append(obj)
    return items


def dataset_summary(items: list[dict]) -> dict:
    per_type = {t: 0 for t in TYPE_KEYS}
    per_diff = {"easy": 0, "medium": 0, "hard": 0}
    for it in items:
        t = it.get("type")
        per_type[t] = per_type.get(t, 0) + 1
        d = float(it.get("difficulty", 0.5))
        per_diff["easy" if d <= D_EASY + 1e-9 else ("medium" if d <= D_HARD - 1e-9 else "hard")] += 1
    return {"n": len(items), "per_type": per_type, "per_difficulty": per_diff,
            "avg_prompt_tokens": round(sum(estimate_tokens(it["prompt"]) for it in items) / max(1, len(items)), 1)}
