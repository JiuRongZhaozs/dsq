#!/usr/bin/env bash
# 编译 no-PRoot 组件（CI 里运行）：hook + runner + launcher，产物放 jniLibs/arm64-v8a
# 前置（build-apk.yml 里装）：gcc-aarch64-linux-gnu libc6-dev-arm64-cross clang lld
set -euo pipefail
cd "$(dirname "$0")/.."

SRC="scripts/noproot/cortex-src"
JNILIBS="app/src/main/jniLibs/arm64-v8a"
mkdir -p "$JNILIBS"

echo "=== 1. 编译 libcortex-hook.so（glibc aarch64 gcc）==="
aarch64-linux-gnu-gcc -std=gnu11 -shared -fPIC -O3 -fno-delete-null-pointer-checks \
  -Wl,-z,max-page-size=16384 -Wl,-Bsymbolic-functions \
  -o "$JNILIBS/libcortex-hook.so" "$SRC/cortex-hook.c" -ldl

echo "=== 2. 编译 libcortex-exec.so（clang freestanding + lld）==="
clang --target=aarch64-linux-gnu \
  -ffreestanding -fno-builtin -fno-stack-protector -fno-unwind-tables \
  -fno-asynchronous-unwind-tables -fvisibility=hidden -O2 \
  -mgeneral-regs-only \
  -I /usr/aarch64-linux-gnu/include -I /usr/include \
  -c "$SRC/cortex-exec.c" -o /tmp/cortex-exec.o
ld.lld -shared -e _start -Bsymbolic --no-undefined -z max-page-size=16384 \
  /tmp/cortex-exec.o -o "$JNILIBS/libcortex-exec.so"

echo "=== 3. 编译 no-proot-launcher（静态）==="
# 用 .so 后缀：AGP 只打包 jniLibs 里的 .so 到 lib/arm64-v8a（安装时解压到 nativeLibraryDir）
aarch64-linux-gnu-gcc -static -O2 -o "$JNILIBS/no-proot-launcher.so" \
  scripts/noproot/no-proot-launcher.c

echo "=== 4. 验证产物 ==="
file "$JNILIBS/libcortex-hook.so" "$JNILIBS/libcortex-exec.so" "$JNILIBS/no-proot-launcher.so"
echo "--- runner 应无 INTERP、无重定位 ---"
readelf -l "$JNILIBS/libcortex-exec.so" | grep -q INTERP && echo "❌ 有 INTERP" || echo "✅ 无 INTERP"
readelf -r "$JNILIBS/libcortex-exec.so" | grep -q Relocation && echo "❌ 有重定位" || echo "✅ 无重定位"
echo "--- launcher 应静态 ---"
file "$JNILIBS/no-proot-launcher.so" | grep -q "statically linked" && echo "✅ 静态" || echo "⚠️ 非静态"
ls -lh "$JNILIBS"
