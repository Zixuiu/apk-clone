#!/usr/bin/env bash
# Make a clone of an app and say where the result ended up.
#
#   scripts/make_clone.sh --name "夸克"
#   scripts/make_clone.sh --name "夸克" --label "夸克分身"
#   scripts/make_clone.sh --package com.example.app
#   scripts/make_clone.sh --apk /path/to/app.apk
#   scripts/make_clone.sh --apk /path/to/app.apk --id com.example.myclone
#
# The point is that one question -- which app -- is all the caller has to
# answer. Everything else (finding the APK, picking a package id that does
# not clash, signing, putting the file where a person can tap it) happens
# here.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TOOLS="$HERE/tools"

APP_NAME=""; PKG=""; APK=""; LABEL=""; OUT_DIR=""; NEW_ID=""; REPLACE=""
KS="$HOME/.dsh/apk-clone/clone.jks"

usage() {
  cat <<'EOF'
Usage: make_clone.sh (--name <app name> | --package <package id> | --apk <file>)

  --name      the name under the app's icon, e.g. "夸克"
  --package   the package id of the app to clone, e.g. com.example.app
  --apk       a specific APK file to use instead of searching for one
  --label     the label for the clone (default: "<name>分身")
  --id        the package id for the clone (default: "<original>.clone")
  --replace   allow an id that is already on the device -- for upgrading a
              clone that is already installed
  --out       output directory (default: /sdcard/Download/apk-clone)
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --name) APP_NAME="$2"; shift 2 ;;
    --package) PKG="$2"; shift 2 ;;
    --apk) APK="$2"; shift 2 ;;
    --label) LABEL="$2"; shift 2 ;;
    --id) NEW_ID="$2"; shift 2 ;;
    --replace) REPLACE="1"; shift ;;
    --out) OUT_DIR="$2"; shift 2 ;;
    --ks) KS="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage; exit 2 ;;
  esac
done

[[ -n "$APP_NAME$PKG$APK" ]] || { usage; exit 2; }
[[ -n "$OUT_DIR" ]] || OUT_DIR="${APK_CLONE_OUT_DIR:-/sdcard/Download/apk-clone}"
[[ -n "$LABEL" ]] || LABEL="${APP_NAME:-分身}分身"

if ! python3 "$TOOLS/check_toolchain.py" --jar "$TOOLS/apktool.jar" --quiet; then
  cat >&2 <<EOF
the toolchain is not working -- apktool cannot be run.

That usually means the download was cut short and left a broken file
behind. Run scripts/setup_toolchain.sh to fetch it again; it will replace
the damaged file.
EOF
  exit 1
fi

if ! python3 "$TOOLS/check_toolchain.py" --aapt2 "$TOOLS/aapt2" --quiet; then
  cat >&2 <<EOF
the toolchain is not working -- aapt2 cannot be run.

Run scripts/setup_toolchain.sh to fetch it again.
EOF
  exit 1
fi

