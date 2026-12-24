#!/usr/bin/env bash
set -euo pipefail

# Build the bundled arm64 Ubuntu rootfs containing the unmodified official
# DeepSeek Harness standalone runtime from the deepseek-harness-runtime-bin wheel.
# The resulting app/src/main/jniLibs/arm64-v8a/librootfs.so (gzip'd tar) is packaged
# into the APK as a native library, so Android extracts it at install time into
# nativeLibraryDir (no first-launch asset read needed).

cd "$(dirname "$0")/.."

RUNTIME_VERSION="${RUNTIME_VERSION:-0.3.0rc2}"
UBUNTU_VERSION="${UBUNTU_VERSION:-24.04.5}"
UBUNTU_FILE="ubuntu-base-${UBUNTU_VERSION}-base-arm64.tar.gz"
UBUNTU_BASE="https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release"

WORK="build/runtime"
ROOTFS="$WORK/rootfs"
ASSETS="app/src/main/assets"
JNILIBS="app/src/main/jniLibs/arm64-v8a"
mkdir -p "$WORK" "$ASSETS" "$JNILIBS"

if [ ! -f "$WORK/$UBUNTU_FILE" ]; then
  curl -fsSL --retry 3 -o "$WORK/$UBUNTU_FILE" "$UBUNTU_BASE/$UBUNTU_FILE"
fi
if [ ! -f "$WORK/SHA256SUMS" ]; then
  curl -fsSL --retry 3 -o "$WORK/SHA256SUMS" "$UBUNTU_BASE/SHA256SUMS"
fi
(cd "$WORK" && grep -F "*$UBUNTU_FILE" SHA256SUMS | sha256sum -c -)

rm -rf "$ROOTFS"
mkdir -p "$ROOTFS"
tar --no-same-owner \
  --exclude='./dev/*' --exclude='./proc/*' --exclude='./sys/*' \
  -xzf "$WORK/$UBUNTU_FILE" -C "$ROOTFS"
mkdir -p "$ROOTFS/dev" "$ROOTFS/proc" "$ROOTFS/sys" \
  "$ROOTFS/root" "$ROOTFS/workspace" "$ROOTFS/tmp" "$ROOTFS/opt/dsh"
chmod 1777 "$ROOTFS/tmp"

# Download the official runtime wheel for Linux arm64 from PyPI.
rm -rf "$WORK/wheel-x"
mkdir -p "$WORK/wheels" "$WORK/wheel-x"
python3 - "$RUNTIME_VERSION" "$WORK/wheels" <<'PY'
import hashlib
import json
import os
import re
import sys
import urllib.parse
import urllib.request

version, target_dir = sys.argv[1], sys.argv[2]
selected = None
try:
    meta_url = "https://pypi.org/pypi/deepseek-harness-runtime-bin/%s/json" % version
    with urllib.request.urlopen(meta_url, timeout=60) as response:
        metadata = json.load(response)
    for item in metadata["urls"]:
        if item["filename"].endswith("manylinux_2_28_aarch64.whl"):
            selected = {
                "filename": item["filename"],
                "url": item["url"],
                "sha256": item["digests"]["sha256"],
            }
            break
except Exception as online_error:
    print("PyPI JSON unavailable, trying mirror:", online_error, file=sys.stderr)
    mirror = "https://pypi.tuna.tsinghua.edu.cn/simple/deepseek-harness-runtime-bin/"
    import html as html_module
    with urllib.request.urlopen(mirror, timeout=60) as response:
        page = response.read().decode("utf-8", "replace")
    pattern = re.compile(
        r'href="([^"#]*deepseek_harness_runtime_bin-'
        + re.escape(version)
        + r'-py3-none-manylinux_2_28_aarch64\.whl)(?:#sha256=([0-9a-f]+))?"')
    match = pattern.search(page)
    if match is None:
        raise SystemExit("no manylinux_2_28_aarch64 runtime wheel for %s" % version)
    selected = {
        "filename": "deepseek_harness_runtime_bin-%s-py3-none-manylinux_2_28_aarch64.whl" % version,
        "url": urllib.parse.urljoin(mirror, html_module.unescape(match.group(1))),
        "sha256": match.group(2),
    }
if selected is None:
    raise SystemExit("no manylinux_2_28_aarch64 runtime wheel for %s" % version)
destination = os.path.join(target_dir, selected["filename"])
def file_digest(path):
    value = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()

if not (os.path.isfile(destination)
        and (not selected.get("sha256")
             or file_digest(destination) == selected["sha256"])):
    with urllib.request.urlopen(selected["url"], timeout=300) as response, \
            open(destination, "wb") as output:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            output.write(chunk)
if selected.get("sha256") and file_digest(destination) != selected["sha256"]:
    raise SystemExit("runtime wheel sha256 mismatch")
print("downloaded", selected["filename"])
PY

unzip -q "$WORK/wheels/deepseek_harness_runtime_bin-${RUNTIME_VERSION}-py3-none-manylinux_2_28_aarch64.whl" -d "$WORK/wheel-x"
runtime_bin=$(find "$WORK/wheel-x" -type f \
  -name 'deepseek-harness-sdk-runtime-linux-arm64' | head -n1)
