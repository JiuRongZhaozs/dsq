"""确定性 mock 适配器。

用途：零外部依赖跑通整条双跑管线，并让 ρ_rep / p_L 等统计有梯度：

* **确定性**：同一 (model, competence, fail_rate, prompt) 必得同一输出，
  包括答案、token 数、latency_ms（延迟抖动也来自稳定哈希，不读时钟）。
* **梯度**：`p_correct = competence - difficulty_penalty * difficulty`，
  简单任务（分类/短摘要）答对率高，复杂任务（多步代码/数学）答对率低。
* **可调失败率**：`fail_rate` 用于测试"单侧失败不炸批"的容错路径。

答错的答案同样是确定性的，但按模型名加盐——所以本地与云端"会答错的
地方"不同，双跑一致性（ρ / agreement）不会被同一份错误答案污染。
"""

from __future__ import annotations

from typing import Any

from ..hashutil import hhex, stable_float01, stable_u32
from ..oracle import KIND_LABELS, canonical_answer, detect_kind, difficulty_of
from .base import Adapter, AdapterError, estimate_tokens


class MockAdapter(Adapter):
    """确定性 mock 模型。"""

    kind = "mock"
    is_mock = True

    def __init__(
        self,
        name: str = "mock-local",
        model: str = "qwen2.5-1.5b-instruct",
        competence: float = 0.88,
        difficulty_penalty: float = 0.62,
        fail_rate: float = 0.0,
        base_latency_ms: float = 90.0,
        latency_per_token_ms: float = 1.5,
    ) -> None:
        self.name = name
        self.model = model
        self.competence = max(0.0, min(1.0, float(competence)))
        self.difficulty_penalty = max(0.0, float(difficulty_penalty))
        self.fail_rate = max(0.0, min(1.0, float(fail_rate)))
        self.base_latency_ms = max(0.0, float(base_latency_ms))
        self.latency_per_token_ms = max(0.0, float(latency_per_token_ms))

    # ------------------------------------------------------------------
    def p_correct(self, prompt: str) -> tuple[float, float]:
        """返回 (答对概率, 难度)。"""
        difficulty = difficulty_of(prompt)
        p = self.competence - self.difficulty_penalty * difficulty
        return min(0.995, max(0.02, p)), difficulty

    def generate(self, prompt: str) -> dict[str, Any]:
        text = prompt or ""

        # 1) 合成传输失败（确定性抽样）
        fail_draw = stable_float01(f"fail|{self.model}|{text}")
        if fail_draw < self.fail_rate:
            raise AdapterError(
                f"{self.name}: 合成传输失败（draw={fail_draw:.4f} < fail_rate={self.fail_rate}）"
            )

        # 2) 答对/答错由确定性抽样决定，难度越高答对概率越低
        p_ok, difficulty = self.p_correct(text)
        ok_draw = stable_float01(f"ok|{self.model}|{text}")
        correct = ok_draw < p_ok

        kind = detect_kind(text)
        if correct:
            answer = canonical_answer(text)
        else:
            answer = f"{KIND_LABELS[kind]}#{hhex(f'wrong|{self.model}|{text}', 8)}"

        tokens_in = estimate_tokens(text)
        tokens_out = estimate_tokens(answer)
        jitter = (stable_u32(f"lat|{self.model}|{text}") % 400) / 10.0
        latency_ms = self.base_latency_ms + self.latency_per_token_ms * tokens_out + jitter

        return {
            "answer": answer,
            "latency_ms": round(latency_ms, 1),
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "model": self.model,
            "meta": {
                "mock": True,
                "difficulty": difficulty,
                "p_correct": round(p_ok, 4),
                "correct_draw": round(ok_draw, 4),
                "deterministic": True,
            },
        }

    def describe(self) -> dict[str, Any]:
        d = super().describe()
        d.update(
            {
                "competence": self.competence,
                "difficulty_penalty": self.difficulty_penalty,
                "fail_rate": self.fail_rate,
            }
        )
        return d
