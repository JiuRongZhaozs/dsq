#!/usr/bin/env python3
"""实测云端前缀缓存：命中多少、什么操作会打断它。

为什么要实测：组合器的核心经济参数 `sca_cache_hit_rate`（命中率）与
`cache_weight`（命中相对未命中的便宜倍数）此前都是**拍的**。而决策对它们
极度敏感——真实中位请求上 `middle` 的临界点是 `w* ≈ 7.7`，命中率跨过
74.7% 时，组合收益从 12.1 万掉到 0.99 万（差 12 倍）。

上游若能返回 `usage.prompt_tokens_details.cached_tokens`，这件事就能直接量。

## 实测结论（DeepSeek-v4.1-flash，chat.duoyuanx.com/codex/v1）

| 场景 | prompt | cached | 命中率 |
|---|---|---|---|
| 冷启动（首轮） | 2,048 | 0 | 0.0% |
| 多轮、尾部长长 | 2,239 | 2,176 | **97.2%** |
| 同一 prompt 再来一次 | 2,239 | 2,176 | 97.2% |
| **只在尾部追加**记忆块 | 2,248 | 2,176 | **96.8%（不破）** |
| **历史压成一句摘要** | 1,947 | 0 | **0.0%（全废）** |
| 摘要版再来一次 | 1,947 | 1,920 | 98.6% |

两条关键结论都被证实：

1. **尾部追加不打断缓存**（`facts`/`plan`/`memory` 的 APPEND 落地位是对的）；
2. **改写历史必然打断缓存**（`middle`/`scp` 每轮重新压缩 → 新前缀永不稳定）。

另外能看出缓存粒度：`2248 − 2176 = 72`，`2239 − 2176 = 63` → 尾部约 **64 token**
是恒定的"不稳定尾巴"，与块粒度一致。所以理论上限是
`命中率 ≈ 1 − 64/prompt_tokens`：128K 的 prompt 上限约 99.95%。

用法：
  set -a; . /root/.helix_cloud.env; set +a
  python3 -m helix.tools.probe_cache
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def _url(base: str) -> str:
    base = (base or "").rstrip("/")
    return base + ("/chat/completions" if base.endswith("/v1")
                   else "/v1/chat/completions")


def call(url: str, key: str, model: str, messages: list[dict],
         max_tokens: int = 8) -> tuple[int, int, float] | None:
    body = {"model": model, "messages": messages, "max_tokens": max_tokens,
            "temperature": 0.0}
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json"})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(f"    HTTP {e.code}: {e.read()[:160]!r}")
        return None
    except Exception as e:  # noqa: BLE001
        print(f"    {type(e).__name__}: {e}")
        return None
    dt = (time.perf_counter() - t0) * 1000
    u = d.get("usage") or {}
    detail = u.get("prompt_tokens_details") or {}
    return (int(u.get("prompt_tokens") or 0),
            int(detail.get("cached_tokens") or 0), dt)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gap", type=float, default=2.0, help="两次请求间隔秒数")
    ap.add_argument("--nonce", default="",
                    help="随机标识（默认自动生成）。**必须每次都不同**："
                         "否则上一轮已经发过的 prompt 仍留在云端缓存里，"
                         "turn1/turn6 会假命中，结论就反了。")
    args = ap.parse_args()

    base = os.environ.get("HELIX_CLOUD_URL", "")
    key = os.environ.get("HELIX_CLOUD_KEY", "")
    model = os.environ.get("HELIX_CLOUD_MODEL", "")
    if not (base and key and model):
        print("需要 HELIX_CLOUD_URL / HELIX_CLOUD_KEY / HELIX_CLOUD_MODEL", file=sys.stderr)
        print("先执行： set -a; . /root/.helix_cloud.env; set +a", file=sys.stderr)
        return 2
    url = _url(base)
    print(f"POST {url}  model={model}\n")

    import uuid
    nonce = args.nonce or uuid.uuid4().hex[:12]
    print(f"本次 nonce={nonce}（放在 system **开头**，保证整段前缀全新）\n")
    sysmsg = (f"[run {nonce}]\n"
              + "".join("内部规范第 %d 条：接口字段命名需与后端对齐，错误码分段管理。\n" % i
                        for i in range(90)))
    u1 = "请读一下 " + "log_" * 120 + " 这个日志。"
    a1 = "已读取。" + "日志里有 12 条警告：" + "warn " * 150
    u2 = "只回答一个数字：1+1 等于几？"
    summary = "【摘要】用户让我读日志，里面 12 条警告。"
    s = [{"role": "system", "content": sysmsg}]

    def run(tag: str, msgs: list[dict]) -> None:
        r = call(url, key, model, msgs)
        if r is None:
            print(f"{tag:32s} 失败")
            return
        p, c, dt = r
        print(f"{tag:32s} {dt:7.0f}ms  prompt={p:>5} cached={c:>5} "
              f"命中率={c / max(1, p):6.1%}  尾巴={p - c}")

    print("=== A. 正常多轮（尾部只增长）===")
    run("turn1: sys+user1", s + [{"role": "user", "content": u1}])
    time.sleep(args.gap)
    run("turn2: +assistant1+user2", s + [{"role": "user", "content": u1},
                                         {"role": "assistant", "content": a1},
                                         {"role": "user", "content": u2}])
    time.sleep(args.gap)
    multi = s + [{"role": "user", "content": u1},
                 {"role": "assistant", "content": a1},
                 {"role": "user", "content": u2},
                 {"role": "assistant", "content": "2"},
                 {"role": "user", "content": "再来一次，1+1=?"}]
    run("turn3: +本轮新增", multi)

    print("\n=== B. 尾部追加（facts/plan/memory 的做法）===")
    time.sleep(args.gap)
    run("turn4: 同 turn3（应全命中）", multi)
    time.sleep(args.gap)
    run("turn5: 只在尾部追加记忆块",
        multi + [{"role": "user", "content": "【记忆】上次讨论过日志。"}])

    print("\n=== C. 改写历史（middle/scp 的做法）===")
    time.sleep(args.gap)
    run("turn6: 历史压成一句摘要",
        s + [{"role": "user", "content": summary},
             {"role": "user", "content": u2}])
    time.sleep(args.gap)
    run("turn7: 同上（摘要版应命中）",
        s + [{"role": "user", "content": summary},
             {"role": "user", "content": u2}])

    print("\n判读：B 的 cached 不降 → 追加安全；C 的 cached 归零 → 改写历史必破缓存。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
