"""网关接口契约 —— 三个并行模块共用的唯一类型来源。

设计原则（与 dsh-ago 的差异，逐条对应我逐行读出来的问题）：

  1. **单一路由**：`router.decide()` 同时服务流式与非流式。
     dsh-ago 有两份路由（`decide` / `routeImpl`），流式那份绕过了 Router/SPRT/bandit
     —— 最聪明的三层在最主要的流量上没生效。
  2. **顺序可配的瓦片**：`tiles.run_pipeline()` 按配置顺序执行，不是硬编码。
     dsh-ago 的 `applyTiles` 顺序写死在函数里，`custom` 只能选子集不能排序。
  3. **缓存自带向量**：`CacheEntry.vec` 在写入时算好，读时不重算。
     dsh-ago 每次未命中要 2N 次 HTTP 嵌入调用（N=cacheMax=32 → 64 次）。
  4. **SPRT 带遗忘**：`Sprt.update()` 内部衰减。
     dsh-ago 的 llr 永不归零，连续 5 次成功就永久 ACCEPT_LOCAL。
  5. **工件层是第 0 层**：确定性规则命中直接返回，µs 级、零云端。
     dsh-ago 完全没有这一层。

本文件只放**类型与协议**，不放实现。各模块只能导入本文件与其他模块的公开函数，
不许互相 import 内部细节。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence

# ---------------------------------------------------------------- 请求/响应

Role = str  # "system" | "user" | "assistant" | "tool"


@dataclass
class Message:
    role: Role
    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_call_id: str = ""
    name: str = ""

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"role": self.role, "content": self.content}
        if self.tool_calls:
            d["tool_calls"] = self.tool_calls
        if self.tool_call_id:
            d["tool_call_id"] = self.tool_call_id
        if self.name:
            d["name"] = self.name
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Message":
        return cls(
            role=str(d.get("role") or "user"),
            content=str(d.get("content") or ""),
            tool_calls=list(d.get("tool_calls") or []),
            tool_call_id=str(d.get("tool_call_id") or ""),
            name=str(d.get("name") or ""),
        )


@dataclass
class ChatRequest:
    """一次 chat/completions 请求（只保留网关关心的字段）。"""

    messages: list[Message]
    model: str = ""
    max_tokens: int = 256
    temperature: float = 0.0
    stream: bool = False
    # 网关扩展字段（非 OpenAI 标准）
    force: str = ""            # "" | "local" | "cloud"
    session: str = "default"
    cache: bool = False        # 显式开启精确/语义缓存
    offload: str = ""          # "" | "summarize"
    #: 技能标签。设为 "classify" 时允许工件层（确定性分类器）短路；
    #: 留空则只有 system prompt 明确要求分类时才允许。
    skill: str = ""
    tools: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ChatRequest":
        return cls(
            messages=[Message.from_dict(m) for m in (d.get("messages") or [])],
            model=str(d.get("model") or ""),
            max_tokens=int(d.get("max_tokens") or 256),
            temperature=float(d.get("temperature") or 0.0),
            stream=bool(d.get("stream")),
            force=str(d.get("force") or ""),
            session=str(d.get("session") or d.get("user") or "default"),
            cache=bool(d.get("cache")),
            offload=str(d.get("offload") or ""),
            skill=str(d.get("skill") or ""),
            tools=list(d.get("tools") or []),
        )

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "messages": [m.to_dict() for m in self.messages],
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "stream": self.stream,
        }
        if self.model:
            d["model"] = self.model
        if self.tools:
            d["tools"] = self.tools
        for k in ("force", "cache", "offload", "skill"):
            v = getattr(self, k)
            if v:
                d[k] = v
        d["session"] = self.session
        return d

    @property
    def prompt_text(self) -> str:
        return "\n".join(m.content for m in self.messages)

    @property
    def total_chars(self) -> int:
        return sum(len(m.content) for m in self.messages)


@dataclass
class ChatResponse:
    """网关返回：要么透传上游原始 JSON，要么是网关自己的错误对象。"""

    ok: bool
    body: dict[str, Any] = field(default_factory=dict)
    routed: str = ""            # "artifact" | "local" | "cloud" | "cache" | "fallback:local" | ...
    cached: bool = False
    latency_ms: float = 0.0
    error: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        if not self.ok:
            out: dict[str, Any] = {"ok": False, "error": self.error,
                                   "_routed": self.routed}
            # 失败也要透出 meta：像"上下文覆盖不足拒发"这种情况，缺哪项能力
            # 恰恰在错误对象里最该被看到（早期这里直接丢掉了 meta）。
            if self.meta:
                out["_meta"] = self.meta
            return out
        out = dict(self.body)
        out["_routed"] = self.routed
        if self.cached:
            out["_cached"] = True
        if self.meta:
            out["_meta"] = self.meta
        return out


# ---------------------------------------------------------------- 路由

@dataclass
class RouteDecision:
    target: str                 # "artifact" | "local" | "cloud"
    reason: str
    label: str = ""             # artifact 命中时的判定标签
    confidence: float = 0.0
    estimated_out_tokens: int = 0
    meta: dict[str, Any] = field(default_factory=dict)   # 例如 needs_sprt_probe

    def to_dict(self) -> dict[str, Any]:
        return {"target": self.target, "reason": self.reason,
                "label": self.label, "confidence": self.confidence,
                "estimated_out_tokens": self.estimated_out_tokens,
                "meta": self.meta}


# ---------------------------------------------------------------- 瓦片

@dataclass
class TileContext:
    """瓦片管线的输入输出上下文（避免每步都复制整个 request）。"""

    request: ChatRequest
    tiles: Sequence[str]
    target_chars: int = 1200
    stats: dict[str, Any] = field(default_factory=dict)


class Tile(Protocol):
    """一个能力瓦片：输入 ChatRequest，输出（可能被改写的）ChatRequest。"""

    name: str

    def apply(self, req: ChatRequest, ctx: TileContext) -> ChatRequest: ...


#: 12 种能力瓦片（与 dsh-ago 对齐，名称不改，便于对照）
#:
#: **瓦片是唯一的原语**：模式不存在，模式只是命名过的瓦片集合（见 PRESET_TILES）。
#: 因此这里是"内置瓦片"，运行时可 register 更多——不要把它当成封闭枚举。
TILE_NAMES: tuple[str, ...] = (
    "prefix", "cache", "tools", "tools_off", "middle", "facts",
    "plan", "rule", "local", "cloudsum", "shrink_tools", "shrink_sys",
)


@dataclass(frozen=True)
class TileCost:
    """一个瓦片的代价画像 —— "自由组合"能成立的前提就是这个表。

    没有代价表，"自由组合"就退化成拍脑袋；有了它，选瓦片就是一个
    带约束的优化问题（见 tiles.compose）。

    字段取值来自 dsh-ago 的真机实测（docs/MODES.md）：
      * `tools_off` 账面省 371 token，但**打破前缀缓存**（命中率 81%→0），
        等效成本 731 反而高于 lean 的 296 —— 所以 `breaks_prefix_cache=True`
        的瓦片必须被重罚。
      * `prefix` 代价为 0 但收益最大（保住 81% 的前缀缓存命中）。
    """

    name: str
    saves_tokens: int = 0          # 账面可省的 token（估）
    breaks_prefix_cache: bool = False   # 是否破坏云端前缀缓存（等价于放弃 10x 折扣）
    local_seconds: float = 0.0     # 本地耗时（0 = 不占本地算力）
    cloud_calls: int = 0           # 额外云端调用次数
    quality_risk: float = 0.0      # 0..1，信息损失风险
    note: str = ""


#: 内置瓦片代价表（数字取自 dsh-ago 的真机记录，未重新实测，故列为"参考值"）
TILE_COSTS: dict[str, TileCost] = {
    "prefix":       TileCost("prefix", 0, False, 0.0, 0, 0.0, "保住前缀缓存的前提，代价 0"),
    "cache":        TileCost("cache", 0, False, 0.0, 0, 0.0, "精确/近似/语义缓存"),
    "tools":        TileCost("tools", 300, False, 0.0, 0, 0.05, "工具结果裁剪，agent 场景最大浪费点"),
    "tools_off":    TileCost("tools_off", 371, True, 0.0, 0, 0.15, "剥工具 schema，但打破前缀缓存"),
    "middle":       TileCost("middle", 400, False, 0.0, 0, 0.25, "中间历史压缩"),
    "facts":        TileCost("facts", -20, False, 0.0, 0, 0.02, "事实表，反而多 20 token"),
    "plan":         TileCost("plan", -17, False, 0.0, 0, 0.02, "共享计划，每条多 17 token"),
    "rule":         TileCost("rule", 200, False, 0.0, 0, 0.10, "TextRank+BM25+MMR，0 云成本"),
    "local":        TileCost("local", 600, False, 30.0, 0, 0.20, "本地 LLM 压缩，省 70–87% 但慢 30–47s"),
    "cloudsum":     TileCost("cloudsum", 500, False, 0.0, 2, 0.15, "云端 map-reduce 摘要"),
    "shrink_tools": TileCost("shrink_tools", 11, False, 0.0, 0, 0.0, "工具描述截断+删参数 description"),
    "shrink_sys":   TileCost("shrink_sys", 5, False, 0.0, 0, 0.0, "系统提示去空白去重"),
}

#: 云端前缀缓存命中时的计价折扣（DeepSeek 规则：命中部分按 1/10 计）
PREFIX_CACHE_DISCOUNT = 0.1

#: 9 个预设 = 9 组瓦片（取自 dsh-ago README/docs/MODES.md，未改语义）
PRESET_TILES: dict[str, tuple[str, ...]] = {
    "cache":    ("prefix", "cache"),
    "memory":   ("prefix", "cache", "plan"),
    "compress": ("prefix", "cache", "middle", "rule"),
    "frugal":   ("prefix", "cache", "middle", "tools", "rule"),
    "lean":     ("prefix", "cache", "tools", "middle", "shrink_tools", "shrink_sys", "rule"),
    "chat":     ("prefix", "cache", "shrink_sys", "tools_off", "middle", "rule"),
    "hybrid":   ("prefix", "cache", "middle", "tools", "facts", "plan", "rule", "local", "cloudsum"),
    "local":    ("prefix", "middle", "rule", "local"),
}

#: 执行顺序约束：这些瓦片有严格的先后（前者必须早于后者）。
#: dsh-ago 把这个顺序写死在 applyTiles 里；我们把它变成**可校验的偏序**：
#: 配置的顺序不满足偏序时，pipeline 会告警并纠正，而不是静默出错。
TILE_ORDER_CONSTRAINTS: tuple[tuple[str, str], ...] = (
    ("tools_off", "tools"),      # 先判断要不要工具，再裁工具结果
    ("shrink_tools", "tools"),   # 先精简 schema，再裁结果
    ("shrink_sys", "middle"),    # 先把 system 压干净，再压历史
    ("tools", "middle"),         # 先裁工具输出，再压中间历史
    ("middle", "facts"),         # 先压历史，再补事实表
    ("middle", "plan"),          # 计划必须在最后（尾部追加，保前缀缓存）
)


# ---------------------------------------------------------------- 统计

@dataclass
class GatewayStats:
    """对外暴露的计数器（键名与 dsh-ago 的 /llm/gateway/stats 尽量对齐）。"""

    local_count: int = 0
    cloud_count: int = 0
    artifact_count: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    semantic_hits: int = 0
    semantic_rejected: int = 0
    fallback_count: int = 0
    #: 上游返回**空内容**被重试的次数（provider 偶发空回复，不是网关的错）
    empty_retry_count: int = 0
    #: 因"推理 token 吃光 max_tokens"而自动放大后的新上限（0 = 没发生）
    max_tokens_raised: int = 0
    guard_blocked: int = 0
    last_decision: str = "none"
    last_mode: str = ""
    last_tiles: str = ""
    last_reason: str = ""
    last_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)
