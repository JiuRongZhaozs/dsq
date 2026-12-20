"""内置演示样本：20 条真实工单，覆盖三级管线的全部分支。

为什么下游答案要"冻结"：
    demo 的硬约束是零网络、零模型。但如果把云端/本地那一层写成随机数或
    直接抄 gold，就变成自欺欺人的演示。所以这里内置的 20 条样本，其
    下游答案全部来自 `helix/data/logs/` 里**已经跑过的真实双跑轨迹**：

      * classify 样本来自 traces_p1c.jsonl（每行有本地/云端双跑输出）
      * extract  样本来自 traces_bench.jsonl（同上）

    每个 Frozen 都带 trace_id 与文件名，`helix.demo --json` 里可以逐条核对。
    这不是"模拟"，是**离线重放记录**；没有记录的行一律记 N/A，不补数据。

为什么 classify 的分工里没有本地：
    P2 实测（70 条）：①定②本地③云 = 71.4%，①定②云 = 95.7%，全云 = 98.6%。
    本地 1.5B 在 classify 上是净负贡献，`SKILL_STRATEGY["classify"] = "cloud"`。
    本地只在 extract 上保留（本地 75% > 云端 59%，受 8 秒预算约束）。

为什么内嵌样本里没有"工件判其他"：
    两个工件在「其他」上从不一致地给出判定（实测 262 条里 0 覆盖）。
    这是**弃权**而不是失败——演示不伪造一个不存在的命中。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Frozen:
    """某条输入在下游某层的**历史真实输出**（离线重放，不现场调用）。"""

    side: str                 # "cloud" | "local" —— 这条记录来自哪一层
    answer: str               # 模型当时的原始输出（可能是空串）
    latency_ms: float         # 当时实测延迟（ms）
    model: str = ""
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    source: str = ""          # 文件名#trace_id，便于追溯
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "side": self.side,
            "answer": self.answer,
            "latency_ms": self.latency_ms,
            "model": self.model,
            "cost_usd": self.cost_usd,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "source": self.source,
            "note": self.note,
        }


@dataclass(frozen=True)
class Example:
    """一条演示输入。`frozen` 只在该条会落到云端/本地时使用。"""

    eid: str
    skill: str
    text: str
    gold: str | None
    frozen: Frozen | None = None
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.eid,
            "skill": self.skill,
            "text": self.text,
            "gold": self.gold,
            "frozen": self.frozen.to_dict() if self.frozen else None,
            "note": self.note,
        }


#: 内置样本的来源说明（写进 JSON 与终端页脚）。
PROVENANCE = {
    "builtin": "内置 20 条真实客服工单；下游答案离线重放自已记录的双跑轨迹，不是现场调用。",
    "classify_cloud": "helix/data/logs/traces_p1c.jsonl",
    "extract_local": "helix/data/logs/traces_bench.jsonl",
    "artifacts": "helix/data/artifacts/classify.json + classify_knowledge.json",
}


# 模块级常量：终端里展示模型短名，不展示带路径的 gguf 全名。
_CLOUD_MODEL = "deepseek-v4.1-flash-1017"
_LOCAL_MODEL = "qwen2.5-1.5b-instruct-q4_k_m"


# ---------------------------------------------------------------------------
# 工件能判的：两个工件一致 → 确定性层直接提交（10 条）
# ---------------------------------------------------------------------------
_DETERMINISTIC: list[Example] = [
    Example(
        "D01", "classify", "请问发票抬头填错了，现在还能申请重开吗？", "咨询",
        note="两个工件同判「咨询」（classify:r12 + knowledge:q1）",
    ),
    Example(
        "D02", "classify", "如果单位统一办理宽带，需要准备哪些材料？", "咨询",
        note="疑问句式 + 「哪些」；两个工件同判",
    ),
    Example(
        "D03", "classify", "请问退货物流签收后，多久能完成退款？", "咨询",
        note="售后流程咨询；两个工件同判",
    ),
    Example(
        "D04", "classify", "客服小王特别耐心，一步步帮我解决了账户登录问题，非常感谢。", "表扬",
        note="「耐心 + 感谢」同判表扬",
    ),
    Example(
        "D05", "classify", "这次上门维修师傅技术很好，收费也透明，非常满意。", "表扬",
        note="「很好 + 满意」同判表扬",
    ),
    Example(
        "D06", "classify", "新系统操作很顺手，页面清晰，导出报表也比以前方便多了。", "表扬",
        note="「顺手」同判表扬",
    ),
    Example(
        "D07", "classify", "退款申请提交三天了还没到账，客服也一直不回复。", "投诉",
        note="「还没 + 不回复」同判投诉",
    ),
    Example(
        "D08", "classify", "快递显示签收，但我根本没收到包裹，联系网点也没人处理。", "投诉",
        note="「没收到 + 没人」同判投诉",
    ),
    Example(
        "D09", "classify", "账号突然被限制登录，重要文件都在里面，你们能不能尽快恢复我的访问权限？", "投诉",
        note="命中 r0_deny；虽然带「能不能」，两个工件仍同判投诉",
    ),
    # 真实错误：P2_RESULT.md 记录的 5 类语用歧义错误之一。
    Example(
        "D10", "classify", "技术支持小周远程协助很耐心，十分钟就解决了软件无法登录的问题。", "表扬",
        note="已知误判：褒扬句里出现「无法登录」，被 r0_deny 判成投诉——工件不是不会错",
    ),
]


# ---------------------------------------------------------------------------
# 工件弃权的：strict 模式要求两个工件一致，弃权 → route() 走云端（6 条）
# ---------------------------------------------------------------------------
_CLOUD: list[Example] = [
    Example(
        "C01", "classify", "麻烦把上周的会议纪要发我一份", "其他",
        frozen=Frozen(
            side="cloud", answer="其他", latency_ms=2124.0,
            model=_CLOUD_MODEL, cost_usd=5.468e-05, tokens_in=64, tokens_out=34,
            source="traces_p1c.jsonl#7efff378",
        ),
        note="部分弃权：classify 判「其他」，knowledge 弃权；strict 模式下不下结论",
    ),
    Example(
        "C02", "classify", "明天下午三点的项目评审会改到会议室B，请通知相关同事", "其他",
        frozen=Frozen(
            side="cloud", answer="其他", latency_ms=2949.7,
            model=_CLOUD_MODEL, cost_usd=5.437e-05, tokens_in=71, tokens_out=32,
            source="traces_p1c.jsonl#3847a096",
        ),
        note="工件全部弃权：通知不是咨询也不是投诉",
    ),
    Example(
        "C03", "classify", "新版本更新后页面加载快多了，体验比之前好不少，点个赞", "表扬",
        frozen=Frozen(
            side="cloud", answer="表扬", latency_ms=1796.7,
            model=_CLOUD_MODEL, cost_usd=5.491e-05, tokens_in=73, tokens_out=32,
            source="traces_p1c.jsonl#2497e76d",
        ),
        note="工件全部弃权：没有命中现成的表扬词表",
    ),
    Example(
        "C04", "classify", "说了三次要开发票，到现在邮箱里什么都没收到，你们办事能不能靠谱点？", "投诉",
        frozen=Frozen(
            side="cloud", answer="投诉", latency_ms=1728.4,
            model=_CLOUD_MODEL, cost_usd=5.051e-05, tokens_in=73, tokens_out=28,
            source="traces_p1c.jsonl#06d5183e",
        ),
        note="工件分歧：knowledge 被「能不能」拉去咨询，classify 判投诉",
    ),
    Example(
        "C05", "classify", "发票抬头开错了还能重新开吗？", "咨询",
        frozen=Frozen(
            side="cloud", answer="咨询", latency_ms=2087.2,
            model=_CLOUD_MODEL, cost_usd=6.238e-05, tokens_in=64, tokens_out=41,
            source="traces_p1c.jsonl#005b9b09",
        ),
        note="工件分歧：一个看「开错」判投诉，一个看「吗」判咨询",
    ),
    # 真实失败：轨迹里云端返回空串，保留原样并判错。
    Example(
        "C06", "classify", "明天下午两点那场评审会改到哪个会议室了？", "咨询",
        frozen=Frozen(
            side="cloud", answer="", latency_ms=814.5,
            model=_CLOUD_MODEL, cost_usd=0.0, tokens_in=0, tokens_out=0,
            source="traces_p1c.jsonl#410c03da",
        ),
        note="记录轨迹里云端返回空串（调用失败）；demo 不修补、不换样本，判错",
    ),
]


# ---------------------------------------------------------------------------
# 本地 1.5B 仍然划算的：extract（4 条，受 8s 预算约束）
# ---------------------------------------------------------------------------
_LOCAL: list[Example] = [
    Example(
        "L01", "extract", "成都的吴迪要 4 套设备，合计 5200 元，时间还没定",
        '{"name":"吴迪","date":null,"city":"成都","qty":4,"total":5200}',
        frozen=Frozen(
            side="local",
            answer='```json\n{\n  "name": "吴迪",\n  "date": null,\n  "city": "成都",\n  "qty": 4,\n  "total": 5200\n}\n```',
            latency_ms=8365.1, model=_LOCAL_MODEL,
            source="traces_bench.jsonl#fb51807e",
        ),
        note="本地抽对；但实测 8.4 s，已压着 8 s 预算线",
    ),
    Example(
        "L02", "extract", "订单号就不提了，反正广州那边要发 12 套设备，货款 45600 元",
        '{"name":null,"date":null,"city":"广州","qty":12,"total":45600}',
        frozen=Frozen(
            side="local",
            answer='```json\n{\n  "name": null,\n  "date": null,\n  "city": "广州",\n  "qty": 12,\n  "total": 45600\n}\n```',
            latency_ms=6613.5, model=_LOCAL_MODEL,
            source="traces_bench.jsonl#e997285e",
        ),
        note="本地抽对（字段全对）",
    ),
    # 真实错误：本地把 qty 抽成 null。
    Example(
        "L03", "extract", "赵六这边 4 月 2 号去成都出差，就一个人，预算是 3500",
        '{"name":"赵六","date":"4月2号","city":"成都","qty":1,"total":3500}',
        frozen=Frozen(
            side="local",
            answer='```json\n{\n  "name": "赵六",\n  "date": "4月2号",\n  "city": "成都",\n  "qty": null,\n  "total": 3500\n}\n```',
            latency_ms=11789.4, model=_LOCAL_MODEL,
            source="traces_bench.jsonl#9025ace8",
        ),
        note="本地把「就一个人」抽成 qty=null，判错；且耗时 11.8 s，超 8 s 预算",
    ),
    Example(
        "L04", "extract", "没留名字，反正是武汉的客户，要 15 箱，预算 3000 元",
        '{"name":null,"date":null,"city":"武汉","qty":15,"total":3000}',
        frozen=Frozen(
            side="local",
            answer='```json\n{\n  "name": null,\n  "date": null,\n  "city": "武汉",\n  "qty": 15,\n  "total": 3000\n}\n```',
            latency_ms=6864.5, model=_LOCAL_MODEL,
            source="traces_bench.jsonl#231b031d",
        ),
        note="本地抽对（缺失字段正确填 null）",
    ),
]


BUILTIN_EXAMPLES: tuple[Example, ...] = tuple(_DETERMINISTIC + _CLOUD + _LOCAL)

#: 分类维度的自检：确保内置样本覆盖了要求中的每一类。
BUILTIN_LABELS = ("咨询", "表扬", "投诉", "其他")
