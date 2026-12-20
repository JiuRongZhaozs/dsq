"""合成任务集：`--demo` 用，零外部依赖。

覆盖 8 种任务类型（摘要/问答/抽取/代码/翻译/数学/分类/计划）与明显的难度
梯度；同一 base prompt 跑 3 轮（前两轮完全相同 = 真实重复，第三轮加
前缀 = 近重复），这样 analyze 侧的 ρ_rep / 聚类统计才有东西可算。
"""

from __future__ import annotations

from helix.core import Task

from .oracle import canonical_answer, detect_kind, difficulty_of

DEMO_COUNT = 60

#: 20 条 base prompt；类型由 oracle.detect_kind 判定（见 tests）。
BASE_TASKS: tuple[str, ...] = (
    # summarize
    "把下面这段话总结成一句话：今天上午十点，项目组在九楼会议室召开评审会，讨论了新版本的上线时间，最终决定推迟一周发布。",
    "总结这段话的要点：本地模型负责大部分常规请求，只有不确定的请求才升级到云端，这样既控制成本又保证质量。",
    "概括下面材料的三个核心结论：手机端内存有限，七成请求可以由 1.5B 量化模型处理；剩下三成需要升级；升级成本占云端账单的大头。",
    # classify
    "判断这条工单属于计费问题还是网络问题：用户说刚充了钱但余额没到账，App 里的订单记录显示已支付。",
    "把这条评论分类为正面或负面：物流很快，包装完好，客服回复也及时。",
    # qa
    "问：HELIX 项目的目标是什么？资料：HELIX 是本地小模型与云端 Agent 互补的系统，目标是降低云端调用成本。",
    "根据资料回答：MinHash 为什么比嵌入模型更适合手机端去重？请结合内存和延迟说明。",
    # extract
    "从下面文本中抽取金额和日期：发票号 A1024，金额 356.00 元，开票日期 2026-01-05。",
    "提取这句话里的人名和公司：张伟在杭州云启科技担任算法工程师。",
    # code
    "先写一个 Python 函数 is_palindrome(s) 判断字符串是否回文，然后给出两个测试用例。",
    "下面这段代码为什么报错？请给出修复后的代码：d = {'a': 1}; print(d['b'])",
    # translate
    "把这句话翻译成英文：今天可能下雨，记得带伞。",
    "把下面这段话翻译成中文：The local model handles most requests and escalates only the uncertain ones.",
    # math
    "计算：一个班 45 人，其中 18 人参加合唱，剩下的人参加田径，田径有多少人？",
    "一箱水 24 瓶，每天喝 3 瓶，喝 6 天还剩多少瓶？然后把剩下的平均分给 2 个人。",
    # plan
    "帮我制定一个三步计划：两周内在手机上完成本地小模型的部署与评测。",
    "为一次 30 分钟的团队周会安排议程：进度同步、风险讨论和下周计划。",
    # 混合 / 长文本
    "比较本地模型与云端模型的成本，并分析为什么大部分请求应该留在本地。",
    "设计一个 A/B 测试，比较本地模型和云端模型的答案采纳率，说明指标和样本量。",
    "写一段 100 字左右的产品介绍：HELIX 让手机同时用本地模型和云端模型，既省成本又保质量。",
)

#: 第三轮加的前缀（制造"近重复但非完全重复"的样本）
_NEAR_DUP_PREFIX = "请认真回答并给出最终结论："


def make_demo_tasks(count: int = DEMO_COUNT) -> list[Task]:
    """生成 count 条合成任务（默认 60）。

    round 0: 原始 prompt
    round 1: 完全相同（重复任务，用于 ρ_rep）
    round 2: 加前缀的近重复（用于聚类鲁棒性）
    第 3 轮起循环同样的模式，保证任意 count 都能稳定生成。
    """
    if count <= 0:
        return []
    base = list(BASE_TASKS)
    out: list[Task] = []
    rounds = 0
    while len(out) < count:
        for prompt in base:
            if len(out) >= count:
                break
            prefix = _NEAR_DUP_PREFIX if rounds % 3 == 2 else ""
            text = prefix + prompt
            kind = detect_kind(text)
            meta = {
                "kind": kind,
                "difficulty": difficulty_of(text),
                "gold": canonical_answer(text),
                "demo": True,
                "round": rounds,
            }
            out.append(
                Task(
                    text=text,
                    session_id="demo-p0",
                    source="synthetic",
                    skill=kind,
                    meta=meta,
                )
            )
        rounds += 1
    return out
