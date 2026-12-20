"""demo 数据：自造 200 条合成双跑轨迹，用来验证 analyze 管线。

不依赖 helix.runner（runner 还没实现完也能跑）：直接构造 helix.core.schema.Trace
并落到 data/cache/demo_traces.jsonl。

合成数据的形状是**刻意设计**的，为了让五个数字都有非退化取值:
  * 11 个任务族，大小呈长尾分布（44/30/26/22/18/16/12/9/6/3 + 一个 14 的兄弟族）
  * 任务文本 = 固定前缀 + 随机 slot，同族内 Jaccard≈0.83（tau=0.8 合并，0.9 拆散）
  * 低熵族答案模板集中（H_s≈0.0~0.2），高熵族答案有 3~6 种模板（H_s≈0.45~0.8）
  * 标注三态混合：local_correct 45% / accepted 25% / 纯弱标注 30%
  * 成本/延迟按 token 量随机，云端 cost 有时留 0 以覆盖"估算"分支

**它是管线验证数据，不是对真实手机负载的测量**——demo 分档只能说明代码通。
"""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any, Sequence

from helix.core import CACHE_DIR, Side, Task, Trace, iter_jsonl

DEMO_N = 200
DEMO_SEED = 20241219
DEMO_PATH = CACHE_DIR / "demo_traces.jsonl"

# 每个族: name / weight / task 模板 / answers[(权重, 答案模板)] / p_local / wrong
FAMILIES: list[dict[str, Any]] = [
    {
        "name": "invoice_extract",
        "weight": 44,
        "task": "帮我从发票里提取金额和日期 {slot}",
        "answers": [
            (0.78, "金额 {money} 元 开票日期 {date}"),
            (0.22, "该发票金额 {money} 元 开票日期 {date}"),
        ],
        "p_local": 0.91,
        "wrong": ["无法识别发票内容 请重新上传清晰图片",
                  "发票信息不完整 缺少开票日期"],
    },
    {
        "name": "invoice_verify",
        "weight": 14,
        "task": "帮我从发票里提取金额和日期 {slot} 再核对一遍",
        "answers": [
            (0.80, "核对结果 金额 {money} 元 开票日期 {date}"),
            (0.20, "复核后金额 {money} 元 开票日期 {date}"),
        ],
        "p_local": 0.84,
        "wrong": ["无法识别发票内容 请重新上传清晰图片"],
    },
    {
        "name": "ticket_classify",
        "weight": 30,
        "task": "给这条工单打一个类别标签 {slot}",
        "answers": [
            (0.70, "类别 网络故障 优先级 高"),
            (0.20, "类别 账务问题 优先级 中"),
            (0.10, "类别 账号问题 优先级 低"),
        ],
        "p_local": 0.82,
        "wrong": ["类别 其他 优先级 未知 建议转人工"],
    },
    {
        "name": "meeting_summary",
        "weight": 26,
        "task": "把这段会议记录总结成三条要点 {slot}",
        "answers": [
            (0.20, "要点一 确认排期 要点二 风险 要点三 下步动作"),
            (0.18, "会议结论 排期已定 风险待评估 行动项见附件"),
            (0.17, "三条要点 进度同步 资源缺口 责任人分工"),
            (0.16, "总结 本周目标不变 阻塞在测试环境 需要加人"),
            (0.15, "结论 需求冻结 设计待评审 开发下周启动"),
            (0.14, "要点 预算通过 采购延后 交付时间不变"),
        ],
        "p_local": 0.47,
        "wrong": ["无法总结 记录过于零散"],
    },
    {
        "name": "sql_query",
        "weight": 22,
        "task": "根据表结构写一条查询语句 {slot}",
        "answers": [
            (0.35, "select id from orders where status = 'paid'"),
            (0.28, "select count from users group by region"),
            (0.22, "select sum amount from bills where month = '2024-03'"),
            (0.15, "select distinct name from tasks order by created desc"),
        ],
        "p_local": 0.42,
        "wrong": ["当前表结构里没有这个字段 无法生成查询"],
    },
    {
        "name": "regex_gen",
        "weight": 18,
        "task": "为这个日志格式生成一个正则表达式 {slot}",
        "answers": [
            (0.60, "正则 用于匹配日期 ^\\d{4}-\\d{2}-\\d{2}.*$"),
            (0.25, "正则 用于匹配日志级别 ^\\[\\w+\\]\\s+\\d+.*$"),
            (0.15, "正则 用于匹配耗时 \\d+ms$"),
        ],
        "p_local": 0.55,
        "wrong": ["无法从这个格式里提取出正则，缺少分隔符信息"],
    },
    {
        "name": "claim_check",
        "weight": 16,
        "task": "审核这条报销单是否符合规定 {slot}",
        "answers": [
            (0.75, "符合规定 可报销 金额 {money} 元"),
            (0.25, "不符合规定 缺少发票 退回"),
        ],
        "p_local": 0.70,
        "wrong": ["无法判断 报销单信息不足"],
    },
    {
        "name": "translate",
        "weight": 12,
        "task": "把这句话翻译成英文 {slot}",
        "answers": [
            (0.25, "the meeting has been rescheduled to next monday"),
            (0.20, "please confirm the delivery date by friday"),
            (0.18, "the invoice amount does not match the purchase order"),
            (0.15, "we need three more days to finish the testing"),
            (0.12, "the device cannot connect to the local network"),
            (0.10, "kindly review the attached report and reply"),
        ],
        "p_local": 0.58,
        "wrong": ["sorry i can not translate this sentence"],
    },
    {
        "name": "date_math",
        "weight": 9,
        "task": "计算这两个日期相差多少天 {slot}",
        "answers": [
            (0.85, "相差 {num} 天"),
            (0.15, "共 {num} 天 含首尾"),
        ],
        "p_local": 0.78,
        "wrong": ["日期格式无法解析 请使用 yyyy-mm-dd"],
    },
    {
        "name": "bug_explain",
        "weight": 6,
        "task": "解释这段代码为什么会报错 {slot}",
        "answers": [
            (0.30, "原因是空指针 变量在初始化前被访问"),
            (0.26, "原因是数组越界 索引从零开始计算"),
            (0.24, "原因是类型不匹配 字符串被当成数字比较"),
            (0.20, "原因是并发写入 两个线程同时修改共享状态"),
        ],
        "p_local": 0.35,
        "wrong": ["这段代码没有明显错误 需要更多上下文"],
    },
    {
        "name": "android_action",
        "weight": 3,
        "task": "在手机上打开设置并关闭蓝牙 {slot}",
        "answers": [
            (0.80, "已打开设置 已关闭蓝牙"),
            (0.20, "蓝牙已关闭 设置页已打开"),
        ],
        "p_local": 0.66,
        "wrong": ["无法完成操作 无障碍服务未开启"],
    },
]

