#!/usr/bin/env python3
"""Check whether an APK can survive a package-id rewrite.

Renaming the application id means the app can no longer prove it is the app
the vendor shipped. Apps that check their own signature at runtime -- the
Google Play family most of all -- will refuse to start. Warning about that
before spending ten minutes on a rebuild is the whole point of this script.

The check is a heuristic over the static APK. It cannot prove a runtime check
is absent; it only tells you what the APK shows.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import zipfile
from pathlib import Path

# Strings that show up in apps verifying their own signature.
SIGNATURE_MARKERS = [
    b'getPackageInfo', b'GET_SIGNING_CERTIFICATES', b'GET_SIGNATURES',
    b'SigningInfo', b'signingInfo', b'hasSigningCertificate',
    b'PackageManager.PERMISSION_GRANTED',
    b'com.android.vending', b'com.google.android.gms',
]

# Assets that are commonly present in integrity-checked apps.
INTEGRITY_ASSETS = [
    'assets/IntegrityInfo',
    'assets/META-INF/com',
    'assets/tinker_config',
    'assets/appbrand',
    'assets/apps签名',
]

# Byte patterns of the Play "install id" style signature blobs.
PLAY_PROTECTION_HINTS = [
    b'\x00com.android.vending',
]


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def scan(apk: Path) -> dict:
    findings = {
        'signature_api': False,
        'play_services': False,
        'integrity_assets': [],
        'signing_block': False,
        'native_integrity': False,
        'uses_play': False,
    }
    with zipfile.ZipFile(apk) as z:
        names = z.namelist()
        for n in names:
            for hint in INTEGRITY_ASSETS:
                if n.startswith(hint) or hint in n:
                    findings['integrity_assets'].append(n)
                    break
        if any(n.startswith('META-INF/') and n.endswith('.SF') for n in names):
            findings['signing_block'] = True

        for n in names:
            if not (n.endswith('.dex') or n.startswith('lib/') and n.endswith('.so')):
                continue
            try:
                blob = z.read(n)
            except (KeyError, RuntimeError, zipfile.BadZipFile):
                continue
            if any(m in blob for m in SIGNATURE_MARKERS):
                findings['signature_api'] = True
            if any(m in blob for m in PLAY_PROTECTION_HINTS):
                findings['play_services'] = True
            if n.startswith('lib/') and b'com.android.vending' in blob:
                findings['native_integrity'] = True
    return findings


def verdict(f: dict) -> tuple[str, list[str]]:
    """(level, reasons). level is 'ok' | 'warn' | 'blocked'."""
    reasons: list[str] = []
    level = 'ok'

    if f['signature_api'] and f['play_services']:
        level = 'blocked'
        reasons.append('app reads its own signing certificate and talks to Google Play '
                       '(com.android.vending) -- it will very likely refuse to start '
                       'after the package id changes')
    elif f['signature_api']:
        level = 'warn'
        reasons.append('app reads its own signing certificate -- it may refuse to start '
                       'after the package id changes')
    elif f['play_services']:
        level = 'warn'
        reasons.append('app links Google Play services -- the install may be rejected '
                       'as an unauthorised copy')

    if f['integrity_assets']:
        level = 'blocked' if level != 'blocked' else level
        reasons.append('ships integrity-check assets: ' + ', '.join(f['integrity_assets'][:3]))

    if f['native_integrity']:
        level = 'blocked' if level != 'blocked' else level
        reasons.append('native libraries check for Google Play -- the app will very '
                       'likely refuse to start')

    if not reasons:
        reasons.append('no obvious self-signature check found in the static APK')

    return level, reasons


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('apk', type=Path)
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args()

    f = scan(args.apk)
    level, reasons = verdict(f)

    if args.json:
        import json
        print(json.dumps({'apk': str(args.apk), 'level': level,
                          'reasons': reasons, 'signals': f}, ensure_ascii=False, indent=2))
    else:
        log(f'{args.apk.name}: {level.upper()}')
        for r in reasons:
            log(f'  - {r}')

    return {'ok': 0, 'warn': 0, 'blocked': 1}[level]


if __name__ == '__main__':
    sys.exit(main())