# ---------------------------------------------------------------- find it
if [[ -z "$APK" ]]; then
  echo "==> looking for the app"
  find_args=()
  [[ -n "$APP_NAME" ]] && find_args+=(--name "$APP_NAME")
  [[ -n "$PKG" ]] && find_args+=(--package "$PKG")
  mapfile -t hits < <(python3 "$TOOLS/find_apk.py" "${find_args[@]}" || true)

  if [[ ${#hits[@]} -eq 0 ]]; then
    cat >&2 <<EOF
could not find that app on this device.

Searched the download folders for an APK whose package id or icon name
matches. If the app is installed but was never exported to shared storage,
its APK is not readable from here -- pull it out of the device first (the
system's own backup or export feature works), then rerun with --apk.

The APKs that are readable right now:
EOF
    python3 "$TOOLS/find_apk.py" --list >&2 || true
    exit 1
  fi

  # Several matches means several apps with that name. Take the one whose
  # package id matches exactly if there is one, otherwise the first.
  APK="${hits[0]}"
  if [[ -n "$PKG" ]]; then
    for hit in "${hits[@]}"; do
      if [[ "$(python3 "$TOOLS/find_apk.py" --package "$PKG" 2>/dev/null | grep -Fx "$hit")" ]]; then
        APK="$hit"; break
      fi
    done
  fi
  echo "    found: $APK"
fi

[[ -f "$APK" ]] || { echo "no such APK: $APK" >&2; exit 1; }

# ------------------------------------------------------------- can it be?
# A packed app cannot be cloned: its real code is encrypted and the packer
# checks the signature before unpacking it. Saying so now is better than
# spending ten minutes on a build that cannot work.
echo "==> checking that this app can be cloned"
python3 "$TOOLS/check_clonable.py" "$APK" || {
  echo >&2
  echo "this app cannot be cloned. See the reasons above." >&2
  exit 1
}

# ------------------------------------------------------------- pick an id
read_pkg() {
  "$TOOLS/aapt2" dump badging "$1" 2>/dev/null \
    | sed -n "s/^package: name='\([^']*\)'.*/\1/p" | head -1
}

ORIG_PKG="$(read_pkg "$APK")"
if [[ -z "$ORIG_PKG" ]]; then
  echo "could not read the package id out of $APK" >&2
  exit 1
fi
echo "    original package: $ORIG_PKG"

if [[ -n "$NEW_ID" ]]; then
  NEW_PKG="$NEW_ID"
  [[ "$NEW_PKG" == "$ORIG_PKG" ]] && {
    echo >&2
    echo "the clone needs a package id of its own -- it cannot be" >&2
    echo "'$ORIG_PKG', because that is the original app's id." >&2
    exit 1
  }
  clash="$(python3 "$TOOLS/find_apk.py" --package "$NEW_PKG" 2>/dev/null || true)"
  if [[ -n "$clash" && -z "$REPLACE" ]]; then
    echo >&2
    echo "the package id '$NEW_PKG' is already taken by another app on this" >&2
    echo "device. Two apps cannot share a package id -- pick another one." >&2
    exit 1
  fi
  [[ -n "$clash" ]] && echo "    replacing the clone with package id '$NEW_PKG'"
else
  # The new id has to differ from the original, and it must not already be
  # taken by something on the device -- two apps cannot share a package id.
  NEW_PKG="${ORIG_PKG}.clone"
  n=2
  while true; do
    clash="$(python3 "$TOOLS/find_apk.py" --package "$NEW_PKG" 2>/dev/null || true)"
    [[ -z "$clash" ]] && break
    NEW_PKG="${ORIG_PKG}.clone${n}"
    n=$((n + 1))
    [[ $n -gt 50 ]] && { echo "could not find a free package id" >&2; exit 1; }
  done
fi
echo "    clone package:   $NEW_PKG"

# ----------------------------------------------------------------- build
# The name of the file on the phone. The name of the APK on the device is
# no help -- exported apps are called things like app39.apk -- so the name
# under the app's icon is used instead. That is the name the person knows
# the app by, and it is the one they will recognise in the file manager.
ICON_NAME="$(python3 "$TOOLS/find_apk.py" --list 2>/dev/null \
  | awk -F'\t' -v p="$ORIG_PKG" '$2 == p {print $3; exit}')"
[[ -n "$ICON_NAME" ]] || ICON_NAME="$APP_NAME"
[[ -n "$ICON_NAME" ]] || ICON_NAME="$ORIG_PKG"

# The file name has to work as a file name: no slashes, and nothing that
# a file manager would treat as something else.
ICON_NAME="$(printf '%s' "$ICON_NAME" | tr '/\n\t' '___' | tr -d '\000' | cut -c1-60)"
FILE_NAME="${ICON_NAME}分身.apk"

# If that name is taken by an older clone, add a number rather than
# overwriting it -- the previous one may still be installed.
n=2
while [[ -e "$OUT_DIR/$FILE_NAME" ]]; do
  FILE_NAME="${ICON_NAME}分身-$n.apk"
  n=$((n + 1))
  [[ $n -gt 50 ]] && { echo "could not find a free file name" >&2; exit 1; }
done

exec "$HERE/scripts/clone.sh" \
  --apk "$APK" --name "$LABEL" --id "$NEW_PKG" --out "$OUT_DIR" \
  --ks "$KS" --file "$FILE_NAME"