_SLOTS = ["a3f2", "b71c", "c9d0", "d4e1", "e77a", "f0b3",
          "g5c8", "h2d9", "i8e4", "j6f1", "k1a7", "l3c2"]


def _allocate(n: int) -> list[int]:
    """按权重把 n 条轨迹分给各族，保证总和恰好为 n。"""
    total_w = sum(f["weight"] for f in FAMILIES)
    counts = [max(1, round(n * f["weight"] / total_w)) for f in FAMILIES]
    diff = n - sum(counts)
    i = 0
    while diff != 0:
        j = i % len(counts)
        if diff > 0:
            counts[j] += 1
            diff -= 1
        elif counts[j] > 1:
            counts[j] -= 1
            diff += 1
        i += 1
    return counts


def _money(rng: random.Random) -> str:
    return f"{rng.randint(20, 9999)}.{rng.randint(0, 99):02d}"


def _date(rng: random.Random) -> str:
    return f"2024-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"


def _render(tpl: str, rng: random.Random) -> str:
    return (tpl.replace("{money}", _money(rng))
               .replace("{date}", _date(rng))
               .replace("{num}", str(rng.randint(1, 99))))


def _cloud_answer(fam: dict[str, Any], rng: random.Random) -> str:
    weights = [w for w, _ in fam["answers"]]
    tpl = rng.choices([t for _, t in fam["answers"]], weights=weights, k=1)[0]
    return _render(tpl, rng)


def _local_answer(fam: dict[str, Any], cloud: str, correct: bool,
                  rng: random.Random) -> str:
    if correct:
        # 弱标注要求"模板 + 实体一致"：正确时直接复述云端答案（真实系统里
        # 本地模型答对时也未必逐字相同，但这里刻意让弱标注与真值对齐，
        # 否则 p_L 会被口径缺陷带偏——见报告"局限"）。
        return cloud if rng.random() < 0.92 else _cloud_answer(fam, rng)
    if fam["wrong"] and rng.random() < 0.85:
        return rng.choice(fam["wrong"])
    return "抱歉 我无法可靠完成这个任务"


