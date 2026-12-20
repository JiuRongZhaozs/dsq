"""网关路由：**唯一一份**路由实现 + 带遗忘的 SPRT。

对应 dsh-ago 的两个真问题（见 `helix/gateway/contract.py` 的设计原则 1 与 4）：

1. **单一路由**。dsh-ago 有两份路由：`decide()`（流式用，1100 行附近）和
   `routeImpl()`（非流式用，1700 行附近）。流式那份绕过 Router / SPRT / bandit，
   而流式恰恰是主要流量——最聪明的三层在最主要的路径上没生效。
   这里只有 `Router.decide()`，流式与非流式**都调它**。
   另外 dsh-ago 用 `max_tokens <= 256` 当作"交互级"的代理：用户把 `max_tokens`
   写成 4096 但其实只问一句话时，好任务被推给云端。这里改成 `estimate_out_tokens(req)`，
   按**请求内容**估输出长度（`max_tokens` 只作为上界 clamp，不作为判据）。

2. **SPRT 带遗忘**。dsh-ago 的 `llr` 只增不减（网关里只有 `spr.update()` 一处调用，
   没有衰减），连续 5 次成功就永久 `ACCEPT_LOCAL`；热降频 / OOM 让本地模型退化时，
   要把 llr 拉回 ESCALATE 需要越来越多的失败，反应不过来。
   这里 `llr = decay * llr + inc`（默认 decay=0.95，半衰期 ≈ 13.5 次观测），
   旧证据按指数泄漏，所以任何时刻**少量**失败都能把决策翻回来。

为什么默认是 0.95 而不是 0.98（实测，不是拍脑袋）：
    p0=0.5, p1=0.9 → 成功 +ln(1.8)=+0.5878，失败 +ln(0.2)=-1.6094，
    A=ln(0.9/0.05)=+2.8904，B=ln(0.1/0.95)=-2.2513。
    5 次成功 + 3 次失败（目标场景：翻回 escalate）：
        decay=1.00（dsh-ago）  llr=-1.889 → CONTINUE（永久 ACCEPT_LOCAL 之后的迟钝）
        decay=0.98             llr=-2.075 → CONTINUE（差 0.18，仍翻不回来）
        decay=0.95             llr=-2.311 → ESCALATE  ✅
    0.98 达不到验收行为，所以默认取 0.95；0.98 仍可显式传参，语义完全一致。
"""

from __future__ import annotations

import math
from typing import Any

from .contract import RouteDecision

# -- SPRT ------------------------------------------------------------------

#: 默认遗忘系数。每观测一次就把旧证据乘以此系数（指数遗忘）。
DEFAULT_DECAY = 0.95

#: 默认假设：H0 本地正确率 p0（不可接受）/ H1 本地正确率 p1（可接受）。
DEFAULT_P0 = 0.5
DEFAULT_P1 = 0.9
DEFAULT_ALPHA = 0.05
DEFAULT_BETA = 0.1

# -- 输出长度预估 -----------------------------------------------------------

#: 分类 / 是-否类：一个标签或一个 yes/no。
OUT_TOKENS_SHORT = 8
#: 抽取类：几个字段拼成的小 JSON。
OUT_TOKENS_EXTRACT = 48
#: 普通问答：一两段话。
OUT_TOKENS_QA = 64
#: 带工具：一次工具调用的参数 JSON（比自由文本结构化、偏长）。
OUT_TOKENS_TOOLS = 96
#: 长文生成（总结 / 详细 / 解释 / 分析 …）。
OUT_TOKENS_LONG = 160

#: 上一个 assistant 回复超过这个长度时，认为是在续写长文。
CONTINUATION_MIN_CHARS = 400

_LONG_MARKERS = (
    "总结", "摘要", "概括", "详细", "详解", "解释", "展开", "分析", "论证",
    "写一篇", "写一段", "写个", "方案", "报告", "文章", "长文", "续写",
    "summarize", "summary", "explain", "detailed", "in detail", "essay",
    "report", "analysis", "walk me through", "write a ",
)

