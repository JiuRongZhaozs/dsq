"""HELIX — 本地小模型 × 云端 Agent 互补系统.

分层:
  L0 观测层  helix.runner / helix.metrics      双跑日志、八指标看板
  L1 执行层  helix.certs                       证书引擎（六角色通用原语）
  L2 决策层  helix.analyze                     单点数、分层共形、门禁判定
  L3 适配层  helix.benchmark                   选型打分（"选型即训练"）
  L4 结晶层  (P2 阶段实现)                      工件 DSL / 覆盖贪心
"""

__version__ = "0.1.0"
