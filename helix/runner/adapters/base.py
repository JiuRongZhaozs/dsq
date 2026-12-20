"""适配器统一接口。

所有适配器只做一件事：把 prompt 变成答案，并附带计费/延迟元数据。

约定（runner 依赖此契约，不要改）：
    generate(prompt: str) -> dict
        {
            "answer": str,        # 模型答案（可为空字符串，但不为 None）
            "latency_ms": float,  # 单次调用耗时
            "tokens_in": int,
            "tokens_out": int,
            "model": str,         # 实际模型标识（用于 COST_TABLE 计价）
            "meta": dict,         # 可选：附加诊断信息
        }

失败必须 **抛异常**（AdapterError 或底层异常）。上层 runner 捕获后写入
`Side.error`，且绝不允许一条失败炸掉整批。
"""

from __future__ import annotations

import math
from typing import Any


class AdapterError(RuntimeError):
    """适配器层的可读错误：网络不通 / 协议不符 / 缺少配置。"""


def estimate_tokens(text: str) -> int:
    """粗略 token 估算：中文按 1 字 ≈ 1 token，其余按 4 字符 ≈ 1 token。"""
    s = text or ""
    cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    other = len(s) - cjk
    return max(1, cjk + int(math.ceil(other / 4.0)))


class Adapter:
    """适配器基类（鸭子类型亦可，但推荐继承）。"""

    kind = "base"
    name = "adapter"
    model = ""
    is_mock = False

    def generate(self, prompt: str) -> dict[str, Any]:
        """把 prompt 变成答案。失败请抛异常。"""
        raise NotImplementedError

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "model": self.model,
            "mock": self.is_mock,
        }

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<{type(self).__name__} name={self.name!r} model={self.model!r}>"
