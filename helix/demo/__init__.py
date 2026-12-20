"""HELIX 一键 demo：把三级管线跑给一个陌生人看。

    python3 -m helix.demo
    python3 -m helix.demo --json
    python3 -m helix.demo --replay helix/data/raw/classify_extra.jsonl

设计约束：
  * 零网络、零模型进程：只用固化工件（两个 classify 决策列表）与本地数据。
  * 不编造：下游答案来自已记录的真实双跑轨迹；没有记录就报 N/A。
  * 不改共享内核：本包只读 helix.core / helix.artifacts / helix/data。
"""

from __future__ import annotations

from .cli import main
from .pipeline import run_demo
from .report import render

__all__ = ["main", "render", "run_demo"]
