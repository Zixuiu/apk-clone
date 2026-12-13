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

# A packed app keeps the real code encrypted in assets and unpacks it at
# runtime. The classes the manifest names are not in the dex at all, and the
# packer usually checks the signature before it hands over the code. Such an
# app cannot be cloned -- not by this tool and not by any other that has to
# re-sign it.
PACKER_ASSET_SUFFIXES = ('.eda', '.dat', '.bin', '.dex', '.so')


def looks_packed(z: zipfile.ZipFile) -> tuple[bool, list[str]]:
    """Whether the APK is a packed/protected build, and what gave it away.

    A packed app keeps the real code encrypted in assets and unpacks it at
    runtime. The classes the manifest names are not in the dex at all, and
    the packer usually checks the signature before it hands over the code.
    Such an app cannot be cloned -- not by this tool and not by any other
    that has to re-sign it.

    Two things have to be true together: the dex is far too small to hold
    the app, and there is an opaque blob in assets where the real code
    hides. A Flutter app also keeps its code out of the dex, but it puts it
    in libapp.so where it can be read, and its dex is still megabytes big.
    """
    names = z.namelist()
    reasons: list[str] = []

    dex_names = [n for n in names if n.endswith('.dex')]
    if not dex_names:
        return True, ['the APK has no dex at all']

    dex_size = 0
    for n in dex_names:
        try:
            dex_size += z.getinfo(n).file_size
        except KeyError:
            pass

    # A plain app's dex is megabytes. A packed app's is a few kilobytes:
    # just a loader and an Application subclass.
    if dex_size >= 1 * 1024 * 1024:
        return False, []

    reasons.append(f'the dex is only {dex_size} bytes -- the real code is not in it')

    # An opaque blob in assets is where the packed code hides.
    for n in names:
        if not n.startswith('assets/'):
            continue
        base = n.rsplit('/', 1)[-1].lower()
        if not base.endswith(PACKER_ASSET_SUFFIXES):
            continue
        if base.endswith(('.json', '.txt', '.xml', '.png', '.jpg', '.prof', '.profm')):
            continue
        info = z.getinfo(n)
        if info.file_size > 100_000:
            reasons.append(f'assets/{n.rsplit("/", 1)[-1]} ({info.file_size} bytes) '
                           'looks like packed code')
            break

    if len(reasons) < 2:
        # A tiny dex with nothing suspicious next to it is just a small app.
        return False, []

    return True, reasons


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
        'packed': False,
        'packer_reasons': [],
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

        packed, packer_reasons = looks_packed(z)
        findings['packed'] = packed
        findings['packer_reasons'] = packer_reasons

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

    if f.get('packed'):
        level = 'blocked'
        for r in f.get('packer_reasons', []):
            reasons.append(r)
        reasons.append('this app is packed: the real code is encrypted and unpacked at '
                       'runtime, and the packer checks the signature before it does that -- '
                       'a re-signed clone will not start')
    elif f['signature_api'] and f['play_services']:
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
        level = 'blocked'
        reasons.append('ships integrity-check assets: ' + ', '.join(f['integrity_assets'][:3]))

    if f['native_integrity']:
        level = 'blocked'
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