_SHORT_MARKERS = (
    "分类", "归类", "属于哪", "哪一类", "哪个类", "是否", "是不是", "对不对",
    "行不行", "能否", "可否", "标注", "打标签", "yes or no", "yes/no",
    "classify", "classification", "label", "true or false", "is it ", "does it ",
)

_EXTRACT_MARKERS = (
    "抽取", "提取", "列出", "列一下", "整理成", "结构化", "字段", "表格",
    "json", "extract", "list all", "enumerate", "fields", "table",
)


class Sprt:
    """Wald 序贯概率比检验 + **指数遗忘**。

    llr 每次观测先乘 `decay` 再累加增量：
        成功  llr = decay*llr + ln(p1/p0)
        失败  llr = decay*llr + ln((1-p1)/(1-p0))
    `decay < 1` 让旧证据按 `decay^n` 泄漏，因此 |llr| 有稳态上界
    `inc/(1-decay)`，退化信号不会被历史成功淹没。
    """

    __slots__ = ("p0", "p1", "alpha", "beta", "decay", "llr", "n",
                 "log_a", "log_b", "inc_success", "inc_failure")

    def __init__(self, p0: float = DEFAULT_P0, p1: float = DEFAULT_P1,
                 alpha: float = DEFAULT_ALPHA, beta: float = DEFAULT_BETA,
                 decay: float = DEFAULT_DECAY) -> None:
        if not (0.0 < p0 < 1.0) or not (0.0 < p1 < 1.0):
            raise ValueError("p0/p1 必须落在 (0,1)")
        if not p0 < p1:
            raise ValueError("需要 p0 < p1：p1 是可接受的本地正确率下限")
        if not (0.0 < alpha < 1.0) or not (0.0 < beta < 1.0):
            raise ValueError("alpha/beta 必须落在 (0,1)")
        if not (0.0 < decay <= 1.0):
            raise ValueError("decay 必须落在 (0,1]，1.0 表示不遗忘（dsh-ago 行为）")

        self.p0 = float(p0)
        self.p1 = float(p1)
        self.alpha = float(alpha)
        self.beta = float(beta)
        self.decay = float(decay)
        self.llr = 0.0
        self.n = 0
        self.log_a = math.log((1.0 - beta) / alpha)      # 接受 H1 的上界
        self.log_b = math.log(beta / (1.0 - alpha))      # 接受 H0 的下界
        self.inc_success = math.log(p1 / p0)
        self.inc_failure = math.log((1.0 - p1) / (1.0 - p0))

    # -- 观测 ----------------------------------------------------------
    def update(self, success: bool) -> str:
        """观测一次成功/失败，返回 "accept" | "escalate" | "continue"。"""
        inc = self.inc_success if success else self.inc_failure
        self.llr = self.decay * self.llr + inc
        self.n += 1
        if self.llr >= self.log_a:
            return "accept"
        if self.llr <= self.log_b:
            return "escalate"
        return "continue"

    def reset(self) -> None:
        """清零，回到"没有证据"的初始状态（遗忘系数保留）。"""
        self.llr = 0.0
        self.n = 0

    # -- 观测辅助 ------------------------------------------------------
    @property
    def log_likelihood_ratio(self) -> float:
        return self.llr

    @property
    def decision(self) -> str:
        """不改状态，只看当前 llr 落在哪个区间。"""
        if self.llr >= self.log_a:
            return "accept"
        if self.llr <= self.log_b:
            return "escalate"
        return "continue"

    @property
    def half_life(self) -> float:
        """旧证据的半衰期（观测次数）。decay=1 时为正无穷。"""
        if self.decay >= 1.0:
            return math.inf
        return math.log(0.5) / math.log(self.decay)

    def to_dict(self) -> dict[str, Any]:
        return {"llr": self.llr, "n": self.n, "decision": self.decision,
                "decay": self.decay, "log_a": self.log_a, "log_b": self.log_b}


# -- 输出长度预估 -----------------------------------------------------------


def _messages(req: Any) -> list[Any]:
    msgs = getattr(req, "messages", None)
    return list(msgs) if msgs else []


