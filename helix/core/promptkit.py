"""提示层变换（P1 杠杆①：更好的输入）。

已经实测有效的唯一一条：**标签顺序偏置**。

证据（n=70，本地 Qwen2.5-1.5B，同一批任务，只改标签排列）：
    投诉/咨询/表扬/其他 → 58.6%   ← 当前默认，恰好是最差的
    咨询/其他/投诉/表扬 → 71.4%   ← 最佳，+12.8pp
    表扬/其他/咨询/投诉 → 70.0%
    其他/表扬/咨询/投诉 → 70.0%
    四种顺序多数投票     → 67.1%   ← 比最佳单次更差（三种顺序共享同一偏置）

结论：
  1. 小模型会**系统性偏向列表里第一个出现的标签**；
  2. 修法不是集成，而是**离线校准一个顺序然后冻结**（运行时零成本）；
  3. 多数投票在这里是负收益，不要用。

为什么必须离线校准而不是套通用规则：最佳排列依赖于该模型对哪个标签
过预测，换模型/换标签集都会变。校准需要几十条带标注样本，一次性。
"""

from __future__ import annotations

import os
import re
from typing import Iterable

#: 形如「分类为【投诉/咨询/表扬/其他】之一」
_CHOICES_RE = re.compile(r"(【)([^】]+)(】)")
_SEP_RE = re.compile(r"[/／|、,，]")


def extract_choices(text: str) -> list[str] | None:
    """从任务文本里取出候选标签集（保持原顺序）。取不到返回 None。"""
    for m in _CHOICES_RE.finditer(text or ""):
        parts = [p.strip() for p in _SEP_RE.split(m.group(2)) if p.strip()]
        if len(parts) >= 2:
            return parts
    return None


def _replace_choices(text: str, order: Iterable[str]) -> str:
    return _CHOICES_RE.sub(lambda m: "【" + "/".join(order) + "】", text, count=1)


def reorder_choices(text: str, order: Iterable[str] | None = None) -> str:
    """重排候选标签。

    order=None 时用 **rotate1** 策略：把第一个标签挪到最后。
    这是无需标签语义的通用兜底（正对"越靠前越容易被选"的偏置）。
    """
    choices = extract_choices(text)
    if not choices:
        return text
    if order is not None:
        order = list(order)
        # 只接受与原文标签集合完全一致的排列，否则退回 rotate1
        if sorted(order) == sorted(choices):
            return _replace_choices(text, order)
    return _replace_choices(text, choices[1:] + choices[:1])


#: 已校准的策略表。key = 技能名，value = 显式顺序（None 表示 rotate1）。
#: 校准方法：在 30–70 条带标注样本上枚举几种排列，取准确率最高者后冻结。
CALIBRATED: dict[str, list[str] | None] = {
    # 本机 Qwen2.5-1.5B 在 4 分类工单标注上的实测最优（n=70，71.4%）
    "classify": ["咨询", "其他", "投诉", "表扬"],
}


def apply_policy(text: str, policy: str | None = None, skill: str = "") -> str:
    """按环境变量/参数对任务文本做提示变换。空 policy 时原样返回。"""
    policy = (policy if policy is not None
              else os.getenv("HELIX_PROMPT_POLICY", "")).strip().lower()
    if not policy or policy in ("off", "none", "0"):
        return text
    if policy == "reorder":
        return reorder_choices(text, CALIBRATED.get(skill))
    if policy == "rotate1":
        return reorder_choices(text, None)
    if policy.startswith("order:"):
        order = [x.strip() for x in policy[6:].split(",") if x.strip()]
        return reorder_choices(text, order)
    return text
