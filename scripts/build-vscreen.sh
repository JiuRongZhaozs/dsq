#!/bin/bash
# Build the privileged virtual-screen helper (app_process shell/root side)
# into app/src/main/assets/vscreen_shizuku.jar. The App extracts/pushes this
# classpath to /data/local/tmp before launching it via Shizuku or root.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SDK="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-/opt/android-sdk}}"
AJ="${ANDROID_JAR:-$SDK/platforms/android-35/android.jar}"
BT="${BUILD_TOOLS:-$SDK/build-tools/35.0.0}"
OUT="$ROOT/build/vscreen"
rm -rf "$OUT"
mkdir -p "$OUT/classes" "$OUT/dex"

javac -source 8 -target 8 -encoding UTF-8 -cp "$AJ" -d "$OUT/classes" \
  "$ROOT"/app/src/main/java/com/jiurongzhaozs/dsq/vscreen/*.java

find "$OUT/classes" -name '*.class' > "$OUT/classes.rsp"
"$BT/d8" --release --min-api 29 --lib "$AJ" --output "$OUT/dex" \
  @"$OUT/classes.rsp"

mkdir -p "$ROOT/app/src/main/assets"
jar cf "$ROOT/app/src/main/assets/vscreen_shizuku.jar" \
  -C "$OUT/dex" classes.dex
(cd "$ROOT/app/src/main/assets" \
  && sha256sum vscreen_shizuku.jar | awk '{print $1}' > vscreen_jar_sha256.txt)
ls -lh "$ROOT/app/src/main/assets/vscreen_shizuku.jar"
cat "$ROOT/app/src/main/assets/vscreen_jar_sha256.txt"
