# Third-party components

This project bundles or downloads at build time:

- **DeepSeek Harness** — official runtime executable from the PyPI wheel
  `deepseek-harness-runtime-bin==0.3.0rc2` (Linux arm64). Upstream:
  <https://github.com/deepseek-ai/deepseek-harness>. The executable is copied
  unmodified into the rootfs.
- **Ubuntu Base 24.04 arm64** — userland root filesystem from
  <https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release/>.
- **proot**, **libtalloc**, **libandroid-shmem** — aarch64 packages from
  Termux (<https://packages.termux.dev/apt/termux-main/>). proot is GPLv2;
  sources: <https://github.com/termux/proot>, libtalloc:
  <https://talloc.samba.org/>, libandroid-shmem:
  <https://github.com/termux/libandroid-shmem>. Binaries are repackaged as
  Android native libraries and have their NEEDED library names / RPATH patched
  by `scripts/prepare-proot.sh`.
- **Apache Commons Compress** — tar extraction library (Apache-2.0).

The Android wrapper source in this repository is provided as-is for personal
use and has no affiliation with DeepSeek.
