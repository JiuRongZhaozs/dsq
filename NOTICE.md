# Third-party components

This project bundles or downloads at build time:

- **DeepSeek Harness** — official runtime executable from the PyPI wheel
  `deepseek-harness-runtime-bin==0.3.0rc2` (Linux arm64). Upstream:
  <https://github.com/deepseek-ai/deepseek-harness>. The executable is copied
  unmodified into the rootfs.
- **Ubuntu Base 24.04 arm64** — userland root filesystem from
  <https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release/>.
- **ADB wireless-debugging runtime** (`scripts/rootfs-adb.tar.gz`) — Ubuntu
  24.04 (noble) arm64 packages copied from a working Ubuntu 24.04 rootfs:
  `adb` 1:34.0.4-1build3, `android-libbase`/`android-libboringssl`/
  `android-libcutils`/`android-liblog`/`android-libziparchive`,
  `libbrotli1` 1.1.0-2ubuntu0.1, `libprotobuf32t64` 3.21.12-8.2ubuntu0.4,
  `libusb-1.0-0` 2:1.0.27-1, `libbsd0` 0.12.1-1build1.1. `/usr/bin/adb` is a
  wrapper that prepends `/usr/lib/aarch64-linux-gnu/android` to
  `LD_LIBRARY_PATH`. The packages' copyright/license texts are included under
  `/usr/share/doc/<package>/copyright` inside the rootfs. adb and the Android
  base libraries are from AOSP (Apache-2.0); libprotobuf is BSD-3-Clause;
  libbrotli is MIT; libusb is LGPL-2.1; libbsd is BSD. See those copyright
  files for the exact terms.
- **proot**, **libtalloc**, **libandroid-shmem** — aarch64 packages from
  Termux (<https://packages.termux.dev/apt/termux-main/>). proot is GPLv2;
  sources: <https://github.com/termux/proot>, libtalloc:
  <https://talloc.samba.org/>, libandroid-shmem:
  <https://github.com/termux/libandroid-shmem>. Binaries are repackaged as
  Android native libraries and have their NEEDED library names / RPATH patched
  by `scripts/prepare-proot.sh`.
- **Apache Commons Compress** — tar extraction library (Apache-2.0).
- **AndroidX WebKit** — document-start script injection for legacy WebView
  compatibility (Apache-2.0), <https://developer.android.com/jetpack/androidx/releases/webkit>.
- **Legacy WebView polyfills** in `app/src/main/assets/dsh_compat.js` — adapted
  from `@dsh-android/dsh-host-web-compat` (MIT), <https://github.com/kelai141/dsh-host-web-compat>.
  MIT License, Copyright (c) 2026 kelai141. Permission is hereby granted, free
  of charge, to any person obtaining a copy of this software and associated
  documentation files (the "Software"), to deal in the Software without
  restriction, including without limitation the rights to use, copy, modify,
  merge, publish, distribute, sublicense, and/or sell copies of the Software,
  and to permit persons to whom the Software is furnished to do so, subject to
  the following conditions: the above copyright notice and this permission
  notice shall be included in all copies or substantial portions of the
  Software. THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
  EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
  MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO
  EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM,
  DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR
  OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE
  OR OTHER DEALINGS IN THE SOFTWARE.

- **Shizuku SDK** (`app/libs/shizuku-{api,provider,aidl}.aar`, version 13.1.5)
  — Apache License 2.0, Copyright RikkaApps, <https://github.com/RikkaApps/Shizuku>.
  Used for the optional non-root shell bridge; Shizuku itself is a separate app
  installed by the user.
- **Android accessibility service and DSH tool plugins** — adapted from
  `woaiys3/deepseek-harness-android-app` (MIT License, Copyright (c) 2026
  woaiys3, <https://github.com/woaiys3/deepseek-harness-android-app>) for
  `AccessibilityService.java`, `LocalAuth.java`, `app/src/main/assets/dsh-plugins/`
  and the tool bridge design. Permission is hereby granted, free of charge, to
  any person obtaining a copy of this software and associated documentation
  files (the "Software"), to deal in the Software without restriction, including
  without limitation the rights to use, copy, modify, merge, publish,
  distribute, sublicense, and/or sell copies of the Software, and to permit
  persons to whom the Software is furnished to do so, subject to the following
  conditions: The above copyright notice and this permission notice shall be
  included in all copies or substantial portions of the Software. THE SOFTWARE
  IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED,
  INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
  PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
  COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER
  IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
  CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

- **Virtual-screen helper** (`app/src/main/java/com/jiurongzhaozs/dsq/vscreen/`,
  `app/src/main/assets/vscreen_shizuku.jar`, compiled by
  `scripts/build-vscreen.sh`) — derived from the virtual-screen/Operit code in
  `woaiys3/deepseek-harness-android-app`, which is licensed under the GNU
  Lesser General Public License v3.0 (LGPL-3.0). Source is included in this
  repository; upstream: <https://github.com/woaiys3/deepseek-harness-android-app>.
  The helper runs only as an optional root/Shizuku shell process and is built
  reproducibly from the included source. LGPL-3.0 text:
  <https://www.gnu.org/licenses/lgpl-3.0.html>.

The Android wrapper source in this repository is provided as-is for personal
use and has no affiliation with DeepSeek.