def generate_demo_traces(n: int = DEMO_N, seed: int = DEMO_SEED) -> list[Trace]:
    """生成 n 条合成双跑轨迹（默认 200）。确定性：同 seed 同输出。"""
    rng = random.Random(seed)
    counts = _allocate(n)
    traces: list[Trace] = []
    ts0 = 1_735_689_600.0  # 2025-01-01 固定时间基，便于复现
    for fam, cnt in zip(FAMILIES, counts):
        for k in range(cnt):
            # 25% 的任务复用同一个 slot，模拟重试/重复调用（真实的重复来源）
            slot_idx = rng.randrange(len(_SLOTS))
            if k > 0 and rng.random() < 0.75:
                slot_idx = k % len(_SLOTS)
            slot = f"{_SLOTS[slot_idx]}"
            task_text = fam["task"].format(slot=slot)

            cloud_ok = rng.random() >= 0.02
            local_ok = rng.random() >= 0.03
            correct = (rng.random() < fam["p_local"]) and local_ok
            cloud_ans = _cloud_answer(fam, rng) if cloud_ok else ""
            local_ans = "" if not local_ok else _local_answer(
                fam, cloud_ans or _cloud_answer(fam, rng), correct, rng)

            # 标注三态：local_correct(45%) / accepted(25%) / 弱标注(30%)
            r = rng.random()
            outcome: dict[str, Any] = {}
            if r < 0.45:
                outcome["local_correct"] = bool(correct)
                if rng.random() < 0.6:
                    outcome["cloud_correct"] = bool(cloud_ok)
                decision = "local_commit" if correct else "escalate"
            elif r < 0.70:
                if correct or rng.random() < 0.35:
                    decision = "local_commit"
                    outcome["accepted"] = bool(correct)
                else:
                    decision = "escalate"
                    outcome["accepted"] = False
            else:
                decision = ("local_commit" if correct
                            else ("escalate" if rng.random() < 0.8
                                  else "local_commit_after_retry"))
            if local_ok and correct and decision == "escalate" and rng.random() < 0.2:
                decision = "local_commit"

            tok_in_l = rng.randint(60, 220)
            tok_out_l = rng.randint(16, 96)
            tok_in_c = rng.randint(80, 260)
            tok_out_c = rng.randint(24, 140)
            lat_l = round(rng.uniform(120, 900), 1)
            lat_c = round(rng.uniform(700, 2500), 1)
            # 云端成本：60% 写实测值，40% 留 0 触发 analyze 的估算分支
            cost_c = 0.0
            if rng.random() < 0.6:
                cost_c = round((tok_in_c * 0.27 + tok_out_c * 1.10) / 1e6, 8)

            traces.append(Trace(
                ts=ts0 + len(traces) * 37.0,
                task=Task(text=task_text, source="synthetic", skill=fam["name"],
                          ts=ts0 + len(traces) * 37.0),
                local=Side(model="qwen2.5-1.5b-instruct", answer=local_ans,
                           latency_ms=lat_l, tokens_in=tok_in_l,
                           tokens_out=tok_out_l, cost_usd=0.0,
                           ok=local_ok,
                           error="" if local_ok else "llama_decode failed"),
                cloud=Side(model="deepseek-chat", answer=cloud_ans,
                           latency_ms=lat_c, tokens_in=tok_in_c,
                           tokens_out=tok_out_c, cost_usd=cost_c,
                           ok=cloud_ok,
                           error="" if cloud_ok else "upstream 503"),
                decision=decision,
                cert={"schema": True, "assert": bool(correct) or not local_ok,
                      "consistency": bool(correct), "entropy": None,
                      "passed": bool(correct), "notes": ["demo"]},
                outcome=outcome,
                meta={"synthetic": True, "family": fam["name"]},
            ))
    return traces


def write_traces(traces: Sequence[Trace], path: str | Path = DEMO_PATH) -> Path:
    """把合成轨迹写到 jsonl（覆盖写，避免重复追加）。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        for t in traces:
            f.write(t.to_json() + "\n")
    return p


def load_demo_traces(path: str | Path = DEMO_PATH) -> list[Trace]:
    """读回 demo 轨迹（坏行跳过，复用内核 iter_jsonl）。"""
    out: list[Trace] = []
    for d in iter_jsonl(path):
        try:
            out.append(Trace.from_dict(d))
        except Exception:
            continue
    return out
