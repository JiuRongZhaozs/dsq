"""瓦片的类型系统：五类态射 + 代价向量 + 代数声明 + 有序相位。

这是 HELIX-SCA（共享上下文代数）的**公理层**。所有瓦片必须声明：

  κ  : 类型（决定它在哪个相位、能否交换、是否必须 exactly-once）
  c  : 代价向量 (等效 token, 本地毫秒, 云端调用, 质量风险)
  P  : 前提条件（不满足就不该被选中）
  φ  : 效果（`ContextIR -> ContextIR`）

## 为什么必须分类

dsh-ago 把瓦片放进一个 `List<String>` 顺序执行，默认它们同质。但它们不同质：

  * `middle`（压缩）**不可交换**——先压哪段会改变结果；
  * `set_memory`（写记忆）**不幂等**——写两次 ≠ 写一次；
  * `cache`（短路返回）是**早退**，它必须比所有 FORM 更早判定，否则白做功。

把这三类塞进同一个顺序列表，等于假设可以任意排序 —— 一旦有人调换就静默出错。

## 相位

管线被 I/O 屏障切成两段（见 `pipeline.py`）：

    Phase A（发请求前）: OBSERVE → FETCH → DECIDE → CONTROL → FORM
    ═══════════════ Ⅰ/Ο 屏障（网络/本地推理）═══════════════
    Phase B（拿到响应后）: VERIFY → PERSIST

**为什么要有屏障**：Phase B 的瓦片需要响应；一旦跨过屏障就付了钱不可回滚，
所以 Phase A 的 DECIDE 必须宁可保守。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Sequence

from .ir import ContextIR

# ---------------------------------------------------------------- 类型


class TileKind(str, Enum):
    """五类瓦片。字符串枚举，便于日志与配置里直接写。"""

    OBSERVE = "observe"   # 观测：把本轮输入写入状态
    FETCH = "fetch"       # 取数：从状态取信息进上下文
    DECIDE = "decide"     # 判路：短路 / 降级 / 预算节流
    CONTROL = "control"   # 控执行：改变执行器（工具注入、参数）
    FORM = "form"         # 塑形：重构上下文（压缩、裁剪、组帧）
    PERSIST = "persist"   # 落库：写回状态

    @property
    def is_pre_io(self) -> bool:
        return self not in (TileKind.PERSIST,)

    @property
    def commutable(self) -> bool:
        """同类内是否可交换。**FORM 永不可交换**——这是顺序约束的真正来源。"""
        return self is not TileKind.FORM


class Placement(str, Enum):
    """瓦片把内容落在请求体的**哪个位置**——这是"破不破前缀缓存"的唯一结构依据。

    为什么必须把"执行序"和"落地位"分开：它们原来是同一件事（`order_key`），
    但语义完全不同。

    * 执行序决定**谁先跑**（FORM 之间有硬约束，`tools` 必在 `middle` 之前）；
    * 落地位决定**缓存还能不能用**——云端前缀缓存匹配到**第一个不同的 token**
      就断，所以"改哪一段"才决定代价，跟"谁先跑"无关。

    实测踩过的坑：`prefix_hash` 只哈希头部（tools + pinned/system），于是
    `middle`（改写整段历史）被算成"不破前缀"。可它把 11 万 token 的历史换成
    1.6 万的新内容之后，**从第一个历史 token 起缓存就全失效了**。
    """

    NONE = "none"        # 不改内容（DECIDE 标记类开关）
    APPEND = "append"    # 只在尾部追加 → **前缀完全不变**，缓存照样命中
    HISTORY = "history"  # 改写/删除历史单元 → 从第一个改动处起失效
    HEAD = "head"        # 只改 tools / system → 从第 0 个 token 起失效
    ALL = "all"          # 整段替换（含 system）→ 全部失效，罚分基数 = 前缀 + 历史


class Phase(str, Enum):
    """管线相位。`SEND` 是屏障本身，不是瓦片。"""

    A = "A"       # 发请求前
    SEND = "send"  # I/O 屏障
    B = "B"       # 响应后


#: 相位内的执行顺序（数值即次序，用于稳定拓扑排序）
KIND_ORDER: dict[TileKind, int] = {
    TileKind.OBSERVE: 10,
    TileKind.FETCH: 20,
    TileKind.DECIDE: 30,
    TileKind.CONTROL: 40,
    TileKind.FORM: 50,
    TileKind.PERSIST: 60,
}

#: 每个类型落在哪个相位。PERSIST 可以在 A（写观测）也可以在 B（写响应），
#: 由瓦片自己的 `phase` 字段覆盖。
DEFAULT_PHASE: dict[TileKind, Phase] = {
    TileKind.OBSERVE: Phase.A,
    TileKind.FETCH: Phase.A,
    TileKind.DECIDE: Phase.A,
    TileKind.CONTROL: Phase.A,
    TileKind.FORM: Phase.A,
    TileKind.PERSIST: Phase.B,
}


# ---------------------------------------------------------------- 代价


@dataclass(frozen=True)
class Cost:
    """四维代价向量。**必须用等效成本，不是账面 token。**

    等效 token 的换算依据（dsh-ago 真机实测）：
      云端 prefix cache 命中部分按 1/10 计价，所以"打破稳定前缀"等于放弃 10× 折扣。
      `tools_off` 账面省 371 token，但命中率 81%→0，等效成本反而是 +405。
    """

    tokens: float = 0.0        # 等效 token（可为负 = 净省）
    local_ms: float = 0.0      # 本地耗时
    cloud_calls: float = 0.0   # 额外云端调用次数
    risk: float = 0.0          # 质量风险 0..1

    def __add__(self, o: "Cost") -> "Cost":
        return Cost(self.tokens + o.tokens, self.local_ms + o.local_ms,
                    self.cloud_calls + o.cloud_calls, self.risk + o.risk)

    def __mul__(self, k: float) -> "Cost":
        return Cost(self.tokens * k, self.local_ms * k,
                    self.cloud_calls * k, self.risk * k)

    def to_dict(self) -> dict[str, float]:
        return {"tokens": self.tokens, "local_ms": self.local_ms,
                "cloud_calls": self.cloud_calls, "risk": self.risk}

    def dominates(self, o: "Cost") -> bool:
        """Pareto 支配：各项都不差且至少一项更好（tokens 与 ms 越小越好，
        但 risk 也是越小越好 —— 四维统一成"越小越好"，收益单独记在 `gain`）。"""
        le = (self.tokens <= o.tokens and self.local_ms <= o.local_ms
              and self.cloud_calls <= o.cloud_calls and self.risk <= o.risk)
        lt = (self.tokens < o.tokens or self.local_ms < o.local_ms
              or self.cloud_calls < o.cloud_calls or self.risk < o.risk)
        return le and lt


ZERO_COST = Cost()


# ---------------------------------------------------------------- 瓦片元数据


@dataclass(frozen=True)
class TileMeta:
    """一个瓦片的**全部声明**。组合器只看这个，不看实现。"""

    name: str
    kind: TileKind
    #: 收益：在"基础设施未命中"时能省/能救的等效 token 或覆盖率增量（0..1）
    gain: float = 0.0
    #: `gain` 是在多大规模的输入上测出来的（token）。>0 时按输入规模等比缩放。
    #:
    #: **为什么必须缩放**：标定是在真实请求上做的（中位 26 万字符 ≈ 11 万 token），
    #: 而线上也会遇到 2000 token 的短请求。把"11 万 token 请求上省 11.6 万"
    #: 原样当成短请求的收益，就会选出一批**在短请求上什么也压不掉**的瓦片，
    #: 而且看起来收益极大——收益表失真比代价表失真更危险，因为它会把预算
    #: 全吸到无效瓦片上。
    gain_ref_tokens: float = 0.0
    #: 低于这个规模时瓦片**没有可压的东西**（例如 `middle` 要求消息数 > keep+1）。
    #: 0 = 无下限。
    min_context_tokens: float = 0.0
    #: **实测**的"中段事实丢失率"（0..1）：压缩完之后，原本埋在上下文 40% 位置的
    #: 唯一事实还剩多少概率能被答出来（丢了 = 1）。
    #:
    #: 为什么需要它：token 口径完全看不见质量。实测（12 条可判定任务、needle 埋中段）：
    #:   `scp`      长任务 6/6 答对，仅 76 token
    #:   `middle`   长任务 0/6 答对（6 次空答/答错），21,122 token
    #: 组合器原本只按 token 选，于是选了 `middle`——**省得不够多，而且全错**。
    #: 把实测丢失率写进来，才能让"质量"进入优化目标。
    fact_loss: float = 0.0
    #: 它能**保证**哪些能力（例如 `memory` → `("recall",)`）。
    #:
    #: 这是与 `gain` 完全不同的价值轴：`gain` 是 token 收益，`assures` 是覆盖率。
    #: 两者不可比，所以由 `assurance`（第一目标）与 `compose`（第二目标）分别处理，
    #: 而不是硬编一个"1 单位覆盖率值多少 token"的汇率。
    assures: tuple[str, ...] = ()
    #: 它对所声明能力的覆盖率（0..1，可靠性），供保证层使用。
    coverage_gain: float = 0.0
    #: **它压的是哪一块载荷**（质量通道名，见 `helix.gateway.sca.compose` 的 `mass`）。
    #:
    #: 为什么需要：收益**不可加**。`middle` 把历史压掉 91% 之后，`tools` 再从
    #: 同一段历史里"省 2.68 万"根本不可能发生——那段内容已经被删掉了。
    #: 不加这个声明，组合器会把各瓦片的独立标定收益直接相加，系统性高估组合收益。
    #: 实测印证：`lean`（middle+tools+shrink_tools+shrink_sys）只比 `compress`（middle）
    #: 多 13,853 token，而加性预测多 36,669 —— 高估 165%。
    targets: tuple[str, ...] = ()
    cost: Cost = ZERO_COST
    #: 前提条件：返回空列表表示可执行
    preconditions: tuple[str, ...] = ()
    #: 互斥组：同组内最多选一个（划分拟阵）。空 = 不属于任何组
    exclusive_group: str = ""
    #: 是否需要稳定前缀（打破它要乘 10 倍罚）
    needs_stable_prefix: bool = False
    #: 它会打破哪一段前缀缓存（`Placement`）。**这才是代价的真正来源**——
    #: 旧字段 `breaks_prefix_cache` 只是个粗粒度的手写布尔，无法区分
    #: "只让尾部失效"和"从第 0 个 token 起全失效"。
    placement: Placement = Placement.NONE
    #: 旧的手写声明（保留兼容）。真正的判定见 `breaks_prefix`。
    breaks_prefix_cache: bool = False
    #: 它的改写结果**跨轮是否稳定**（= 破前缀代价是否只需付一次）。
    #:
    #: * `True`：**幂等**改写。`shrink_tools` 把描述截到 80 字，第二轮再截结果不变，
    #:   所以"新前缀"从第二轮起就稳定了，破前缀代价**只付一次**，可以按
    #:   会话剩余轮数摊薄。
    #: * `False`：**每轮都变**。`middle` 压的是"整段历史"，历史每轮都在长，
    #:   压缩结果必然不同 → 新前缀**永远不稳定** → 缓存每轮都废，摊薄轮数恒为 1。
    #:
    #: 实测依据：真实会话里"已跑 t 轮"的期望剩余轮数中位 94（已跑 20 轮时约 117，
    #: 已跑 150 轮时约 283）；但如果每轮都变，这个数一点都用不上。
    amortizes: bool = False
    #: 依赖的其它瓦片名（必须先执行）
    requires: tuple[str, ...] = ()
    #: 一段说明（进日志/文档）
    note: str = ""

    @property
    def phase(self) -> Phase:
        return DEFAULT_PHASE[self.kind]

    @property
    def order_key(self) -> tuple[int, str]:
        """**执行序**用（不是落地位；落地位见 `placement`）。"""
        return (KIND_ORDER[self.kind], self.name)

    @property
    def breaks_prefix(self) -> bool:
        """它会不会让云端前缀缓存失效（结构推导优先，手写声明兜底）。"""
        if self.placement in (Placement.HISTORY, Placement.HEAD,
                              Placement.ALL):
            return True
        return bool(self.breaks_prefix_cache)

    @property
    def prefix_safe(self) -> bool:
        """请求体前缀是否原样不动（只有 NONE / APPEND 两类能保缓存）。"""
        return not self.breaks_prefix

    def gain_at(self, context_tokens: float = 0.0) -> float:
        """在给定输入规模下的**期望收益**（不是标定时的收益）。

        标定得到的 `gain` 是**样本均值**，所以 `gain_ref_tokens` 必须是样本的
        **平均规模**（不是中位！）。用中位当参考会把大请求的收益错配到参考点上，
        实测表现为系统性低估约 17%。

        压缩类瓦片的节省**随规模线性增长**（压的是内容的比例），所以这里用比例
        缩放而**不封顶**：封顶会让"比参考规模更大的请求"被低估同样的幅度。
        规模下限由 `min_context_tokens` 单独兜住（低于它没有任何可压的东西）。
        """
        if self.min_context_tokens and context_tokens < self.min_context_tokens:
            return 0.0
        if self.gain_ref_tokens > 0 and context_tokens > 0:
            return self.gain * (context_tokens / self.gain_ref_tokens)
        return self.gain

    def effective_cost(self, *, prefix_tokens: float = 0.0,
                       cache_weight: float = 10.0,
                       horizon: float = 1.0,
                       history_tokens: float = 0.0) -> Cost:
        """把"打破前缀缓存"折算进等效 token。

        `horizon` = 这次破坏之后预期还能用多少轮。

        **为什么必须按 horizon 摊薄**：破前缀是**一次性**代价（这一轮缓存冷掉，
        下一轮起的**新**前缀又能命中），收益却是每一轮都在拿。按每轮都付
        10 倍罚计账，任何破前缀瓦片都会被永久判死——这是把一次性成本当成了
        重复成本，量纲错了。

        实测（真实请求，前缀中位 26 万字符 ≈ 13 万 token）：
        `shrink_tools` 每轮省 9,859 token，但按 horizon=1 计罚 11.7 万，
        于是永远选不上；长会话里它显然该选。`horizon=1` 保留原来的
        最保守语义，调用方按会话预期长度上调。
        """
        c = self.cost
        if self.breaks_prefix:
            # 罚分的基数取决于**改哪一段**：
            #   HEAD    只毁掉 tools + system 这段头部
            #   HISTORY 毁掉整段历史（历史才是被缓存复用的大头）
            base = float(prefix_tokens)
            if self.placement in (Placement.HISTORY, Placement.ALL):
                # 改写历史 / 整段替换 → 连历史一起毁（历史才是被缓存复用的大头）
                base += float(history_tokens)
            # cache_weight=1 表示"没有前缀折扣"→ 破前缀不损失任何东西
            lost = 1.0 - 1.0 / max(1.0, float(cache_weight))
            # 纯比例：罚分 = 被毁掉的缓存质量 × 折扣损失。
            # 旧实现有个 `max(731.0, …)` 的魔法下限（来自 dsh-ago 某次实测），
            # 对 400 token 的小请求会算出比整个提示还贵的罚分 —— 那是在拿大请求
            # 的经验常数砸小请求。罚分永远不该超过提示本身的价值。
            penalty = base * lost if lost > 0 else 0.0
            # 只有**幂等**改写才摊薄：非幂等的改写每轮都产生新前缀，
            # 缓存每轮都废，一次性代价其实是每轮都在付。
            eff_horizon = max(1.0, horizon) if self.amortizes else 1.0
            c = Cost(c.tokens + penalty / eff_horizon,
                     c.local_ms, c.cloud_calls, c.risk)
        return c

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "kind": self.kind.value, "gain": self.gain,
                "cost": self.cost.to_dict(), "preconditions": list(self.preconditions),
                "exclusive_group": self.exclusive_group,
                "breaks_prefix_cache": self.breaks_prefix_cache,
                "requires": list(self.requires), "phase": self.phase.value,
                "note": self.note}


#: 瓦片效果签名
Effect = Callable[[ContextIR, dict[str, Any]], ContextIR]


@dataclass(frozen=True)
class Tile:
    meta: TileMeta
    effect: Effect

    def apply(self, ir: ContextIR, ctx: dict[str, Any] | None = None) -> ContextIR:
        return self.effect(ir, ctx or {})


# ---------------------------------------------------------------- 内置顺序约束

#: **硬约束**：由类型系统推出，不靠人写。
#: 形式 (先, 后, 理由)。
#:
#: ⚠️ 这里**只放同类型（FORM）内部的边**。跨类型顺序（FETCH 早于 FORM、
#: CONTROL 早于 FORM 等）由 `KIND_ORDER` 保证，**不能混进本表**——
#: 曾经把 middle→facts/plan/memory 写进来，与相位序直接矛盾，
#: 导致 `violates_form_order` 在跨类型全序上给出假告警。
#: （这条修正是子智能体 sca-compose 指出来的。）
FORM_ORDER_CONSTRAINTS: tuple[tuple[str, str, str], ...] = (
    ("tools_off", "tools", "先判要不要工具，再裁工具结果"),
    ("shrink_tools", "tools", "先精简 schema，再裁结果"),
    ("shrink_sys", "middle", "先压 system，再压历史"),
    ("tools", "middle", "先裁工具输出，再压中间历史"),
    ("tool_dedupe", "middle", "去重后再压，否则压缩的是重复内容"),
    ("shrink_sys", "shrink_tools", "先归一再精简，避免对同一描述做两次截断"),
    # ⚠️ 判定类瓦片必须看到**原始**请求。`middle` 会把历史压成一小段（最后一条
    # 消息也会被改写），`tools_off` 的"这一轮是不是纯问答"判定就跟着变——
    # 实测：middle 先跑时 tools_off 判定翻转，15,853 token 的 schema 没被剥掉，
    # 组合收益凭空消失（这条是 `verify_gain_model` 的预测-实测偏差查出来的）。
    ("tools_off", "middle", "剥 schema 要按原始意图判定，middle 会改写最后一条消息"),
)


def phase_of_tile(meta: TileMeta) -> Phase:
    return meta.phase


def split_phases(metas: Sequence[TileMeta]) -> tuple[list[TileMeta], list[TileMeta]]:
    """按相位切分（Phase A 按 KIND_ORDER + 名称稳定排序；Phase B 同理）。"""
    a = sorted((m for m in metas if m.phase is Phase.A), key=lambda m: m.order_key)
    b = sorted((m for m in metas if m.phase is Phase.B), key=lambda m: m.order_key)
    return a, b


def violates_form_order(metas: Sequence[TileMeta]) -> list[str]:
    """检查 FORM 类瓦片是否违反硬约束（返回问题列表）。"""
    names = {m.name for m in metas}
    idx = {m.name: i for i, m in enumerate(metas)}
    problems: list[str] = []
    for before, after, why in FORM_ORDER_CONSTRAINTS:
        if before in names and after in names:
            if idx[before] > idx[after]:
                problems.append(f"{before} 应在 {after} 之前（{why}）")
    return problems
