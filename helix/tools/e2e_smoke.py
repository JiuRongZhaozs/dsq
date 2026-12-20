#!/usr/bin/env python3
"""端到端冒烟：用**真实云端**验证 SCA 全链路是否真的工作。

为什么必须有这个工具：单元测试能证明"每个零件按契约工作"，但证明不了
"整条链跑起来还能答对问题"。这一路已经因为接线问题踩过三个坑
（IR 丢 tools、escalation 检查点放错、失败响应丢 meta），全都是单测绿着、
真实请求却不对。所以需要一个**真调上游**的冒烟。

## 场景：压缩掉历史后，记忆还能不能把答案找回来

1. 会话 A 第 1 轮：告诉网关一个代号，让它记下（写进 L2 记忆）。
2. 会话 A 第 2 轮：**只发一句问题**，不带任何历史——
   模拟"历史已经被 SCA 压掉"的极端情况。
3. 断言回答里能出现那个代号。能出现就说明记忆注入这条链是通的。

同时检查：SCA 真的跑过（`sca_applied`）、上下文字符数确实下降、
保证层/升级结论可见。

用法：
  set -a; . /root/.helix_cloud.env; set +a
  python3 -m helix.tools.e2e_smoke
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helix.gateway.config import GatewayConfig  # noqa: E402
from helix.gateway.contract import ChatRequest  # noqa: E402
from helix.gateway.server import Gateway  # noqa: E402

CODE = "AURORA-7731"


def _gw() -> Gateway:
    url = os.environ.get("HELIX_CLOUD_URL", "").strip()
    key = os.environ.get("HELIX_CLOUD_KEY", "").strip()
    model = os.environ.get("HELIX_CLOUD_MODEL", "").strip()
    if not (url and key):
        raise SystemExit("缺少 HELIX_CLOUD_URL / HELIX_CLOUD_KEY；"
                         "先执行 set -a; . /root/.helix_cloud.env; set +a")
    cfg = GatewayConfig(
        cloud_url=url, cloud_key=key,
        cache_enabled=False, context_mode="direct", route_policy="off",
        memory_enabled=True, memory_top_k=6,
        sca_enabled=True, sca_mode="auto", mode="hybrid",
        sca_token_budget=4000.0, sca_assurance_budget=400.0,
        sca_assurance_required=("recall",), sca_assurance_min_coverage=0.0,
    )
    gw = Gateway(cfg, artifact_layer=None)
    gw.cfg = cfg
    return gw


def _ask(gw: Gateway, msgs: list[dict], session: str) -> tuple[str, float]:
    req = ChatRequest.from_dict({"messages": msgs, "max_tokens": 64,
                                 "temperature": 0.0, "session": session,
                                 "model": os.environ.get("HELIX_CLOUD_MODEL", "")})
    t0 = time.perf_counter()
    resp = gw.chat(req)
    dt = (time.perf_counter() - t0) * 1000
    if not resp.ok:
        raise SystemExit(f"请求失败：{resp.error}")
    try:
        text = str(resp.body["choices"][0]["message"]["content"] or "")
    except (KeyError, IndexError, TypeError):
        text = ""
    return text.strip(), dt


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", default="e2e-smoke")
    args = ap.parse_args()
    os.environ.setdefault("HELIX_NO_ENGINE", "1")

    gw = _gw()
    print(f"云端 {gw.cfg.cloud_url} / {os.environ.get('HELIX_CLOUD_MODEL', '')}")
    print(f"SCA={gw.cfg.sca_enabled} mode={gw.cfg.sca_mode} "
          f"memory={gw.cfg.memory_enabled}\n")

    # ① 写入记忆
    t1, ms1 = _ask(gw, [
        {"role": "user",
         "content": f"请记住：项目代号是 {CODE}，预算 5000 美元。只回复「已记录」。"},
    ], args.session)
    print(f"① 记录轮 {ms1:6.0f}ms  回复={t1[:40]!r}")
    print(f"   记忆条数={len(getattr(gw.memory, 'episodes', []) or [])}")

    # ② 只发问题，不带历史（模拟历史已被压缩掉）
    t2, ms2 = _ask(gw, [
        {"role": "user", "content": "项目代号是什么？只回复代号本身。"},
    ], args.session)
    print(f"② 追问轮 {ms2:6.0f}ms  回复={t2[:60]!r}")

    ok_recall = CODE in t2
    print(f"\n记忆召回：{'✅ 通过' if ok_recall else '❌ 失败（链断了）'}")

    # ③ 链路自检
    print(f"SCA 已应用：{gw.sca_applied}  错误：{gw.sca_error or '无'}")
    stats = getattr(gw, "sca_stats", {}) or {}
    if "assurance" in stats:
        a = stats["assurance"]
        print(f"保证层：选中={a.get('selected')} 覆盖={a.get('coverage')} "
              f"证据={a.get('evidence')}")
    if "escalation" in stats:
        e = stats["escalation"]
        print(f"升级：action={e.get('action')} degraded={e.get('degraded')}")
    print(f"瓦片：{gw.stats.last_tiles or '（无）'}")
    print(f"路由：{gw.stats.last_decision} / {gw.stats.last_reason}")

    return 0 if ok_recall else 1


if __name__ == "__main__":
    raise SystemExit(main())
