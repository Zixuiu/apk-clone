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

# A resource name has to start with a letter. Some apps use hashes for
# their names ('6e1f', '030'), which is fine in the compiled resource table
# but not in the XML aapt2 compiles.
LEGAL_RES_NAME = re.compile(r'^[a-zA-Z_]')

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


def apktool_usable(apktool: str) -> bool:
    """Whether apktool can be run at all.

    Used to tell two failures apart: an app whose manifest is broken, and
    a toolchain whose apktool jar is a truncated download. Only the first
    is worth trying to repair.
    """
    jar = Path(apktool)
    if jar.suffix == '.jar' and jar.exists():
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        try:
            import check_toolchain
            return check_toolchain.apktool_works(jar)
        except Exception:
            return True
    return True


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


def read_text_file(path: Path) -> str | None:
    """Read a file as text, or return None if it is not text.

    Some resources are kept as compiled XML -- binary files that apktool
    could not decode. They are not text, and they must not be rewritten as
    if they were.
    """
    try:
        blob = path.read_bytes()
    except OSError:
        return None
    if blob.startswith(b'\x03\x00\x08\x00'):
        # Compiled Android XML.
        return None
    try:
        return blob.decode('utf-8')
    except UnicodeDecodeError:
        return None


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
            text = read_text_file(path)
            if text is None or old not in text:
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


def _illegal_entry_names(res: Path) -> dict[str, str]:
    """Find resource names aapt2 will not accept, and give them new ones.

    A resource name has to start with a letter. Some apps use hashes for
    their names, which is legal in the compiled resource table but not in
    the XML that aapt2 compiles.

    The new name is derived from the old one so that the two can still be
    told apart when reading the tree, and it is checked against every name
    already in use -- an app may well have a legal name that the derived
    one would take.
    """
    # Every name in use, so the new ones cannot collide.
    taken: set[str] = set()
    candidates: set[str] = set()
    for path in res.rglob('*.xml'):
        text = read_text_file(path)
        if text is None:
            continue
        for m in re.finditer(r'\bname="([^"]+)"', text):
            name = m.group(1)
            if not name:
                continue
            taken.add(name)
            # A '$' name is dealt with by renaming the file it lives in;
            # handling it here as well would rename it twice.
            if ILLEGAL_RES_NAME.match(name):
                continue
            if not LEGAL_RES_NAME.match(name):
                candidates.add(name)

    mapping: dict[str, str] = {}
    for old in sorted(candidates):
        base = f'res_{old}'
        # The name has to start with a letter; a name that is only
        # punctuation still needs one put in front of it.
        if not base[0].isalpha():
            base = f'res_{base}'
        new = base
        n = 1
        while new in taken:
            new = f'{base}_{n}'
            n += 1
        taken.add(new)
        mapping[old] = new
    return mapping


def fix_unknown_resources(root: Path) -> list[str]:
    """Move resources apktool could not decode back into the build.

    Some apps keep resources as compiled XML. apktool cannot read those,
    so it puts them in `unknown/` -- but the resource table still says what
    they are: `values/anims.xml` says that `eEae.xml` is an anim. Left in
    `unknown/`, the file is not part of the build, and aapt2 reports that
    the reference points at nothing.

    So the values files are read for the type each file was given, and the
    file is moved into the directory that type calls for. The name may have
    to change too: aapt2 will not accept a name that does not start with a
    letter.
    """
    unknown = root / 'unknown'
    res = root / 'res'
    if not unknown.is_dir() or not res.is_dir():
        return []

    # What is each file called, and what kind of resource is it?
    wanted: dict[str, str] = {}
    for values in sorted(res.glob('values*')):
        if not values.is_dir():
            continue
        for path in sorted(values.glob('*.xml')):
            if path.name == 'public.xml':
                continue
            try:
                text = path.read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            # <item type="anim" name="366a8">eEae.xml</item>
            for m in re.finditer(
                    r'<item\s+type="([^"]+)"[^>]*>\s*([^<>]+?)\s*</item>', text):
                kind, value = m.group(1), m.group(2).strip()
                if kind and value and '/' not in value:
                    wanted[value] = kind

    moved: list[str] = []
    for path in sorted(unknown.glob('*.xml')):
        kind = wanted.get(path.name)
        if kind is None:
            continue
        target_dir = res / kind
        target_dir.mkdir(parents=True, exist_ok=True)
        stem = path.stem
        if not LEGAL_RES_NAME.match(stem):
            stem = f'res_{stem}'
        target = target_dir / f'{stem}{path.suffix}'
        n = 1
        while target.exists():
            target = target_dir / f'{stem}_{n}{path.suffix}'
            n += 1
        shutil.move(str(path), str(target))
        moved.append(f'unknown/{path.name} -> res/{kind}/{target.name}')
    return moved


def fix_illegal_resource_names(root: Path) -> list[str]:
    """Rename resources aapt2 will not accept, and follow every reference.

    Two kinds of name are rejected:

      * a name starting with '$' -- Flutter apps and some Chinese forks ship
        these; apktool decodes them as `$name__0.xml`;
      * a name that does not start with a letter -- some apps name their
        resources with hashes ('6e1f', '030'). These are legal inside the
        compiled resource table, where a resource is addressed by number,
        but aapt2 refuses to compile them from XML.

    The name is the smaller problem. The code refers to resources by their
    number, and public.xml is what pins that number down, so the id has to
    stay with the resource when the name changes.
    """
    res = root / 'res'
    if not res.is_dir():
        return []
    renamed: list[str] = []

    # ---- file names: res/drawable/$foo.xml and friends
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

    # ---- entry names inside the XML: name="6e1f"
    # These have no file of their own; they live in the values/ files, and
    # every language variant of that file has to change together.
    entry_mapping = _illegal_entry_names(res)
    for old, new in entry_mapping.items():
        renamed.append(f'resource {old} -> {new}')

    if not mapping and not entry_mapping:
        return renamed

    everything = dict(mapping)
    everything.update(entry_mapping)

    for path in res.rglob('*.xml'):
        text = read_text_file(path)
        if text is None:
            continue
        original = text
        for old, new in everything.items():
            # The name of an entry: name="6e1f"
            text = text.replace(f'name="{old}"', f'name="{new}"')
            # A reference to it: @string/6e1f, ?attr/6e1f, @$foo.
            # The name has to end at a boundary: '<' ends it when the
            # reference is the content of an element, '"' when it is an
            # attribute value.
            text = re.sub(rf'(?<=[@/$]){re.escape(old)}(?=["\s/>.:<])', new, text)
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
        # Two very different things can make apktool fail here, and they
        # need different answers.
        #
        # The app's manifest may be broken on purpose by a packer. That is
        # worth trying to repair.
        #
        # Or apktool itself may not be usable -- a download that was cut
        # short leaves a truncated jar behind. Repairing the manifest
        # would then be repairing something that was never broken, and the
        # real fault would go unreported. So check the tool first.
        if not apktool_usable(args.apktool):
            raise SystemExit(
                f'apktool cannot be run from {args.apktool}.\n'
                'The toolchain is damaged -- run scripts/setup_toolchain.sh '
                'to fetch it again.'
            )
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

    # The files apktool could not decode go back into the build first:
    # their names have to be legal before the names in the values files
    # are rewritten to match.
    restored = fix_unknown_resources(decoded)
    for item in restored:
        log(f'restored resource: {item}')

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
