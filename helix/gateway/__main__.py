"""`python3 -m helix.gateway --port 8137`"""

from __future__ import annotations

import argparse
import atexit
import signal
import sys

from .config import load_config
from .server import Gateway, serve


def main() -> int:
    ap = argparse.ArgumentParser(description="HELIX 网关（OpenAI 兼容）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8137)
    ap.add_argument("--config", default="")
    ap.add_argument("--start-engine", action="store_true",
                    help="启动时把本地 llama-server 拉起来")
    ap.add_argument("--model", default="", help="指定 gguf 文件名")
    args = ap.parse_args()

    cfg, warns = load_config(args.config or None)
    for w in warns:
        print(f"[config] {w}", file=sys.stderr)
    gw = Gateway(cfg)

    # 网关拥有本地引擎：退出时必须带走，否则 start_new_session 会让它变孤儿占内存。
    def _cleanup(*_a) -> None:
        try:
            gw.engine.stop()
        except Exception:
            pass

    atexit.register(_cleanup)
    for _sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(_sig, lambda _s, _f: (_cleanup(), sys.exit(0)))
        except (ValueError, OSError):
            pass

    if args.start_engine:
        print("启动本地引擎 ...", file=sys.stderr)
        ok = gw.engine.start(args.model or None)
        print(f"  本地引擎: {'就绪' if ok else '失败'} port={gw.engine.port}",
              file=sys.stderr)
    srv = serve(gw, host=args.host, port=args.port)
    mods = gw.stats_dict()["modules"]
    print(f"HELIX 网关已启动 http://{args.host}:{args.port}")
    print(f"  模块: " + ", ".join(f"{k}={'✓' if v else '✗'}" for k, v in mods.items()))
    print(f"  模式: {gw.cfg.mode}  云端: {'已配置' if gw.cloud.configured else '未配置'}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n停止")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