def _content(msg: Any) -> str:
    return str(getattr(msg, "content", "") or "")


def _prompt_text(req: Any) -> str:
    """工件层用的完整提示文本（角色无关，与 ChatRequest.prompt_text 对齐）。"""
    text = getattr(req, "prompt_text", None)
    if isinstance(text, str):
        return text
    return "\n".join(_content(m) for m in _messages(req))


def _last_user_text(req: Any) -> str:
    users = [m for m in _messages(req) if str(getattr(m, "role", "")) == "user"]
    if users:
        return _content(users[-1])
    msgs = _messages(req)
    return _content(msgs[-1]) if msgs else ""


def _previous_assistant_len(req: Any) -> int:
    """最后一条 user 之前的最近一条 assistant 回复长度（0 = 没有）。"""
    msgs = _messages(req)
    last_user = -1
    for i in range(len(msgs) - 1, -1, -1):
        if str(getattr(msgs[i], "role", "")) == "user":
            last_user = i
            break
    start = last_user - 1 if last_user >= 0 else len(msgs) - 1
    for i in range(start, -1, -1):
        if str(getattr(msgs[i], "role", "")) == "assistant":
            return len(_content(msgs[i]))
    return 0


def _has_tool_context(req: Any) -> bool:
    if list(getattr(req, "tools", None) or []):
        return True
    for msg in _messages(req):
        if list(getattr(msg, "tool_calls", None) or []):
            return True
        if str(getattr(msg, "role", "")) == "tool":
            return True
    return False


def _hit(text: str, markers: tuple[str, ...]) -> bool:
    return any(m in text for m in markers)


def estimate_out_tokens(req: Any) -> int:
    """预估这次请求的输出 token 数（整数）。

    判据（按优先级从低到高覆盖，最高优先的是长文生成）：
        带工具上下文              → 96   （一次工具调用的参数 JSON）
        抽取类关键词              → 48   （几个字段的小 JSON）
        分类 / 是-否类关键词      → 8    （一个标签、一个 yes/no）
        长文生成关键词            → 160  （总结 / 详细 / 解释 / 分析 …）
        其余普通问答              → 64
    再叠加两条修正：
        * 上一条 assistant 回复 ≥400 字符且这次没有更明确的信号 → 96（续写长文）
        * `max_tokens` 只作为**上界** clamp：输出不可能超过它。
          反过来说，`max_tokens=4096` 不会把一句短问答抬成"非交互级"——
          这正是 dsh-ago 用 `max_tokens <= 256` 当代理时犯的错。
    """
    text = _last_user_text(req).lower()
    est = OUT_TOKENS_QA

    if _has_tool_context(req):
        est = OUT_TOKENS_TOOLS
    if _hit(text, _EXTRACT_MARKERS):
        est = OUT_TOKENS_EXTRACT
    if _hit(text, _SHORT_MARKERS):
        est = OUT_TOKENS_SHORT
    if _hit(text, _LONG_MARKERS):
        est = OUT_TOKENS_LONG

    if est == OUT_TOKENS_QA and _previous_assistant_len(req) >= CONTINUATION_MIN_CHARS:
        est = OUT_TOKENS_TOOLS

    cap = int(getattr(req, "max_tokens", 0) or 0)
    if cap > 0:
        est = max(1, min(est, cap))
    return int(est)


# -- 路由 ------------------------------------------------------------------

