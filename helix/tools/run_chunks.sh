#!/bin/bash
# 分块双跑：每次调用内启动/关闭 llama-server，生命周期与本工具调用绑定。
# 用法: run_chunks.sh c00 c01
set -u
cd /root/444 || exit 1

if [ -f /root/.helix_cloud.env ]; then
  # shellcheck disable=SC1091
  . /root/.helix_cloud.env
fi
export HELIX_LOCAL_URL="http://127.0.0.1:8080/v1"
export HELIX_LOCAL_MAX_TOKENS="${HELIX_LOCAL_MAX_TOKENS:-96}"
export HELIX_CLOUD_MAX_TOKENS="${HELIX_CLOUD_MAX_TOKENS:-256}"
LOG="helix/data/logs/traces_bench.jsonl"

V=helix/vendor/llama-b13494
# 必须 setsid nohup + stdin 接 /dev/null：否则子 shell 退出时 SIGHUP 会把
# 服务器一起带走，表现为"模型加载到一半就没了"。
( cd "$V" && LD_LIBRARY_PATH=. setsid nohup ./llama-server \
    -m ../models/qwen2.5-1.5b-instruct-q4_k_m.gguf \
    -c 1024 -t 2 --host 127.0.0.1 --port 8080 --no-webui \
    </dev/null >/tmp/llama_chunk.log 2>&1 & )

cleanup() { pkill -f "llama-server.*--port 8080" 2>/dev/null; }
trap cleanup EXIT

echo "启动 llama-server ..."
ok=0
for _ in $(seq 1 90); do
  if python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=2)" 2>/dev/null; then
    ok=1; break
  fi
  sleep 2
done
if [ "$ok" != "1" ]; then echo "server 未能就绪"; exit 2; fi
echo "server 就绪，开始跑块: $*"

for c in "$@"; do
  echo "=== chunk $c ==="
  python3 -m helix.runner replay --file "/tmp/chunks/$c.jsonl" \
      --log "$LOG" --retries 1 -q 2>&1 | tail -5
  echo "累计: $(wc -l < "$LOG")"
done
echo "完成"
