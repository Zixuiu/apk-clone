#!/usr/bin/env bash
# Install everything apk-clone needs: JDK, apktool, aapt2, zipalign, apksigner.
#
# The awkward part is aapt2. apktool ships an x86_64 binary that will not run
# on arm64 (most phones). The aapt2 in the distro repositories is too old: it
# rejects --no-compile-sdk-metadata and cannot read a modern framework's arsc.
# The fix that works: Google's build-tools aapt2 (x86_64) run under
# qemu-user-static with the amd64 runtime libraries unpacked separately.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TOOLS="$HERE/tools"

say() { printf '\n==> %s\n' "$*"; }

ARCH="$(uname -m)"
QEMU_PREFIX=/tmp/apk-clone-amd64
BUILD_TOOLS_VERSION=r34
BUILD_TOOLS_URL="https://dl.google.com/android/repository/build-tools_${BUILD_TOOLS_VERSION}-linux.zip"

say "checking the basics"
for tool in java curl unzip; do
  command -v "$tool" >/dev/null || { echo "missing: $tool" >&2; exit 1; }
done
java -version 2>&1 | head -1

say "installing the distro packages"
sudo_apt() {
  if [ "$(id -u)" -eq 0 ]; then apt-get "$@"; else sudo apt-get "$@"; fi
}
sudo_apt update -qq
sudo_apt install -y -qq aapt apksigner zipalign qemu-user-static || true

# The openjdk postinst wants a man directory that is missing on some images.
sudo_apt install -y -qq openjdk-17-jdk-headless || true
sudo_apt install -y -qq openjdk-21-jdk-headless || true
if [ ! -d /usr/share/man/man1 ]; then
  sudo mkdir -p /usr/share/man/man1
  sudo dpkg --configure -a || true
fi

say "installing apktool"
APKTOOL="$TOOLS/apktool.jar"
if [ ! -f "$APKTOOL" ]; then
  # Pinned: 2.11.1 is the release this tool was built and tested against.
  # The "latest" URL moves, and a new apktool may call aapt2 differently.
  URL="https://github.com/iBotPeaches/Apktool/releases/download/v2.11.1/apktool.jar"
  curl -fsSL "$URL" -o "$APKTOOL" || {
    echo "could not download apktool.jar; put one at $APKTOOL" >&2
    exit 1
  }
fi
java -jar "$APKTOOL" --version
if [ "$ARCH" = "aarch64" ] || [ "$ARCH" = "arm64" ]; then
  say "setting up aapt2 under qemu (arm64 host)"

  if ! dpkg --print-foreign-architectures | grep -q amd64; then
    sudo dpkg --add-architecture amd64
  fi
  if [ ! -f /etc/apt/sources.list.d/ubuntu-amd64.sources ]; then
    sudo tee /etc/apt/sources.list.d/ubuntu-amd64.sources >/dev/null <<'EOF'
Types: deb
URIs: http://archive.ubuntu.com/ubuntu/
Suites: noble noble-updates
Components: main universe
Architectures: amd64
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
EOF
  fi
  sudo_apt update -qq

  if [ ! -e "$QEMU_PREFIX/lib64/ld-linux-x86-64.so.2" ]; then
    say "unpacking the amd64 runtime libraries"
    tmp="$(mktemp -d)"
    (cd "$tmp" && apt-get download libc6:amd64 libgcc-s1:amd64)
    for deb in "$tmp"/*.deb; do dpkg-deb -x "$deb" "$QEMU_PREFIX"; done
    rm -rf "$tmp"
    mkdir -p "$QEMU_PREFIX/lib64"
    ln -sf ../usr/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2 \
      "$QEMU_PREFIX/lib64/ld-linux-x86-64.so.2"
  fi

  say "downloading build-tools $BUILD_TOOLS_VERSION"
  mkdir -p "$TOOLS"
  zip="$TOOLS/build-tools.zip"
  [ -f "$zip" ] || curl -fsSL "$BUILD_TOOLS_URL" -o "$zip"
  if [ ! -x "$TOOLS/android-r34/aapt2" ]; then
    rm -rf "$TOOLS/android-r34"
    unzip -q "$zip" -d "$TOOLS/build-tools-tmp"
    mv "$TOOLS/build-tools-tmp"/android-* "$TOOLS/android-r34"
    rm -rf "$TOOLS/build-tools-tmp"
  fi

  # Also keep a copy under a fixed prefix outside the checkout. The wrapper
  # inside apktool.jar is extracted to a temporary directory before it runs,
  # so it cannot rely on the checkout layout and needs a stable path.
  PREFIX="${HOME:-/root}/.dsh/apk-clone"
  mkdir -p "$PREFIX"
  if [ ! -x "$PREFIX/android-r34/aapt2" ]; then
    rm -rf "$PREFIX/android-r34"
    cp -r "$TOOLS/android-r34" "$PREFIX/android-r34"
  fi

  AAPT2_BIN="$TOOLS/android-r34/aapt2"
  # The wrapper is copied inside apktool.jar too, and apktool extracts it to
  # a temporary directory before running it. So the wrapper has to find
  # aapt2 by absolute path, not by looking next to itself.
  #
  # tools/aapt2 is the portable wrapper and is not regenerated here: it is
  # part of the repository and knows how to look aapt2 up in several places.
  if [ ! -x "$TOOLS/aapt2" ]; then
    cat > "$TOOLS/aapt2" <<EOF
#!/bin/bash
# Google build-tools aapt2 is x86_64; this machine is arm64. Run it under
# qemu-user with the amd64 runtime unpacked separately.
exec env QEMU_LD_PREFIX="\${APK_CLONE_QEMU_PREFIX:-$QEMU_PREFIX}" \\
  qemu-x86_64-static \\
  "$AAPT2_BIN" "\$@"
EOF
    chmod +x "$TOOLS/aapt2"
  fi
  echo "aapt2 wrapper: $TOOLS/aapt2"

  say "teaching apktool to use the wrapper"
  # apktool calls the aapt2 it carries inside its own jar. That copy is
  # x86_64, so on arm64 the build dies with "could not exec". Swap it for
  # the wrapper above.
  if [ ! -f "$APKTOOL.arm64" ]; then
    tmpjar="$(mktemp -d)"
    (cd "$tmpjar" && unzip -q "$APKTOOL")
    if [ ! -d "$tmpjar/prebuilt/linux" ]; then
      mkdir -p "$tmpjar/prebuilt/linux"
    fi
    cp "$TOOLS/aapt2" "$tmpjar/prebuilt/linux/aapt2"
    cp "$TOOLS/aapt2" "$tmpjar/prebuilt/linux/aapt2_64"
    chmod +x "$tmpjar/prebuilt/linux/aapt2" "$tmpjar/prebuilt/linux/aapt2_64"
    (cd "$tmpjar" && zip -qr "$APKTOOL.arm64" .)
    rm -rf "$tmpjar"
    mv "$APKTOOL.arm64" "$APKTOOL"
  fi
  java -jar "$APKTOOL" --version
else
  say "aapt2: copying the distro one"
  cp "$(command -v aapt2)" "$TOOLS/aapt2" 2>/dev/null || true
fi

say "checking the toolchain"
for tool in zipalign apksigner; do
  command -v "$tool" >/dev/null || echo "WARNING: $tool is missing" >&2
done
"$TOOLS/aapt2" version || { echo "aapt2 does not run" >&2; exit 1; }

say "done"
cat <<'EOF'

Next:
  scripts/clone.sh --apk /path/to/app.apk --name "分身版" --id com.example.myclone
EOF
