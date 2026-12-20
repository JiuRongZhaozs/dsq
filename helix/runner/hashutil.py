"""确定性哈希工具：mock 采样、合成标准答案、延迟抖动共用。

只依赖 hashlib。关键约束：**同一输入永远得到同一输出**，跨进程、跨天、
跨设备一致——否则 traces.jsonl 不可复现，所有统计都会漂移。
"""

from __future__ import annotations

import hashlib


def stable_u32(key: str) -> int:
    """稳定 32bit 无符号哈希。"""
    return int.from_bytes(hashlib.blake2b(key.encode("utf-8"), digest_size=4).digest(), "big")


def stable_float01(key: str) -> float:
    """稳定映射到 [0, 1) 的伪随机数：用于"确定性抽样"。"""
    return stable_u32(key) / float(1 << 32)


def hhex(key: str, digits: int = 8) -> str:
    """稳定短哈希串（十六进制）。"""
    n = max(1, min(32, int(digits)))
    raw = hashlib.blake2b(key.encode("utf-8"), digest_size=(n + 1) // 2).hexdigest()
    return raw[:n]