class Router:
    """唯一的路由实现：流式与非流式都调 `decide()`。

    优先级（高者先，顺序即代码顺序）：
        1. 工件层命中                  → artifact（µs、零云端）
        2. force == "local" / "cloud"  → 强制（force=cloud 需要云端可用）
        3. 无云端                      → local
        4. 预算耗尽 / 会话超预算        → local
        5. 省钱模式（≥90% 预算）且本地就绪 → local
        6. route_policy == "sprt" 且本地就绪且有云端
                                       → local + meta["needs_sprt_probe"]
                                         调用方先跑本地，再用 Sprt.update() 决定是否升级
        7. 预估输出 ≤ cfg.local_max_out_tokens 且本地就绪 → local
        8. 其余                        → cloud
    """

    def __init__(self, artifact_layer: Any = None, *, sprt: Sprt | None = None) -> None:
        """artifact_layer：任意有 `.resolve(text) -> obj(hit, label)` 的对象。
        sprt：序贯检验器；`decide()` 打出 needs_sprt_probe 后，调用方用它 update。
        """
        self.artifact_layer = artifact_layer
        self.sprt = sprt if sprt is not None else Sprt()

    # -- 第 0 层：确定性工件 -------------------------------------------
    def _artifact(self, req: Any) -> Any:
        layer = self.artifact_layer
        if layer is None:
            return None
        try:
            res = layer.resolve(_prompt_text(req))
        except Exception:  # noqa: BLE001 - 工件层故障绝不能拖垮路由
            return None
        if res is not None and getattr(res, "hit", False):
            return res
        return None

    def decide(self, req: Any, cfg: Any, *, local_ready: bool,
               has_cloud: bool, budget_exhausted: bool = False,
               budget_saving: bool = False, session_over: bool = False) -> RouteDecision:
        est = estimate_out_tokens(req)

        # 1. 工件层：确定性命中直接返回，µs 级、零云端。
        res = self._artifact(req)
        if res is not None:
            label = str(getattr(res, "label", "") or "")
            return RouteDecision(
                "artifact", f"工件命中：{label}",
                label=label, confidence=1.0, estimated_out_tokens=0,
                meta={"sources": list(getattr(res, "sources", None) or []),
                      "skill": str(getattr(res, "skill", "") or "")},
            )

        # 2. 显式强制。force=cloud 只在云端可用时才成立（否则落到第 3 条）。
        force = str(getattr(req, "force", "") or "").strip().lower()
        if force == "local":
            return RouteDecision("local", "force=local：调用方强制本地",
                                 estimated_out_tokens=est)
        if force == "cloud" and has_cloud:
            return RouteDecision("cloud", "force=cloud：调用方强制云端",
                                 estimated_out_tokens=est)

        # 3. 没有云端：只能本地。
        if not has_cloud:
            return RouteDecision("local", "无云端可用：只能本地",
                                 estimated_out_tokens=est)

        # 4. 预算硬约束：全局耗尽 / 本会话超预算 → 只允许本地。
        if budget_exhausted:
            return RouteDecision("local", "预算耗尽：只允许本地",
                                 estimated_out_tokens=est)
        if session_over:
            return RouteDecision("local", "会话预算耗尽：只允许本地",
                                 estimated_out_tokens=est)

        # 5. 省钱模式（已用 ≥90%）：本地能接就本地。
        if budget_saving and local_ready:
            return RouteDecision("local", "省钱模式（预算 ≥90%）：优先本地",
                                 estimated_out_tokens=est)

        # 6. SPRT 策略：先本地探测，再由调用方用 Sprt 决定是否升级。
        policy = str(getattr(cfg, "route_policy", "off") or "off").strip().lower()
        if policy == "sprt" and local_ready and has_cloud:
            return RouteDecision(
                "local", "SPRT 策略：先本地探测，再按序贯检验决定是否升级",
                estimated_out_tokens=est,
                meta={"needs_sprt_probe": True},
            )

        # 7. 按**预估输出长度**分诊（不是 max_tokens 代理）。
        limit = int(getattr(cfg, "local_max_out_tokens", 256) or 0)
        if est <= limit and local_ready:
            return RouteDecision(
                "local",
                f"预估输出 {est} tok ≤ 本地阈值 {limit} 且本地就绪",
                estimated_out_tokens=est,
            )

        # 8. 其余走云端。
        if not local_ready:
            return RouteDecision("cloud", f"本地未就绪（预估输出 {est} tok）",
                                 estimated_out_tokens=est)
        return RouteDecision(
            "cloud",
            f"预估输出 {est} tok > 本地阈值 {limit}：交给云端",
            estimated_out_tokens=est,
        )
