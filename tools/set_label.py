#!/usr/bin/env python3
"""Set the launcher label of an APK.

The label lives in `strings.xml` as `app_name`. This rewrites that one entry
and rebuilds, leaving everything else in the APK alone.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def xml_escape(value: str) -> str:
    """Escape a value for use in XML text or an attribute.

    The label comes from the user, and a label like "A & B" or one with a
    quote in it would otherwise produce a manifest that does not parse.
    """
    return (value.replace('&', '&amp;')
                 .replace('<', '&lt;')
                 .replace('>', '&gt;')
                 .replace('"', '&quot;'))


def set_label_in_tree(root: Path, label: str) -> bool:
    """Write the label into the decoded tree. Returns True if anything changed."""
    escaped = xml_escape(label)
    strings = root / 'res' / 'values' / 'strings.xml'
    changed = False

    if strings.exists():
        text = strings.read_text()
        # <string name="app_name">Old</string>
        new_text, n = re.subn(
            r'(<string\s+name="app_name"[^>]*>)(.*?)(</string>)',
            lambda m: m.group(1) + escaped + m.group(3),
            text,
            flags=re.DOTALL,
        )
        if n:
            strings.write_text(new_text)
            changed = True

    # The manifest label may be a literal instead of a resource reference.
    manifest = root / 'AndroidManifest.xml'
    if manifest.exists():
        text = manifest.read_text()
        new_text, n = re.subn(
            r'android:label="([^"@][^"]*)"',
            lambda m: f'android:label="{escaped}"',
            text,
        )
        if n:
            manifest.write_text(new_text)
            changed = True

    return changed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--apk', required=True, type=Path)
    ap.add_argument('--out', required=True, type=Path)
    ap.add_argument('--label', required=True)
    ap.add_argument('--aapt2', default='aapt2')
    ap.add_argument('--apktool', default='apktool')
    ap.add_argument('--work', required=True, type=Path)
    args = ap.parse_args()

    decoded = args.work / 'decoded'
    if not decoded.exists():
        decoded.parent.mkdir(parents=True, exist_ok=True)
        log('decoding...')
        subprocess.run(['java', '-jar', str(args.apktool), 'd', '-f', '-o', str(decoded),
                        str(args.apk)], check=True)

    if not set_label_in_tree(decoded, args.label):
        log('warning: no app_name string found; the label was left unchanged')

    log('rebuilding...')
    subprocess.run(['java', '-jar', str(args.apktool), 'b', str(decoded),
                    '-o', str(args.out)], check=True)
    log(f'wrote {args.out}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
