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

# Run a command with root rights. Not every machine has sudo -- an arm64
# phone running Ubuntu under proot often does not -- and a missing sudo
# would leave the setup half done and looking like it worked.
as_root() {
  if [ "$(id -u)" -eq 0 ]; then
    "$@"
  elif command -v sudo >/dev/null; then
    sudo "$@"
  else
    echo "need root for: $*" >&2
    exit 1
  fi
}

ARCH="$(uname -m)"
QEMU_PREFIX=/tmp/apk-clone-amd64
BUILD_TOOLS_VERSION=r34
BUILD_TOOLS_URL="https://dl.google.com/android/repository/build-tools_${BUILD_TOOLS_VERSION}-linux.zip"
APKTOOL_VERSION=2.11.1

say "checking the basics"
for tool in java curl unzip; do
  command -v "$tool" >/dev/null || { echo "missing: $tool" >&2; exit 1; }
done
java -version 2>&1 | head -1

# Adding amd64 as a foreign architecture makes apt look for amd64 packages
# in EVERY configured source. An arm64 phone points at ports.ubuntu.com,
# and the /ubuntu-ports/ tree there has no amd64 packages at all -- apt
# then fails with a 404 on every index. So the existing sources have to
# be pinned to the host architecture, and amd64 gets its own source.
#
# This has to happen before the first apt call: once amd64 is a known
# architecture, every update looks for it everywhere.
if [ "$ARCH" = "aarch64" ] || [ "$ARCH" = "arm64" ]; then
  if ! dpkg --print-foreign-architectures | grep -q amd64; then
    as_root dpkg --add-architecture amd64
  fi

  say "pinning the existing sources to $ARCH"
  for src in /etc/apt/sources.list.d/*.sources; do
    [ -f "$src" ] || continue
    grep -q '^Architectures:' "$src" && continue
    as_root sed -i "s/^Types: deb$/Types: deb\nArchitectures: $ARCH/" "$src"
  done
  for src in /etc/apt/sources.list.d/*.list; do
    [ -f "$src" ] || continue
    grep -q 'arch=' "$src" && continue
    as_root sed -i "s/^\(deb .*\)$/\1 arch=$ARCH/" "$src"
  done

  if [ ! -f /etc/apt/sources.list.d/ubuntu-amd64.sources ]; then
    as_root tee /etc/apt/sources.list.d/ubuntu-amd64.sources >/dev/null <<'EOF'
Types: deb
URIs: http://archive.ubuntu.com/ubuntu/
Suites: noble noble-updates noble-security
Components: main universe
Architectures: amd64
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
EOF
  fi
fi

say "installing the distro packages"
sudo_apt() { as_root apt-get "$@"; }
sudo_apt update -qq
sudo_apt install -y -qq aapt apksigner zipalign qemu-user-static || true

# The openjdk postinst wants a man directory that is missing on some images.
sudo_apt install -y -qq openjdk-17-jdk-headless || true
sudo_apt install -y -qq openjdk-21-jdk-headless || true
if [ ! -d /usr/share/man/man1 ]; then
  as_root mkdir -p /usr/share/man/man1
  as_root dpkg --configure -a || true
fi

say "installing apktool"
APKTOOL="$TOOLS/apktool.jar"
# The toolchain is the same for every checkout on this device, and fetching
# it costs about 140MB over a mobile connection. Keep it in one place
# outside the checkout so that a second clone of the project costs nothing
# to set up.
APK_CLONE_CACHE="${APK_CLONE_CACHE:-$HOME/.dsh/apk-clone/cache}"
mkdir -p "$APK_CLONE_CACHE"

# The question is not "is the file there?" but "does it run?". A download
# that dies half way through leaves a truncated jar behind, and checking
# only for the file would mistake that for an installed toolchain -- and
# then never download it again.
if ! python3 "$TOOLS/check_toolchain.py" --jar "$APKTOOL" --quiet; then
  # A good copy from another checkout is worth more than another download.
  if python3 "$TOOLS/check_toolchain.py" --jar "$APK_CLONE_CACHE/apktool.jar" --quiet; then
    cp "$APK_CLONE_CACHE/apktool.jar" "$APKTOOL"
    echo "    took apktool from the cache"
  else
    # Pinned: 2.11.1 is the release this tool was built and tested against.
    # A newer apktool may call aapt2 differently, so the version is not
    # "latest".
    #
    # The asset is named after the version -- there is no plain `apktool.jar`
    # on the release page.
    URL="https://github.com/iBotPeaches/Apktool/releases/download/v${APKTOOL_VERSION}/apktool_${APKTOOL_VERSION}.jar"
    # GitHub is unreliable over a phone's mobile connection: the transfer
    # often dies half way through and leaves a truncated jar that java then
    # refuses to open. Retry, and check the result is a real jar before
    # keeping it.
    for attempt in 1 2 3 4 5; do
      rm -f "$APKTOOL"
      if curl -fsSL --retry 3 --retry-delay 3 --connect-timeout 20 --max-time 300 \
           "$URL" -o "$APKTOOL" \
         && python3 "$TOOLS/check_toolchain.py" --jar "$APKTOOL" --quiet; then
        break
      fi
      echo "    download attempt $attempt failed, retrying" >&2
      sleep 5
    done
    if ! python3 "$TOOLS/check_toolchain.py" --jar "$APKTOOL" --quiet; then
      rm -f "$APKTOOL"
      echo "could not download a working apktool.jar; put one at $APKTOOL" >&2
      exit 1
    fi
    cp "$APKTOOL" "$APK_CLONE_CACHE/apktool.jar"
  fi
fi
java -jar "$APKTOOL" --version
if [ "$ARCH" = "aarch64" ] || [ "$ARCH" = "arm64" ]; then
  say "setting up aapt2 under qemu (arm64 host)"

  if [ ! -e "$QEMU_PREFIX/lib64/ld-linux-x86-64.so.2" ]; then
    say "unpacking the amd64 runtime libraries"
    tmp="$(mktemp -d)"
    # The download has to ask for the amd64 packages explicitly: apt would
    # otherwise pick the host's own architecture.
    (cd "$tmp" && apt-get download -o APT::Architecture=amd64 \
        -o APT::Architectures::=amd64 libc6:amd64 libgcc-s1:amd64)
    for deb in "$tmp"/*.deb; do dpkg-deb -x "$deb" "$QEMU_PREFIX"; done
    rm -rf "$tmp"
    mkdir -p "$QEMU_PREFIX/lib64"
    ln -sf ../usr/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2 \
      "$QEMU_PREFIX/lib64/ld-linux-x86-64.so.2"
  fi
  say "downloading build-tools $BUILD_TOOLS_VERSION"
  mkdir -p "$TOOLS"
  zip="$TOOLS/build-tools.zip"
  # The zip is over a hundred megabytes; on a phone connection it often
  # needs a few tries. A truncated zip is worse than none: unzip fails
  # halfway through and leaves a half-extracted directory behind.
  if [ ! -x "$TOOLS/android-r34/aapt2" ]; then
    # Another checkout may already have the unpacked directory. That is
    # worth more than the download, and it is what gets cached below --
    # the zip itself is not kept, because the unpacked form is what is
    # actually used and the zip is a hundred megabytes of nothing else.
    if [ -x "$APK_CLONE_CACHE/android-r34/aapt2" ]; then
      rm -rf "$TOOLS/android-r34"
      cp -a "$APK_CLONE_CACHE/android-r34" "$TOOLS/android-r34"
      echo "    took build-tools from the cache"
    else
      if [ ! -f "$zip" ] || ! unzip -tq "$zip" >/dev/null 2>&1; then
        rm -f "$zip"
        for attempt in 1 2 3 4 5; do
          rm -f "$zip"
          if curl -fsSL --retry 3 --retry-delay 3 --connect-timeout 20 --max-time 900 \
               "$BUILD_TOOLS_URL" -o "$zip" \
             && unzip -tq "$zip" >/dev/null 2>&1; then
            break
          fi
          echo "    download attempt $attempt failed, retrying" >&2
          sleep 5
        done
        if ! unzip -tq "$zip" >/dev/null 2>&1; then
          rm -f "$zip"
          echo "could not download a valid build-tools zip" >&2
          exit 1
        fi
      fi
      rm -rf "$TOOLS/android-r34"
      unzip -q "$zip" -d "$TOOLS/build-tools-tmp"
      mv "$TOOLS/build-tools-tmp"/android-* "$TOOLS/android-r34"
      rm -rf "$TOOLS/build-tools-tmp"
      rm -f "$zip"
      rm -rf "$APK_CLONE_CACHE/android-r34"
      cp -a "$TOOLS/android-r34" "$APK_CLONE_CACHE/android-r34"
    fi
  fi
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
    cp -a "$TOOLS/android-r34" "$PREFIX/android-r34"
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
  #
  # The check has to look inside the jar: re-running the script on an
  # already-patched jar would unpack the wrapper and put it back, which
  # works but wastes a few hundred megabytes of copying.
  patched="$(unzip -p "$APKTOOL" prebuilt/linux/aapt2 2>/dev/null || true)"
  case "$patched" in
    *APK_CLONE_AAPT2*|*qemu-x86_64-static*)
      echo "    apktool already uses the wrapper" ;;
    *)
      tmpjar="$(mktemp -d)"
      (cd "$tmpjar" && unzip -q "$APKTOOL")
      if [ ! -d "$tmpjar/prebuilt/linux" ]; then
        mkdir -p "$tmpjar/prebuilt/linux"
      fi
      cp "$TOOLS/aapt2" "$tmpjar/prebuilt/linux/aapt2"
      cp "$TOOLS/aapt2" "$tmpjar/prebuilt/linux/aapt2_64"
      chmod +x "$tmpjar/prebuilt/linux/aapt2" "$tmpjar/prebuilt/linux/aapt2_64"
      (cd "$tmpjar" && zip -qr "$APKTOOL.new" .)
      rm -rf "$tmpjar"
      mv "$APKTOOL.new" "$APKTOOL"
      echo "    patched $APKTOOL" ;;
  esac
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
