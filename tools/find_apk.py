#!/usr/bin/env python3
"""Find an APK on the device by package id or by the name under its icon.

The file name is no help: an app that was exported or backed up is often
called something like app39.apk or NedOKawG.apk. The only reliable way to
tell one APK from another is to read the package id out of it, and to read
the label out of the resources.

    tools/find_apk.py --list
    tools/find_apk.py --package com.example.app
    tools/find_apk.py --name "夸克"
    tools/find_apk.py --name "夸克" --path /sdcard/Download

Every match is printed as a line that can be piped into clone.sh:

    /sdcard/Download/foo/app39.apk
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
AAPT2 = HERE / "aapt2"

# Where an app's own installer usually ends up on a phone. The device's
# shared storage is the only place a script can read without extra rights.
DEFAULT_ROOTS = [
    "/sdcard/Download",
    "/sdcard/MyHarmonyOSDevice/Download",
    "/sdcard/Applications",
    "/sdcard/Apk",
]

# The folder the clones are written to. It sits inside one of the roots
# above, so without this the tool finds the clones it made last time and
# offers to clone those again.
OUTPUT_DIR = os.environ.get("APK_CLONE_OUT_DIR", "/sdcard/Download/apk-clone")

# Skip the noisy corners: a phone's storage has tens of thousands of small
# files and walking all of it for one APK takes minutes.
SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", "music", "语音工坊发布",
    "归档", "backup", "cache", ".thumbnails",
}
MAX_DEPTH = 6
MAX_FILES = 4000


def find_aapt2() -> str | None:
    """The aapt2 wrapper, or the real thing if this is an x86_64 machine."""
    if AAPT2.exists() and os.access(AAPT2, os.X_OK):
        return str(AAPT2)
    for candidate in ("aapt2", "aapt"):
        path = shutil_which(candidate)
        if path:
            return path
    return None


def shutil_which(name: str) -> str | None:
    from shutil import which

    return which(name)


def iter_apks(roots: list[str]):
    """Every .apk under the given roots, without walking too deep."""
    seen = 0
    for root in roots:
        root_path = Path(root)
        if not root_path.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root_path):
            # The clones this tool made are not candidates for being
            # cloned again.
            if Path(dirpath).resolve() == Path(OUTPUT_DIR).resolve():
                dirnames[:] = []
                continue
            depth = len(Path(dirpath).relative_to(root_path).parts)
            if depth >= MAX_DEPTH:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for name in filenames:
                if not name.lower().endswith(".apk"):
                    continue
                seen += 1
                if seen > MAX_FILES:
                    return
                yield Path(dirpath) / name


class ApkInfo:
    """What we can learn about an APK without unpacking it."""

    def __init__(self, path: Path):
        self.path = path
        self.package = ""
        self.label = ""
        self.version = ""

    @property
    def ok(self) -> bool:
        return bool(self.package)


def read_with_aapt2(path: Path, aapt2: str | None) -> ApkInfo:
    info = ApkInfo(path)
    if not aapt2:
        return info
    try:
        out = subprocess.run(
            [aapt2, "dump", "badging", str(path)],
            capture_output=True, text=True, timeout=120,
        ).stdout
    except (subprocess.TimeoutExpired, OSError):
        return info
    m = re.search(r"package: name='([^']+)'", out)
    if m:
        info.package = m.group(1)
    m = re.search(r"versionName='([^']+)'", out)
    if m:
        info.version = m.group(1)
    m = re.search(r"application-label(?:-[^:]+)?:'([^']*)'", out)
    if m:
        info.label = m.group(1)
    return info


def read_from_zip(path: Path) -> ApkInfo:
    """A slow but dependable fallback that needs no tools at all.

    The package id is written into the manifest as a plain string, and the
    label often sits in resources.arsc, which is binary -- but the package
    id is enough to answer most questions.
    """
    info = ApkInfo(path)
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
    except (zipfile.BadZipFile, OSError):
        return info
    if "AndroidManifest.xml" not in names:
        return info
    try:
        with zipfile.ZipFile(path) as zf:
            blob = zf.read("AndroidManifest.xml")
    except (OSError, KeyError):
        return info
    # The binary manifest keeps its strings in a string pool; the package
    # id shows up there as readable ASCII.
    for m in re.finditer(rb"[a-zA-Z][a-zA-Z0-9_.]{4,}", blob):
        text = m.group(0).decode("ascii", "ignore")
        if text.count(".") >= 2 and not text.startswith("android."):
            info.package = text
            break
    return info


def collect(roots: list[str], aapt2: str | None) -> list[ApkInfo]:
    infos: list[ApkInfo] = []
    for apk in iter_apks(roots):
        info = read_with_aapt2(apk, aapt2)
        if not info.ok:
            info = read_from_zip(apk)
        if info.ok:
            infos.append(info)
    return infos


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--package", help="match this package id exactly")
    ap.add_argument("--name", help="match this app name, case-insensitively")
    ap.add_argument("--path", action="append", default=[],
                    help="search this directory instead of the defaults")
    ap.add_argument("--list", action="store_true",
                    help="list every APK found, with its package and label")
    args = ap.parse_args()

    roots = args.path or DEFAULT_ROOTS
    aapt2 = find_aapt2()
    infos = collect(roots, aapt2)

    if args.list:
        for info in sorted(infos, key=lambda i: (i.label, i.package)):
            print(f"{info.path}\t{info.package}\t{info.label}\t{info.version}")
        return 0

    if not args.package and not args.name:
        ap.error("give --package, --name or --list")

    hits = []
    for info in infos:
        if args.package and info.package != args.package:
            continue
        if args.name and args.name.lower() not in info.label.lower():
            continue
        hits.append(info)

    if not hits:
        print(f"nothing matched (searched {', '.join(roots)})", file=sys.stderr)
        return 1

    for info in hits:
        print(info.path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
