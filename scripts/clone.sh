#!/usr/bin/env bash
# Build an APK clone: rewrite the package id, align, and self-sign.
#
#   clone.sh --apk in.apk --name "My Clone" --id com.example.clone
#
# Everything is written under the work directory; the finished APK is copied
# to --out (default: ./out).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TOOLS="$HERE/tools"

APK=""; NAME=""; NEW_ID=""; OUT_DIR=""; WORK=""; FILE_NAME=""
KEYSTORE="$HOME/.dsh/apk-clone/clone.jks"; KS_PASS="${APK_CLONE_KS_PASS:-apkclone}"
KEEP_WORK=0

# Where the finished APK lands. On a phone the point of the whole thing is
# that the file ends up somewhere the user can tap, so it goes to the
# download folder rather than staying inside the checkout.
PHONE_OUT="${APK_CLONE_OUT_DIR:-/sdcard/Download/apk-clone}"
if [ -d /sdcard/Download ]; then
  OUT_DIR="$PHONE_OUT"
else
  OUT_DIR="$HERE/out"
fi

usage() {
  cat <<'EOF'
Usage: clone.sh --apk <file.apk> --name "<label>" --id <new.package.id>

  --apk    source APK to clone
  --name   label shown under the app icon
  --id     new application id (must differ from the source)
  --out    output directory (default: /sdcard/Download/apk-clone on a phone,
           ./out elsewhere)
  --file   name of the output file (default: derived from the source name)
  --work   work directory (default: a temp dir next to the output)
  --ks     keystore path (default: ~/.dsh/apk-clone/clone.jks)
  --keep   keep the work directory
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --apk) APK="$2"; shift 2 ;;
    --name) NAME="$2"; shift 2 ;;
    --id) NEW_ID="$2"; shift 2 ;;
    --out) OUT_DIR="$2"; shift 2 ;;
    --file) FILE_NAME="$2"; shift 2 ;;
    --work) WORK="$2"; shift 2 ;;
    --ks) KEYSTORE="$2"; shift 2 ;;
    --keep) KEEP_WORK=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage; exit 2 ;;
  esac
done

[[ -n "$APK" && -n "$NAME" && -n "$NEW_ID" ]] || { usage; exit 2; }
[[ -f "$APK" ]] || { echo "no such APK: $APK" >&2; exit 2; }

command -v java   >/dev/null || { echo "java is required" >&2; exit 1; }
command -v zipalign >/dev/null || { echo "zipalign is required" >&2; exit 1; }
command -v apksigner >/dev/null || { echo "apksigner is required" >&2; exit 1; }

# apktool and aapt2 are bundled under tools/; aapt2 may need qemu on arm64.
APKTOOL="$TOOLS/apktool.jar"
[[ -f "$APKTOOL" ]] || APKTOOL="$(command -v apktool || true)"
AAPT2="$TOOLS/aapt2"
[[ -x "$AAPT2" ]] || AAPT2="$(command -v aapt2 || true)"

mkdir -p "$OUT_DIR"
[[ -n "$WORK" ]] || WORK="$(mktemp -d "${TMPDIR:-/tmp}/apk-clone.XXXXXX")"
mkdir -p "$WORK"

echo "==> checking whether $APK can survive a package id change"
"$TOOLS/check_clonable.py" "$APK" || true

echo "==> rewriting the package id to $NEW_ID"
python3 "$TOOLS/rename_package.py" \
  --apk "$APK" --out "$WORK/unsigned.apk" --new-id "$NEW_ID" \
  --aapt2 "$AAPT2" --apktool "$APKTOOL" --work "$WORK/build"

echo "==> checking that the components still resolve"
# The rewrite leaves the app's classes alone, so the manifest has to keep
# pointing at them. If it does not, the app dies on launch and no build
# error says so.
python3 "$TOOLS/check_components.py" "$WORK/build/decoded" || {
  echo "the manifest points at classes that are not there; refusing to continue" >&2
  exit 1
}

echo "==> setting the app label to $NAME"
python3 "$TOOLS/set_label.py" \
  --apk "$WORK/unsigned.apk" --out "$WORK/labeled.apk" --label "$NAME" \
  --aapt2 "$AAPT2" --apktool "$APKTOOL" --work "$WORK/build-label"

echo "==> aligning"
zipalign -f -p 4 "$WORK/labeled.apk" "$WORK/aligned.apk"

echo "==> signing"
if [[ ! -f "$KEYSTORE" ]]; then
  mkdir -p "$(dirname "$KEYSTORE")"
  keytool -genkeypair -v -keystore "$KEYSTORE" -alias apkclone \
    -keyalg RSA -keysize 2048 -validity 10950 \
    -storepass "$KS_PASS" -keypass "$KS_PASS" \
    -dname "CN=APK Clone, OU=Personal, O=Local, C=CN" >/dev/null
  echo "    created a new signing key at $KEYSTORE"
fi
apksigner sign --ks "$KEYSTORE" --ks-pass "pass:$KS_PASS" --key-pass "pass:$KS_PASS" \
  --ks-key-alias apkclone --out "$WORK/signed.apk" "$WORK/aligned.apk"

# The name of the file on the phone. The name of the source APK is no
# help -- exported apps are called things like app39.apk -- and repeating
# the package id in it makes it longer than it needs to be. So the caller
# can pass the name under the app's icon, and that is what shows up here.
if [[ -n "$FILE_NAME" ]]; then
  FINAL="$OUT_DIR/$FILE_NAME"
  [[ "$FINAL" == *.apk ]] || FINAL="$FINAL.apk"
else
  FINAL="$OUT_DIR/$(basename "${APK%.*}")-$(basename "$NEW_ID").apk"
fi
cp "$WORK/signed.apk" "$FINAL"

cat <<EOF

==> done

    分身安装包: $FINAL
    图标名称:   $NAME
    包名:       $NEW_ID
    大小:       $(stat -c%s "$FINAL") 字节

    装法: 用手机的文件管理器打开上面这个文件，点「安装」。
EOF

apksigner verify --print-certs "$FINAL" | head -4
[[ "$KEEP_WORK" -eq 1 ]] || rm -rf "$WORK"
