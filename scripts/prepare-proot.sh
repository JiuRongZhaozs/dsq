#!/usr/bin/env bash
set -euo pipefail

# Stage the Termux proot arm64 binaries as Android native libraries so they can
# be executed from nativeLibraryDir (Android blocks exec from app-writable data
# on modern targets). No official DeepSeek Harness source is touched.

cd "$(dirname "$0")/.."

WORK="build/proot"
OUT="app/src/main/jniLibs/arm64-v8a"
mkdir -p "$WORK" "$OUT"

fetch() {
  local url="$1" sha="$2" file="$3"
  if [ ! -f "$WORK/$file" ] || ! echo "$sha  $WORK/$file" | sha256sum -c - >/dev/null 2>&1; then
    curl -fsSL --retry 3 -o "$WORK/$file" "$url"
    echo "$sha  $WORK/$file" | sha256sum -c -
  fi
}

BASE="https://packages.termux.dev/apt/termux-main/pool/main"
fetch "$BASE/p/proot/proot_5.1.107.105_aarch64.deb" \
  "da329490a50b9708d3be17357013cb3cd1c20b84c1849b51d437cb19ea2b1439" "proot.deb"
# Termux 仓库会淘汰旧版本：2.5.0 已 404（2026-12-20 实测），改用当前 2.6.0。
# 若将来再 404，按同样方式查一下目录：
#   curl -s "$BASE/libt/libtalloc/" | grep -oE 'libtalloc_[0-9.]+_aarch64\.deb'
fetch "$BASE/libt/libtalloc/libtalloc_2.6.0_aarch64.deb" \
  "9e1a28ccd53d96cf3f45ee51275f006f642cada4ee551dc38a1a96d4978d753d" "libtalloc.deb"
fetch "$BASE/liba/libandroid-shmem/libandroid-shmem_0.7_aarch64.deb" \
  "0da3a24d558b93c92bcf8d611e0826a99ff96e396b148e6cdf33b47c47c57ff6" "libandroid-shmem.deb"

rm -rf "$WORK/x"
mkdir -p "$WORK/x"
for pkg in proot libtalloc libandroid-shmem; do
  dpkg-deb -x "$WORK/$pkg.deb" "$WORK/x/$pkg"
done

proot_bin=$(find "$WORK/x/proot" -type f -path '*/usr/bin/proot' | head -n1)
loader_bin=$(find "$WORK/x/proot" -type f -path '*/libexec/proot/loader' | head -n1)
loader32_bin=$(find "$WORK/x/proot" -type f -path '*/libexec/proot/loader32' | head -n1)
talloc_lib=$(find "$WORK/x/libtalloc" -type f -name 'libtalloc.so.*' | head -n1)
shmem_lib=$(find "$WORK/x/libandroid-shmem" -type f -name 'libandroid-shmem.so' | head -n1)

if [ -z "$proot_bin" ] || [ -z "$loader_bin" ] || [ -z "$loader32_bin" ] \
  || [ -z "$talloc_lib" ] || [ -z "$shmem_lib" ]; then
  echo "failed to locate Termux proot files" >&2
  exit 1
fi

cp "$proot_bin" "$OUT/libproot.so"
cp "$loader_bin" "$OUT/libprootloader.so"
cp "$loader32_bin" "$OUT/libprootloader32.so"
cp "$talloc_lib" "$OUT/libtalloc.so"
cp "$shmem_lib" "$OUT/libandroidshmem.so"
chmod 755 "$OUT"/*.so

# All libraries live next to proot in nativeLibraryDir. Patch NEEDED names to
# match the lib*.so names Android installs and make lookups origin-relative.
patchelf --set-rpath '$ORIGIN' \
  --replace-needed libtalloc.so.2 libtalloc.so \
  --replace-needed libandroid-shmem.so libandroidshmem.so \
  "$OUT/libproot.so"
patchelf --set-soname libtalloc.so --set-rpath '$ORIGIN' "$OUT/libtalloc.so"
patchelf --set-soname libandroidshmem.so --set-rpath '$ORIGIN' \
  "$OUT/libandroidshmem.so"

chmod 755 "$OUT"/*.so
echo "proot native libraries ready:"
ls -l "$OUT"
for f in libproot.so libtalloc.so libandroidshmem.so; do
  readelf -d "$OUT/$f" | grep -E 'NEEDED|SONAME|RUNPATH|RPATH' || true
done
