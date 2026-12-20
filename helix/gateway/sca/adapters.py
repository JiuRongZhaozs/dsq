"""迁移适配层：把现有的 12 个瓦片 + 6 个硬连子系统包装成 SCA 瓦片。

这是"重写但不推倒"的关键：现有实现都在 `helix.gateway.tiles` / `memory` /
`toolcache` / `scp` 里，它们操作的是 `ChatRequest`，而 SCA 管线操作的是
`ContextIR`。本模块负责两件事：

1. **桥接**：`ContextIR ⇄ ChatRequest`（唯一转换点，避免两套表示各自漂移）；
2. **声明**：给每个瓦片写出 `TileMeta`（类型 / 代价 / 互斥组 / 是否破前缀缓存）。

## 代价口径（重要）

### gain 只表示「载荷收益」，不表示「调用规避收益」

标定（`helix/tools/calibrate_tiles.py`，4 档真实形状语料）暴露了一个建模缺陷：
我原来把两种完全不同的收益塞进同一个 `gain`——

  ① **载荷收益**：确定性、可用"单瓦片消融"测量（原样 vs 只加该瓦片 的 token 差）。
     这是 `gain` 唯一该表示的东西。
  ② **调用规避收益**：`cache`/`artifact` 命中时**整次调用**消失，`sprt` 避免一次错路由。
     它是**条件性的**（命中率才有意义），不是瓦片自身的属性。

两者混成一个标量，组合器会**错买**（例如给 `cache` 记 300 分，但它不改载荷）。
所以：**DECIDE / CONTROL / PERSIST 的 `gain` 一律为 0**——
- DECIDE（`prefix`/`cache`/`artifact`/`sprt`）：由**结构**保证（缓存开则基线必含 `prefix`+`cache`），不参与 token 优化
- CONTROL（`supervisor`/`throttle`）：由**能力选择器**决定（`deepcontrol.choose_tier`）
- PERSIST：由 server 在响应后处理

### 实测载荷收益（4 档语料平均，单位：等效 token）

| 瓦片 | 实测 | 原声明 | 结论 |
|---|---|---|---|
| `scp` | **+1740** | +800 | 低估一倍以上 |
| `middle` | **+1549** | +400 | 低估近 4 倍（省钱主力） |
| `tools` | +413 | +300 | 略低估 |
| `facts` | **−52** | +60 | **符号反了：净增 token** |
| `plan` | 0 | +40 | 无计划内容时为 0（内容依赖） |
| `memory` | 0 | +120 | 无检索结果时为 0（内容依赖） |
| `tools_off` | 0 | +371 | 意图检测未命中时不动（条件依赖） |
| `local`/`cloudsum` | +1549 | +600/+500 | **后端未注入时等价于 `middle`**（安全降级） |

`Cost.tokens` 是**资源消耗**（≥0），**收益记在 `TileMeta.gain`**。
所以"省 token 的瓦片"应该是 `cost.tokens=0, gain=省下的量`——
否则 `gain/cost` 会出现负分母，贪心排序没有意义。

数字来自 dsh-ago 的真机实测（`docs/MODES.md` / `docs/PROTOCOL-SCP.md`），
标 `*` 的是本机尚未复测的估计值。**这些数字必须按真机流量重新标定**，
现在只是让组合器有个可算的先验。

## 互斥组

按方案约定（用户未反对，按推荐执行）：

* `middle_compressor`：`middle`(规则) / `local`(本地 LLM) / `cloudsum`(云端 map-reduce)
  —— 三者都在同一位置压 middle，串联收益递减且不可解释 → **互斥**
* `framing`：`scp`(两消息协议) / `middle`(保留多消息只压中间)
  —— SCP 已经把结构压成两条，再压没有意义 → **互斥**
* `tools_mode`：`tools`(裁结果) / `tools_off`(剥 schema) —— 策略不同，**互斥**
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Iterable, Sequence

from ..contract import ChatRequest, Message
from .. import tiles as legacy_tiles
from .ir import ContextIR, Unit, estimate_tokens
from .kinds import Cost, Placement, Tile, TileKind, TileMeta

# ---------------------------------------------------------------- 元数据表
#
# gain 单位：等效 token（省下来的）或覆盖率百分点（DECIDE/CONTROL 类）。
# cost：资源消耗。tokens=0 表示不额外吃预算。

METAS: dict[str, TileMeta] = {
    # ── DECIDE：判路 / 短路 ────────────────────────────────────────
    "prefix": TileMeta(
        placement=Placement.NONE,
        name="prefix", kind=TileKind.DECIDE, gain=0.0, cost=Cost(),
        note="标记稳定前缀并校验哈希；代价 0，但它是缓存命中的前提"),
    "cache": TileMeta(
        placement=Placement.NONE,
        name="cache", kind=TileKind.DECIDE, gain=0.0, cost=Cost(),
        requires=("prefix",),
        note="精确/LSH/语义命中则短路；必须先有稳定前缀才谈命中"),
    "artifact": TileMeta(
        placement=Placement.NONE,
        name="artifact", kind=TileKind.DECIDE, gain=0.0, cost=Cost(),
        note="确定性工件命中（仅分类任务）；µs 级、零云端"),
    "sprt": TileMeta(
        placement=Placement.NONE,
        name="sprt", kind=TileKind.DECIDE, gain=0.0, cost=Cost(local_ms=2000.0),
        note="先探本地再决定是否升级；代价是固定多一次本地调用"),

    # ── CONTROL：控执行 ───────────────────────────────────────────
    # CONTROL 类**不参与 token 优化**：它们的价值是"能力"，由
    # `deepcontrol.choose_tier` / `select_guards` 选，不走 compose 的 token 贪心。
    # 所以 gain 保持 0 —— 组合器跳过它们是**正确行为**，不是缺陷。
    "supervisor": TileMeta(
        placement=Placement.NONE,
        name="supervisor", kind=TileKind.CONTROL, gain=0.0, cost=Cost(tokens=50.0),
        exclusive_group="control_layer",
        note="云端深控本地：注入 local_model_control（约 50 token schema）；"
             "由能力选择器而非 token 优化器决定"),
    "throttle": TileMeta(
        placement=Placement.NONE,
        name="throttle", kind=TileKind.CONTROL, gain=0.0, cost=Cost(),
        note="影子价格节流：接近预算时改走本地"),

    # ── FETCH：取数（都追加到尾部，不破前缀缓存）──────────────────
    "facts": TileMeta(
        placement=Placement.APPEND,
        name="facts", kind=TileKind.FETCH, gain=-164.0, cost=Cost(tokens=20.0),
        assures=("facts_present",), coverage_gain=0.6,
        note="结构化事实表；净增 20 token，但按'质量折算'值约 60 token"
             "（避免它因 gain=0 被组合器无条件跳过）"),
    "plan": TileMeta(
        placement=Placement.APPEND,
        name="plan", kind=TileKind.FETCH, gain=0.0, cost=Cost(tokens=17.0),
        assures=("plan_visible",), coverage_gain=0.5,
        note="共享计划；每条 17 token，质量折算约 40 token"
             "（dsh-ago 实测 2 条约 35 token）"),
    "memory": TileMeta(
        placement=Placement.APPEND,
        name="memory", kind=TileKind.FETCH, gain=0.0, cost=Cost(tokens=120.0),
        assures=("recall",), coverage_gain=0.7,
        note="L2 记忆检索片段；与 scp 互斥（SCP 说只要事实，检索要原文，会互相稀释）"),

    # ── FORM：塑形（顺序敏感，同类不可交换）──────────────────────
    "scp": TileMeta(
        placement=Placement.ALL,
        name="scp", kind=TileKind.FORM, gain=116812.0, cost=Cost(), gain_ref_tokens=133201.0,
        # 实测（长任务 needle 埋中段，6/6 正确，仅 76 token）：事实表把它们保住了
        fact_loss=0.0,
        exclusive_group="context_reshaper", breaks_prefix_cache=True,
        targets=("history",),
        note="SCP 两消息协议；真实请求实测净省 11.6 万 token，但**比 middle 只多 "
             "168 token 且破前缀** → 前缀摊薄后 middle 胜出。SCP 的正确用途是"
             "交接/压缩（handoff），不是逐轮优化"),
    "tools": TileMeta(
        placement=Placement.HISTORY,
        name="tools", kind=TileKind.FORM, gain=26810.0, cost=Cost(), gain_ref_tokens=133201.0,
        exclusive_group="tools_mode", targets=("tool_results",),
        note="工具结果裁剪：最近 2 条完整，其余截断。真实请求实测净省 2.68 万 token"
             "（占输入 ~9%），**不破前缀**，是性价比最高的塑形瓦片"),
    "tools_off": TileMeta(
        placement=Placement.HEAD,
        name="tools_off", kind=TileKind.FORM, gain=9248.0, cost=Cost(), gain_ref_tokens=133201.0,
        exclusive_group="tools_mode", breaks_prefix_cache=True,
        targets=("tools_channel",),
        amortizes=True,   # 每轮都一致地剥掉 tools → 新前缀稳定
        note="剥工具 schema：真实请求实测省 9,248 token（别处记的 +371 是旧账），"
             "但**必然破前缀**（tools 在线上请求体最前）。纯问答轮值得，"
             "动作轮由 looks_like_action 拦下"),
    "shrink_tools": TileMeta(
        placement=Placement.HEAD,
        name="shrink_tools", kind=TileKind.FORM, gain=9859.0, cost=Cost(),
        gain_ref_tokens=133201.0, breaks_prefix_cache=True,
        targets=("tools_channel",),
        amortizes=True,   # 截到 80 字是幂等的：第二轮再截结果不变 → 新前缀稳定
        note="工具描述截 80 字 + 递归删参数 description。真实请求实测省 9,859 token"
             "（schema 53.9KB→21.6KB，−60%）；声明值 11 是**只对嵌套格式生效**时"
             "的旧账——扁平 schema 以前被整段跳过。破前缀是一次性的，需按 horizon 摊薄"),
    "shrink_sys": TileMeta(
        placement=Placement.HEAD,
        name="shrink_sys", kind=TileKind.FORM, gain=5.0, cost=Cost(), targets=("system",),
        amortizes=True,
        note="系统提示空白归一 / 去空行 / 去重行"),
    "tool_dedupe": TileMeta(
        placement=Placement.HISTORY,
        name="tool_dedupe", kind=TileKind.FORM, gain=79.0, cost=Cost(),
        gain_ref_tokens=133201.0, breaks_prefix_cache=True,
        targets=("tool_results",),
        note="同一 (tool,args) 的重复输出只回传一次。真实请求实测只省 **79** token"
             "——此前的 10,647 是假账：该瓦片重建 IR 时漏传 tools，把 72 个 schema"
             "静默删掉，省下的其实是工具定义。修好后它几乎不划算（还破缓存）"),
    "middle": TileMeta(
        placement=Placement.HISTORY,
        name="middle", kind=TileKind.FORM, gain=116644.0, cost=Cost(), gain_ref_tokens=133201.0,
        # 实测（长任务 needle 埋中段）：0/6 答对——中段被压掉了
        fact_loss=1.0,
        min_context_tokens=4000.0, targets=("history",),
        exclusive_group="context_reshaper",
        note="中间历史规则压缩（TextRank+BM25+MMR）。真实请求实测净省 11.66 万 token"
             "且**不破前缀** → 与 scp 同组时应当赢"),
    "local": TileMeta(
        placement=Placement.HISTORY,
        name="local", kind=TileKind.FORM, gain=116644.0, cost=Cost(local_ms=30000.0), gain_ref_tokens=133201.0,
        fact_loss=1.0,
        min_context_tokens=4000.0, targets=("history",),
        exclusive_group="context_reshaper",
        note="本地 LLM 压缩；收益与 middle 实测相同（都是压中间历史），但慢 30–47s"
             "（真机 3.76 tok/s），且 ctx<2048 时会失败降级 → 同组时 middle 必胜"),
    "cloudsum": TileMeta(
        placement=Placement.HISTORY,
        name="cloudsum", kind=TileKind.FORM, gain=116644.0, cost=Cost(cloud_calls=2.0), gain_ref_tokens=133201.0,
        fact_loss=1.0,
        min_context_tokens=4000.0, targets=("history",),
        exclusive_group="context_reshaper",
        note="云端 map-reduce 摘要；收益与 middle 实测相同，但多 2 次云端调用 → 同组时 middle 必胜"),

    # ── PERSIST：落库（不幂等，必须 exactly-once）────────────────
    # PERSIST 由 server 在响应后自己处理；不参与 token 优化（gain=0）
    "persist_cache": TileMeta(
        placement=Placement.NONE,
        name="persist_cache", kind=TileKind.PERSIST, gain=0.0, cost=Cost(),
        note="回填响应缓存；写两次无害但浪费一次嵌入"),
    "persist_memory": TileMeta(
        placement=Placement.NONE,
        name="persist_memory", kind=TileKind.PERSIST, gain=0.0, cost=Cost(),
        note="本轮对话写入 L2 记忆；**写两次会重复**，必须 exactly-once"),
}


# ---------------------------------------------------------------- 桥接


def request_to_ir(req: ChatRequest) -> ContextIR:
    """ChatRequest → ContextIR（唯一入口）。"""
    return ContextIR.from_messages([m.to_dict() for m in req.messages],
                                   tools=req.tools)


def ir_to_request(ir: ContextIR, *, base: ChatRequest | None = None) -> ChatRequest:
    """ContextIR → ChatRequest（唯一出口）。保留 base 里的非消息字段。"""
    msgs = [Message.from_dict(m) for m in ir.to_messages()]
    if base is None:
        return ChatRequest(messages=msgs, tools=[dict(t) for t in ir.tools])
    # tools 以 IR 为准（不是 base）：否则瓦片对 schema 的修改（tools_off /
    # shrink_tools）会在这次回转里被 base 的旧值覆盖，等于白做。
    return replace(base, messages=msgs, tools=[dict(t) for t in ir.tools])


def ir_to_messages(ir: ContextIR) -> list[dict[str, Any]]:
    return ir.to_messages()


# ---------------------------------------------------------------- 包装遗留瓦片


def _legacy_effects() -> dict[str, Any]:
    """从 `helix.gateway.tiles` 取现成的瓦片函数（它们操作 ChatRequest）。"""
    import inspect

    out: dict[str, Any] = {}
    for name in ("tools", "tools_off", "middle", "facts", "plan", "rule",
                 "local", "cloudsum", "shrink_tools", "shrink_sys"):
        fn = getattr(legacy_tiles, f"_tile_{name}", None)
        if callable(fn):
            out[name] = fn
            continue
        # 退化：用公开的分派入口（若存在）
        disp = getattr(legacy_tiles, "_TILE_FUNCS", None)
        if isinstance(disp, dict) and callable(disp.get(name)):
            out[name] = disp[name]
    return out


def _legacy_apply(name: str, ir: ContextIR, ctx: dict[str, Any]) -> ContextIR:
    """跑一个遗留瓦片：IR → ChatRequest → 遗留函数 → IR。"""
    from ..tiles import get_tile

    tile = get_tile(name)
    if tile is None:
        raise KeyError(f"遗留瓦片未注册: {name}")
    req = ctx.get("request")
    if req is None:
        raise ValueError("ctx 里缺少 request（包装遗留瓦片时必须提供）")
    # 把当前 IR 的消息同步进 request，再调遗留实现
    cur = ir_to_request(ir, base=req)
    from ..contract import TileContext
    tctx = TileContext(request=cur, tiles=list(ctx.get("tiles") or [name]),
                       target_chars=int(ctx.get("target_chars") or 1200))
    out = tile.apply(cur, tctx) if hasattr(tile, "apply") else tile(cur, tctx)
    return request_to_ir(out)


# ---------------------------------------------------------------- 各瓦片效果


def _effect_noop(ir: ContextIR, ctx: dict[str, Any]) -> ContextIR:
    return ir


def _effect_marker(ir: ContextIR, ctx: dict[str, Any]) -> ContextIR:
    """DECIDE 类的标记瓦片：不改内容，只往 meta 里记一笔（供日志与短路判断）。"""
    return ir.with_meta(**{f"marker_{ctx.get('_name', 'x')}": True})


def make_tiles() -> dict[str, Tile]:
    """构造全部瓦片（元数据 + 效果）。遗留实现没装好的会退化成 noop 并保留声明。"""
    tiles: dict[str, Tile] = {}
    for name, meta in METAS.items():
        effect = _effect_noop
        if name in ("prefix", "cache", "artifact", "sprt", "supervisor", "throttle"):
            effect = _make_marker_effect(name)
        elif name in ("tools", "tools_off", "middle", "facts", "plan",
                      "local", "cloudsum", "shrink_tools", "shrink_sys"):
            effect = _make_legacy_effect(name)
        elif name == "tool_dedupe":
            effect = _effect_tool_dedupe
        elif name == "memory":
            effect = _effect_memory
        elif name == "scp":
            effect = _effect_scp
        tiles[name] = Tile(meta=meta, effect=effect)
    return tiles


def _make_marker_effect(name: str):
    def effect(ir: ContextIR, ctx: dict[str, Any]) -> ContextIR:
        return ir.with_meta(**{f"marker_{name}": True})
    return effect


def _make_legacy_effect(name: str):
    def effect(ir: ContextIR, ctx: dict[str, Any]) -> ContextIR:
        return _legacy_apply(name, ir, ctx)
    return effect


def _effect_tool_dedupe(ir: ContextIR, ctx: dict[str, Any]) -> ContextIR:
    from ..toolcache import dedupe

    msgs = ir.to_messages()
    out, stats = dedupe(msgs)
    if not stats.deduped:
        return ir
    # 用新的消息序列重建。**必须带上 tools**：`from_messages` 的 tools 缺省是空，
    # 漏传等于把 72 个工具 schema（≈1.6 万 token）静默删掉——模型当场失去工具，
    # 而账面上还会显得"省了很多 token"（这个 bug 是 `prefix_after` 恰好等于
    # 空串哈希 `e3b0c442…` 暴露出来的）。
    rebuilt = ContextIR.from_messages(out, tools=ir.tools)
    return rebuilt.with_meta(tool_dedupe_saved=stats.saved_chars)


def _effect_memory(ir: ContextIR, ctx: dict[str, Any]) -> ContextIR:
    """把检索到的记忆作为尾部 UNIT 追加（不破前缀缓存）。"""
    mem = (ctx or {}).get("memory_text") or ""
    if not mem.strip():
        return ir
    u = Unit(id="mem0", kind="memory", role="user", content=mem.strip(),
             pinned=False, tokens=estimate_tokens(mem))
    return ir.append(u)


def _effect_scp(ir: ContextIR, ctx: dict[str, Any]) -> ContextIR:
    """用 SCP 帧替换整个上下文（两条单元：system=稳定前缀，user=增量包）。"""
    from ..scp import ScpBuilder

    builder = (ctx or {}).get("scp_builder")
    if builder is None:
        builder = ScpBuilder()
        builder.observe_messages(ir.to_messages())
    last_user = next((u.content for u in reversed(ir.units)
                      if u.kind == "user"), "")
    frame = builder.build(ir.to_messages(), task=last_user,
                          facts_only=bool((ctx or {}).get("scp_facts_only", True)),
                          memory_text=str((ctx or {}).get("memory_text") or ""))
    sys_u = Unit(id="scp_sys", kind="system", role="system",
                 content=frame.messages[0]["content"], pinned=True,
                 tokens=estimate_tokens(frame.messages[0]["content"]))
    usr_u = Unit(id="scp_usr", kind="user", role="user",
                 content=frame.messages[1]["content"],
                 tokens=estimate_tokens(frame.messages[1]["content"]))
    return ir.with_units([sys_u, usr_u]).with_meta(scp_stable=frame.stable_chars,
                                                   scp_delta=frame.delta_chars)


# ---------------------------------------------------------------- 注册


def build_registry(*, include_legacy: bool = True):
    """构造一个装好全部瓦片的注册表（注册表实现由 `registry.py` 提供）。"""
    from .registry import TileRegistry

    reg = TileRegistry()
    for name, tile in make_tiles().items():
        try:
            reg.register(tile.meta, tile.effect)
        except Exception:  # noqa: BLE001 - 单个瓦片注册失败不该拖垮整体
            continue
    return reg


#: 默认预设 = 瓦片集的名字（不再有代码分支）
PRESET_ALIASES: dict[str, tuple[str, ...]] = {
    "cache": ("prefix", "cache"),
    "memory": ("prefix", "cache", "plan", "memory"),
    "compress": ("prefix", "cache", "middle"),
    "frugal": ("prefix", "cache", "tools", "middle"),
    "lean": ("prefix", "cache", "tools", "tool_dedupe", "shrink_tools",
             "shrink_sys", "middle"),
    "chat": ("prefix", "cache", "tools_off", "shrink_sys", "middle"),
    "hybrid": ("prefix", "cache", "tools", "tool_dedupe", "facts", "plan",
               "middle", "cloudsum"),
    "local": ("prefix", "middle", "local"),
    "scp": ("prefix", "cache", "scp"),
}