if [ -z "$runtime_bin" ]; then
  echo "official runtime executable not found in wheel" >&2
  exit 1
fi
if [ ! -f "${runtime_bin}-rg" ]; then
  echo "official ripgrep sidecar not found" >&2
  exit 1
fi

# Keep the official file names: the runtime resolves its ripgrep sidecar as
# "<executable>-rg".
cp "$runtime_bin" "$ROOTFS/opt/dsh/deepseek-harness-sdk-runtime-linux-arm64"
cp "${runtime_bin}-rg" "$ROOTFS/opt/dsh/deepseek-harness-sdk-runtime-linux-arm64-rg"
chmod 755 \
  "$ROOTFS/opt/dsh/deepseek-harness-sdk-runtime-linux-arm64" \
  "$ROOTFS/opt/dsh/deepseek-harness-sdk-runtime-linux-arm64-rg"
if [ -d "$(dirname "$runtime_bin")/linux-arm64" ]; then
  cp -r "$(dirname "$runtime_bin")/linux-arm64" "$ROOTFS/opt/dsh/"
fi

rm -f "$ROOTFS/etc/resolv.conf"
printf 'nameserver 223.5.5.5\nnameserver 1.1.1.1\n' > "$ROOTFS/etc/resolv.conf"
chmod 644 "$ROOTFS/etc/resolv.conf"

# Add the minimal adb runtime (wireless debugging) without running arm64 apt
# inside the rootfs. The overlay was generated on arm64 Ubuntu 24.04 by
# scripts/build-rootfs-adb.sh from the adb package and its missing libraries.
ADB_OVERLAY="$PWD/scripts/rootfs-adb.tar.gz"
ADB_OVERLAY_SHA="$PWD/scripts/rootfs-adb.tar.gz.sha256"
if [ ! -f "$ADB_OVERLAY" ] || [ ! -f "$ADB_OVERLAY_SHA" ]; then
  echo "missing $ADB_OVERLAY or its sha256; cannot bundle adb" >&2
  exit 1
fi
(cd "$PWD" && sha256sum -c scripts/rootfs-adb.tar.gz.sha256)
tar --no-same-owner -xzf "$ADB_OVERLAY" -C "$ROOTFS"
if [ ! -x "$ROOTFS/usr/bin/adb" ] \
    || [ ! -f "$ROOTFS/usr/lib/android-sdk/platform-tools/adb" ]; then
  echo "adb overlay did not install /usr/bin/adb correctly" >&2
  exit 1
fi

echo "$RUNTIME_VERSION" > "$ASSETS/runtime-version.txt"

# no-PRoot：补丁 glibc 的 clone3/rseq/set_robust_list（Android seccomp 会拦，
# 补成 ENOSYS/nop 让 glibc 回退；hook 加载前 ld.so/libc 自己发的这些调用靠补丁）。
python3 - "$ROOTFS" <<'PY'
import sys, importlib.util
rootfs = sys.argv[1]
spec = importlib.util.spec_from_file_location('patch_bootstrap_ld', 'scripts/noproot/cortex-src/patch-bootstrap-ld.py')
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
for rel, name in {'lib/ld-linux-aarch64.so.1':'ld-linux', 'lib/aarch64-linux-gnu/libc.so.6':'libc'}.items():
    p = f'{rootfs}/{rel}'
    data = bytearray(open(p, 'rb').read())
    new, n = mod.patch_elf_bytes(data, name)
    if n:
        open(p, 'wb').write(new); print(f'patched {name}: {n} occurrences')
    else:
        print(f'WARN {name}: 0 patches')
PY

# Use an opaque .bin name: AGP/aapt2 may transparently gunzip assets whose
# name ends in .gz, which would change the asset name to rootfs.tar.
rm -f "$JNILIBS/librootfs.so" "$ASSETS/rootfs.tar" "$ASSETS/rootfs.tar.gz" \
  "$ASSETS/rootfs.sha256"
tar --hard-dereference --numeric-owner -czf "$JNILIBS/librootfs.so" -C "$ROOTFS" .
ROOTFS_SHA256=$(sha256sum "$JNILIBS/librootfs.so" | awk '{print $1}')
printf '%s\n' "$ROOTFS_SHA256" > "$ASSETS/rootfs.sha256"
cat > app/src/main/java/com/jiurongzhaozs/dsq/RuntimeBuildInfo.java <<EOF
package com.jiurongzhaozs.dsq;

final class RuntimeBuildInfo {
    static final String RUNTIME_VERSION = "$RUNTIME_VERSION";
    static final String ROOTFS_SHA256 = "$ROOTFS_SHA256";

    private RuntimeBuildInfo() {
    }
}
EOF
ls -lh "$JNILIBS/librootfs.so"
echo "rootfs built with official DeepSeek Harness runtime $RUNTIME_VERSION, sha256=$ROOTFS_SHA256"
