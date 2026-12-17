#!/usr/bin/env bash
set -euo pipefail

# Regenerate scripts/rootfs-adb.tar.gz from an arm64 Ubuntu 24.04 system that
# has the Ubuntu `adb` package installed (apt-get install -y adb).
# The bundled rootfs itself never runs arm64 binaries during the build; it
# only unpacks this overlay.

cd "$(dirname "$0")/.."

if [ "$(dpkg --print-architecture)" != "arm64" ]; then
  echo "run this script on an arm64 Ubuntu 24.04 system" >&2
  exit 1
fi

PKGS=(
  adb
  android-libbase
  android-libboringssl
  android-libcutils
  android-liblog
  android-libziparchive
  libbrotli1
  libprotobuf32t64
  libusb-1.0-0
  libbsd0
)

for p in "${PKGS[@]}"; do
  dpkg -s "$p" >/dev/null 2>&1 || {
    echo "missing package: $p (run apt-get install -y adb first)" >&2
    exit 1
  }
done

STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT

for p in "${PKGS[@]}"; do
  dpkg -L "$p" | while IFS= read -r f; do
    [ -n "$f" ] || continue
    if [ -f "$f" ] || [ -L "$f" ]; then
      case "$f" in
        /usr/bin/adb) continue ;;   # replaced by the LD_LIBRARY_PATH wrapper
      esac
      mkdir -p "$STAGE$(dirname "$f")"
      cp -a "$f" "$STAGE$f"
    fi
  done
done

mkdir -p "$STAGE/usr/bin" "$STAGE/usr/share/doc/dsq-adb"
cat > "$STAGE/usr/bin/adb" <<'EOF'
#!/bin/sh
LD_LIBRARY_PATH="/usr/lib/aarch64-linux-gnu/android${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" \
  exec /usr/lib/android-sdk/platform-tools/adb "$@"
EOF
chmod 755 "$STAGE/usr/bin/adb"

{
  echo "Bundled adb wireless-debugging runtime for the DSQ rootfs."
  echo "Source: Ubuntu 24.04 (noble) arm64 packages, copied unmodified from a working"
  echo "Ubuntu 24.04 arm64 rootfs; /usr/bin/adb is a wrapper that adds"
  echo "/usr/lib/aarch64-linux-gnu/android to LD_LIBRARY_PATH."
  echo
  echo "Package versions:"
  for p in "${PKGS[@]}"; do
    dpkg-query -W -f='  ${Package} ${Version}\n' "$p"
  done
  echo
  echo "License/copyright texts are in /usr/share/doc/<package>/copyright."
} > "$STAGE/usr/share/doc/dsq-adb/PROVENANCE"
chmod 644 "$STAGE/usr/share/doc/dsq-adb/PROVENANCE"

tar --numeric-owner --owner=0 --group=0 -czf scripts/rootfs-adb.tar.gz -C "$STAGE" .
sha256sum scripts/rootfs-adb.tar.gz \
  | awk '{print $1"  scripts/rootfs-adb.tar.gz"}' \
  > scripts/rootfs-adb.tar.gz.sha256
ls -lh scripts/rootfs-adb.tar.gz
