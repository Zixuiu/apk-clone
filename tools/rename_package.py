#!/usr/bin/env python3
"""Rename an APK's package id so a second copy can live beside the original.

The rewrite mirrors what dsh-go's own `--side` build does upstream: only the
application id changes; the Java/Kotlin class names stay put. Everything that
spells the old id out loud -- the manifest, resource XML, and string constants
inside classes.dex -- has to change with it.

Two id forms are deliberately left alone:

  * MethodChannel names (`<pkg>/channel`) live in the Dart AOT snapshot too,
    and the snapshot cannot be edited without breaking its internal offsets.
    A MethodChannel is a per-process string, so two apps sharing one is fine.
  * Anything that is not the package id (a URL, a file path) is left alone.

Usage:
    rename_package.py --apk in.apk --out out.apk --new-id com.example.clone
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

# Resource entries whose name starts with '$' are rejected by aapt2. Some apps
# ship them (apktool decodes them as `$name__0.xml`); they have to be renamed
# before a rebuild is possible.
ILLEGAL_RES_NAME = re.compile(r'^\$')

# A package id: at least two dot-separated segments, each starting with a letter.
PKG_ID = re.compile(r'^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$')

# Manifest elements whose android:name names a class the app implements. The
# class lives in the app's namespace, which the rewrite leaves alone -- the
# same way the upstream `--side` build works, where the namespace stays and
# only the applicationId gets a suffix.
#
# These are deliberately not listed: `permission`, `uses-permission` and
# `action` also use android:name, but they name identities, not classes, and
# the copy needs its own.
CLASS_ELEMENTS = frozenset({
    'activity', 'activity-alias', 'service', 'receiver', 'provider',
    'application', 'instrumentation', 'activity-provider',
})


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def read_package_id(apk: Path, aapt2: str) -> str:
    out = subprocess.run(
        [aapt2, 'dump', 'badging', str(apk)],
        capture_output=True, text=True, errors='replace',
    ).stdout
    m = re.search(r"package: name='([^']+)'", out)
    if not m:
        raise SystemExit(f'could not read the package id out of {apk.name}')
    return m.group(1)


def smali_string_literals(text: str) -> list[str]:
    """Every double-quoted literal in a smali file, escapes left as they are."""
    return re.findall(r'"([^"\\]*(?:\\.[^"\\]*)*)"', text)


def _package_id_pattern(old: str, new: str, keep_slash: bool = False) -> re.Pattern[str]:
    """A regex that matches `old` only where it is a whole package id.

    A package id is a dotted name. It is a whole token when the character
    before it does not continue a name and the character after it does not
    continue the name into a *different* id.

    The awkward case is a new id that extends the old one (`com.a` ->
    `com.a.clone`). Once rewritten, the text holds `com.a.clone`, and the
    `com.a` inside it must not match again -- otherwise a second pass turns
    it into `com.a.clone.clone`.

    The rule: `old` must not be the head of a name that already *is* the new
    id. That means the text right after the match must not be the rest of the
    new id followed by the end of the id. A trailing dot means the id
    continues into a class name (`com.a.clone.MainActivity`), which is still
    the new package and must be left alone.
    """
    if new.startswith(old):
        # `tail` already starts with the dot that separates the ids.
        tail = re.escape(new[len(old):])
        # Do not match the head of something that already is the new id:
        # `com.a.clone` and `com.a.clone.MainActivity` both start with `com.a`.
        # A tail that runs into more name characters (`com.a.clonefoo`) is a
        # different class and still has to be rewritten.
        suffix = r'(?!' + tail + r'(?![A-Za-z0-9_]))'
    else:
        suffix = ''
    if keep_slash:
        suffix += r'(?!/)'
    return re.compile(re.escape(old) + suffix)


def rewrite_smali_text(text: str, old: str, new: str) -> tuple[str, int]:
    """Replace the package id inside string literals only.

    Class descriptors (`Lcom/foo/Bar;`) are left alone on purpose: the classes
    keep their names, so renaming them would break the code that references
    them for no gain.

    A package-qualified name in the dex is almost always a constant the app
    spells out in its own source -- an intent action, a broadcast name. The
    upstream `--side` build leaves those alone too: the namespace stays and
    only the applicationId gets a suffix, so a constant that says
    `pkg.SomeAction` still says that in the side build.

    That matters because the manifest names the same thing. An
    activity-alias is called `pkg.LauncherFrost` in the manifest, and the
    code that starts it sends an intent to `pkg.LauncherFrost`. Rewrite one
    side and the two stop matching.

    Two kinds of string do follow the new package:

    * `<pkg>:id/...` -- a resource id looked up with
      Resources.getIdentifier(). That lookup is qualified by the manifest
      package, so it MUST follow the new package id or the view id will
      not resolve at runtime.
    * the bare package id on its own, which the manifest also spells out
      (its `package` attribute, and the providers' authorities).
    """
    hits = 0
    pattern = _package_id_pattern(old, new, keep_slash=True)
    bare = re.compile(r'^' + re.escape(old) + r'$')

    def fix(m: re.Match[str]) -> str:
        nonlocal hits
        body = m.group(1)
        if old not in body:
            return m.group(0)
        # `<pkg>/channel` is a MethodChannel name. Dart's AOT snapshot carries
        # the same string and cannot be edited without breaking its internal
        # offsets, so the native side has to keep the old spelling too. A
        # MethodChannel is a per-process string: two apps may share one.
        if '/' in body and not body.startswith(old + ':'):
            return m.group(0)
        # A qualified name that is not a resource id is a constant the app
        # spells out; it stays with the namespace.
        if not bare.match(body) and ':id/' not in body:
            return m.group(0)
        out, n = pattern.subn(new, body)
        if not n:
            return m.group(0)
        hits += n
        return '"' + out + '"'

    out = re.sub(r'"([^"\\]*(?:\\.[^"\\]*)*)"', fix, text)
    return out, hits


def replace_package_id(text: str, old: str, new: str,
                       context: str = 'resource') -> tuple[str, int]:
    """Replace the package id wherever it stands alone in XML text.

    Uses the same token rule as the smali rewrite, so both halves of the APK
    agree on what counts as the package id.

    `context` is 'manifest' or 'resource'. It matters only for the manifest:
    there, a component's class name must keep pointing at the unchanged
    class, while everything that names an identity (a permission, an intent
    action, a provider authority) has to follow the new package or the two
    copies would fight over the same names.
    """
    if context != 'manifest':
        return _package_id_pattern(old, new).subn(new, text)

    # In the manifest, `android:name` may hold either a class or an identity,
    # and the element decides which. A component element names a class the
    # app implements, so it stays in the app's namespace -- the same way the
    # upstream `--side` build works, where the namespace stays and only the
    # applicationId gets a suffix. Rewriting it would point the manifest at
    # a class that does not exist, and the app would die on launch.
    #
    # Everything else -- a permission, an intent action, a provider
    # authority -- is an identity, and the copy needs one of its own.
    hits = 0
    out_parts: list[str] = []
    pos = 0

    for tag_match in re.finditer(r'<[\w.-]+\b[^>]*?>', text):
        tag = tag_match.group(0)
        element = re.match(r'<([\w.-]+)', tag).group(1)

        def rewrite_attr(m: re.Match[str]) -> str:
            nonlocal hits
            attribute = m.group('attribute')
            value = m.group('value')
            if attribute in ('name', 'targetActivity') and element in CLASS_ELEMENTS:
                return m.group(0)
            hits += 1
            return f'{m.group("head")}{new}{value}"'

        new_tag = re.sub(
            r'(?P<head>\s(?:android:)?(?P<attribute>'
            r'package|name|authorities|targetActivity|taskAffinity)=")'
            + re.escape(old) + r'(?P<value>[^"]*)"',
            rewrite_attr, tag)

        out_parts.append(text[pos:tag_match.start()])
        out_parts.append(new_tag)
        pos = tag_match.end()

    out_parts.append(text[pos:])
    return ''.join(out_parts), hits


def rewrite_package_id(root: Path, old: str, new: str) -> dict[str, int]:
    """Rewrite every mention of `old` under `root` (a decoded apk tree)."""
    counts: dict[str, int] = {}

    manifest = root / 'AndroidManifest.xml'
    if manifest.exists():
        text = manifest.read_text()
        out, hits = replace_package_id(text, old, new, context='manifest')
        if hits:
            counts['AndroidManifest.xml'] = hits
            manifest.write_text(out)

    res = root / 'res'
    if res.is_dir():
        for path in res.rglob('*.xml'):
            text = path.read_text()
            if old not in text:
                continue
            out, hits = replace_package_id(text, old, new, context='resource')
            if hits:
                counts[str(path.relative_to(root))] = hits
                path.write_text(out)

    smali = root / 'smali'
    if smali.is_dir():
        for path in smali.rglob('*.smali'):
            text = path.read_text()
            if old not in text:
                continue
            out, hits = rewrite_smali_text(text, old, new)
            if hits:
                counts[str(path.relative_to(root))] = hits
                path.write_text(out)

    return counts


def fix_illegal_resource_names(root: Path) -> list[str]:
    """Rename `$`-prefixed resource files and every reference to them.

    aapt2 refuses to compile a resource whose name starts with '$'. Flutter
    apps and some Chinese forks ship them; apktool decodes them as
    `$name__0.xml`.
    """
    res = root / 'res'
    if not res.is_dir():
        return []
    renamed: list[str] = []
    mapping: dict[str, str] = {}

    for path in res.rglob('*.xml'):
        stem = path.stem
        if not ILLEGAL_RES_NAME.match(stem):
            continue
        new_stem = stem.lstrip('$') or 'res'
        # Keep it unique if a legal name is already taken.
        candidate, n = new_stem, 1
        while (path.parent / f'{candidate}.xml').exists():
            candidate, n = f'{new_stem}_{n}', n + 1
        mapping[stem] = candidate
        path.rename(path.parent / f'{candidate}.xml')
        renamed.append(f'{path.relative_to(root)} -> {candidate}.xml')

    if not mapping:
        return renamed

    for path in res.rglob('*.xml'):
        text = path.read_text()
        original = text
        for old, new in mapping.items():
            text = text.replace(f'@{old}', f'@{new}')
            text = text.replace(f'"{old}"', f'"{new}"')
            text = re.sub(rf'(?<=["@/]){re.escape(old)}(?=["\s/>])', new, text)
        if text != original:
            path.write_text(text)

    return renamed


def verify(apk: Path, expected: str, aapt2: str) -> None:
    out = subprocess.run(
        [aapt2, 'dump', 'badging', str(apk)],
        capture_output=True, text=True, errors='replace',
    ).stdout
    m = re.search(r"package: name='([^']+)'", out)
    got = m.group(1) if m else '<none>'
    if got != expected:
        raise SystemExit(f'verification failed: expected {expected}, got {got}')
    label = re.search(r"application-label:'([^']*)'", out)
    log(f'verified: package={got} label={label.group(1) if label else "?"}')


def dex_needs_rewrite(apk: Path, old: str) -> bool:
    """Whether the dex files mention the package id at all.

    Many apps keep the package id out of their code -- the manifest is the
    only place it appears. Those apps can be decoded with apktool's
    "keep the dex as it is" mode, which skips the whole smali round trip.

    That matters for more than speed. A packer often copies the same dex
    into several files and renames the classes to single letters; apktool
    cannot assemble those, because the same class name shows up in more
    than one dex. Skipping the smali step sidesteps that entirely.
    """
    needle = old.encode()
    try:
        with zipfile.ZipFile(apk) as z:
            for name in z.namelist():
                if not name.endswith('.dex'):
                    continue
                try:
                    blob = z.read(name)
                except (KeyError, RuntimeError, zipfile.BadZipFile):
                    continue
                if needle in blob:
                    return True
    except (OSError, zipfile.BadZipFile):
        return True
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--apk', required=True, type=Path, help='source APK')
    ap.add_argument('--out', required=True, type=Path, help='output APK (unsigned)')
    ap.add_argument('--new-id', required=True, help='the new application id')
    ap.add_argument('--aapt2', default='aapt2', help='aapt2 binary')
    ap.add_argument('--apktool', default='apktool', help='apktool jar')
    ap.add_argument('--work', type=Path, help='working directory')
    args = ap.parse_args()

    if not PKG_ID.match(args.new_id):
        raise SystemExit(f'--new-id is not a valid package id: {args.new_id}')

    work = args.work or (args.out.parent / f'{args.out.stem}-work')
    work.mkdir(parents=True, exist_ok=True)
    decoded = work / 'decoded'

    old = read_package_id(args.apk, args.aapt2)
    log(f'source package id: {old}')
    if old == args.new_id:
        raise SystemExit('--new-id matches the source; nothing to do')

    if decoded.exists():
        shutil.rmtree(decoded)
    log('decoding...')
    # Only round-trip the code through smali when the code actually has to
    # change. Otherwise the original dex files are copied over untouched,
    # which is faster and works on apps whose dex files apktool cannot
    # assemble.
    keep_dex = not dex_needs_rewrite(args.apk, old)
    decode_cmd = ['java', '-jar', str(args.apktool), 'd', '-f']
    if keep_dex:
        decode_cmd.append('-s')
        log('the code does not mention the package id -- keeping the dex as it is')
    decode_cmd += ['-o', str(decoded), str(args.apk)]

    try:
        subprocess.run(decode_cmd, check=True)
    except subprocess.CalledProcessError:
        # Some packers break the binary manifest on purpose so that a
        # normal tool cannot read it. Put it back together and try again.
        repaired = work / 'repaired.apk'
        log('the manifest could not be decoded -- trying to repair it')
        subprocess.run([sys.executable, str(Path(__file__).with_name('fix_axml.py')),
                        str(args.apk), str(repaired)], check=True)
        retry = list(decode_cmd)
        retry[-1] = str(repaired)
        subprocess.run(retry, check=True)

    renamed = fix_illegal_resource_names(decoded)
    for item in renamed:
        log(f'renamed resource: {item}')

    counts = rewrite_package_id(decoded, old, args.new_id)
    total = sum(counts.values())
    log(f'rewrote {total} mentions of {old} in {len(counts)} files')

    log('rebuilding...')
    unsigned = work / 'unsigned.apk'
    subprocess.run(['java', '-jar', str(args.apktool), 'b', str(decoded),
                    '-o', str(unsigned)], check=True)

    log('verifying...')
    verify(unsigned, args.new_id, args.aapt2)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(unsigned, args.out)
    log(f'wrote {args.out}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
