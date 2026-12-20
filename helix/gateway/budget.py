"""预算账本：整数微美元 + prompt cache 命中按 1/10 计价 + 令牌桶。

对应 dsh-ago 的两个真问题（`helix/gateway/contract.py` 设计原则之外的细节）：

1. **prompt cache 命中按 1/10 计价**（LlmGateway.kt 943–948 行）。DeepSeek 的
   context caching 对命中部分只收约 1/10 的输入价。dsh-ago 只在
   `accountCloud()` 里做了一次，但会话统计用的是 `LongArray` 存 `usd * 1e6` 的
   **浮点乘法再截断**（`(usd * 1e6).toLong()`），逐笔截断会往一个方向漂。
   这里全程用**整数微美元**：每笔先算成整数 micro-USD 再累加，展示时才除以 1e6。

2. **预算阈值语义与 dsh-ago 的 `refreshBudgetFlags()` 对齐**：
   `pct = max(token_pct, usd_pct, wall_pct)`；`pct >= 1.0` → exhausted（只允许本地），
   `0.9 <= pct < 1.0` → saving（优先本地）。会话级阈值独立计一份。

单价单位：`price_in_per_m` / `price_out_per_m` 是 **USD / 百万 token**；
换算成微美元时，1 token 的价格恰好等于 `price_*_per_m` 微美元
（例如 0.27 USD/M = 0.27 µ$/token），所以整数化只需要一次 `round`。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

#: 1 USD = 1_000_000 微美元。
MICRO_PER_USD = 1_000_000

#: prompt cache 命中的输入按 1/10 计价（DeepSeek context caching 的实际规则）。
CACHE_HIT_PRICE_FACTOR = 0.1

#: 已用比例达到此值进入"省钱模式"。
SAVING_RATIO = 0.9

#: 已用比例达到此值视为耗尽。
EXHAUSTED_RATIO = 1.0

#: 令牌桶容量 = tokens_per_min * 此系数。
BUCKET_CAPACITY_FACTOR = 2.0


@dataclass
class BudgetState:
    """某一刻的预算视图。金额一律由整数微美元折算，不参与累加。"""

    exhausted: bool = False
    saving: bool = False
    used_tokens: int = 0
    used_usd: float = 0.0
    used_wall_ms: int = 0
    session_tokens: int = 0
    session_usd: float = 0.0
    #: 本会话单独看是否已超预算（全局 exhausted 之外的更细视图）
    session_over: bool = False


class Budget:
    """预算账本。

    - `account()` 记一笔用量，返回本次花费（USD，float，仅用于展示/日志）。
    - `state()` 给路由用的 flags（global 与 session 合并取更紧者）。
    - `bucket_allow()` 令牌桶，容量 = tokens_per_min*2、速率 = tokens_per_min；
      `tokens_per_min <= 0` 表示不限速（永远放行）。
    """

    def __init__(self, cfg: Any, *, clock: Any = None) -> None:
        self.cfg = cfg
        self.budget_tokens = int(getattr(cfg, "budget_tokens", 0) or 0)
        self.budget_micro = int(round(float(getattr(cfg, "budget_usd", 0.0) or 0.0) * MICRO_PER_USD))
        self.budget_wall_ms = int(getattr(cfg, "budget_wall_ms", 0) or 0)
        self.price_in_per_m = float(getattr(cfg, "price_in_per_m", 0.0) or 0.0)
        self.price_out_per_m = float(getattr(cfg, "price_out_per_m", 0.0) or 0.0)
        self.tokens_per_min = max(0, int(getattr(cfg, "tokens_per_min", 0) or 0))

        self._clock = clock or time.time

        self._used_tokens = 0
        self._used_micro = 0
        self._used_wall_ms = 0
        self._sessions: dict[str, list[int]] = {}   # session -> [tokens, micro, wall_ms]
        self._cached_prompt_tokens = 0
        self._cache_discount_micro = 0

        self._bucket_capacity = self.tokens_per_min * BUCKET_CAPACITY_FACTOR
        self._bucket_tokens = self._bucket_capacity
        self._bucket_last_ms = self._now_ms()

    # -- 时间 ----------------------------------------------------------
    def _now_ms(self) -> float:
        return float(self._clock()) * 1000.0

    # -- 计价 ----------------------------------------------------------
    def _price_micro(self, miss_tokens: int, hit_tokens: int, completion_tokens: int) -> int:
        """一笔花费的整数微美元。命中部分按 1/10 计价，全程整数化一次。"""
        pin = self.price_in_per_m
        pout = self.price_out_per_m
        raw = (miss_tokens * pin
               + hit_tokens * pin * CACHE_HIT_PRICE_FACTOR
               + completion_tokens * pout)
        return int(round(raw))

    def account(self, *, prompt_tokens: int = 0, completion_tokens: int = 0,
                cache_hit_tokens: int = 0, wall_ms: int = 0,
                session: str = "default") -> float:
        """记一笔云端用量，返回本次 USD。

        `cache_hit_tokens` 不能超过 `prompt_tokens`（多的部分按未命中算，
        免得账单出现负的 miss）。语义与 dsh-ago `accountCloud()` 一致：
        命中部分 * 1/10 输入价 + 未命中部分 * 输入价 + 完成 * 输出价。
        """
        pt = max(0, int(prompt_tokens or 0))
        ct = max(0, int(completion_tokens or 0))
        hit = max(0, int(cache_hit_tokens or 0))
        hit = min(hit, pt)
        miss = pt - hit
        wall = max(0, int(wall_ms or 0))
        key = str(session or "default") or "default"

        micro = self._price_micro(miss, hit, ct)
        self._used_tokens += pt + ct
        self._used_micro += micro
        self._used_wall_ms += wall
        bucket = self._sessions.setdefault(key, [0, 0, 0])
        bucket[0] += pt + ct
        bucket[1] += micro
        bucket[2] += wall

        if hit:
            self._cached_prompt_tokens += hit
            saved = self._price_micro(hit, 0, 0) - self._price_micro(0, hit, 0)
            self._cache_discount_micro += max(0, saved)

        return micro / MICRO_PER_USD

    # -- 状态 ----------------------------------------------------------
    def _pct(self, used: int, budget: int) -> float:
        return (used / budget) if budget > 0 else 0.0

    def _combined_pct(self, key: str | None) -> float:
        pct = max(
            self._pct(self._used_tokens, self.budget_tokens),
            self._pct(self._used_micro, self.budget_micro),
            self._pct(self._used_wall_ms, self.budget_wall_ms),
        )
        if key is not None:
            sess = self._sessions.get(key)
            if sess is not None:
                pct = max(
                    pct,
                    self._pct(sess[0], self.budget_tokens),
                    self._pct(sess[1], self.budget_micro),
                    self._pct(sess[2], self.budget_wall_ms),
                )
        return pct

    def state(self, session: str = "default") -> BudgetState:
        """当前预算视图：exhausted/saving 取 global 与会话中更紧的那个。"""
        key = str(session or "default") or "default"
        pct = self._combined_pct(key)
        sess = self._sessions.get(key, [0, 0, 0])
        return BudgetState(
            exhausted=pct >= EXHAUSTED_RATIO,
            saving=SAVING_RATIO <= pct < EXHAUSTED_RATIO,
            used_tokens=self._used_tokens,
            used_usd=self._used_micro / MICRO_PER_USD,
            used_wall_ms=self._used_wall_ms,
            session_tokens=sess[0],
            session_usd=sess[1] / MICRO_PER_USD,
            session_over=self.session_over(key),
        )

    def session_over(self, session: str = "default") -> bool:
        """只按本会话用量判断是否超预算（与全局状态分开暴露）。"""
        key = str(session or "default") or "default"
        sess = self._sessions.get(key)
        if sess is None:
            return False
        return max(
            self._pct(sess[0], self.budget_tokens),
            self._pct(sess[1], self.budget_micro),
            self._pct(sess[2], self.budget_wall_ms),
        ) >= EXHAUSTED_RATIO

    # -- 观测辅助 ------------------------------------------------------
    @property
    def used_tokens(self) -> int:
        return self._used_tokens

    @property
    def used_micro_usd(self) -> int:
        return self._used_micro

    @property
    def used_usd(self) -> float:
        return self._used_micro / MICRO_PER_USD

    @property
    def used_wall_ms(self) -> int:
        return self._used_wall_ms

    @property
    def cached_prompt_tokens(self) -> int:
        return self._cached_prompt_tokens

    @property
    def cache_discount_usd(self) -> float:
        return self._cache_discount_micro / MICRO_PER_USD

    def session_usage(self, session: str = "default") -> tuple[int, float, int]:
        """(tokens, usd, wall_ms) 的会话用量。"""
        key = str(session or "default") or "default"
        sess = self._sessions.get(key, [0, 0, 0])
        return sess[0], sess[1] / MICRO_PER_USD, sess[2]

    # -- 令牌桶 --------------------------------------------------------
    def bucket_allow(self, tokens: int, *, now_ms: float | None = None) -> bool:
        """令牌桶：容量 = tokens_per_min*2，速率 = tokens_per_min / 分钟。

        `tokens_per_min <= 0` 视为不限速，永远返回 True。
        放行失败不扣桶（与常见令牌桶一致）。
        """
        need = max(0, int(tokens or 0))
        if self.tokens_per_min <= 0:
            return True
        now = self._now_ms() if now_ms is None else float(now_ms)
        elapsed = max(0.0, now - self._bucket_last_ms)
        self._bucket_last_ms = now
        self._bucket_tokens = min(
            self._bucket_capacity,
            self._bucket_tokens + elapsed * self.tokens_per_min / 60000.0,
        )
        if need > self._bucket_tokens:
            return False
        self._bucket_tokens -= need
        return True

    # -- 重置 ----------------------------------------------------------
    def reset(self) -> None:
        """清零全局与会话用量，令牌桶回满。"""
        self._used_tokens = 0
        self._used_micro = 0
        self._used_wall_ms = 0
        self._sessions.clear()
        self._cached_prompt_tokens = 0
        self._cache_discount_micro = 0
        self._bucket_tokens = self._bucket_capacity
        self._bucket_last_ms = self._now_ms()

    def to_dict(self, session: str = "default") -> dict[str, Any]:
        st = self.state(session)
        return {
            "exhausted": st.exhausted, "saving": st.saving,
            "used_tokens": st.used_tokens, "used_usd": st.used_usd,
            "used_wall_ms": st.used_wall_ms,
            "session_tokens": st.session_tokens, "session_usd": st.session_usd,
            "cached_prompt_tokens": self._cached_prompt_tokens,
            "cache_discount_usd": self._cache_discount_micro / MICRO_PER_USD,
        }
