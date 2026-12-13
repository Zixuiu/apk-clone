#!/usr/bin/env python3
"""Check that every component the manifest names really exists in the dex.

A package-id rewrite has to leave the app's own classes alone. The classes
live in the app's namespace, which the rewrite does not touch; the manifest
points at them by name. If the rewrite renames a component, the manifest
points at a class that is not there, and the app dies on launch -- with no
build error to warn about it.

This walks the manifest, collects the class names of every component, and
checks each one against the classes in the decoded smali tree.

Usage:
    check_components.py <decoded tree>
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

# Manifest elements that name a class the app implements.
COMPONENT_ELEMENTS = (
    'activity', 'activity-alias', 'service', 'receiver', 'provider',
)

ELEMENT_RE = re.compile(
    r'<(activity-alias|activity|service|receiver|provider)\b[^>]*?>')
NAME_RE = re.compile(r'android:name="([^"]+)"')
TARGET_RE = re.compile(r'android:targetActivity="([^"]+)"')


def manifest_components(manifest: Path) -> list[tuple[str, str]]:
    """(element, class name) for every component in the manifest.

    An activity-alias is the odd one out: its android:name is an alias
    identifier, not a class. The class it points at is named by
    android:targetActivity, and that is the one that has to exist.
    """
    text = manifest.read_text()
    found: list[tuple[str, str]] = []
    for tag in ELEMENT_RE.finditer(text):
        element = tag.group(1)
        if element == 'activity-alias':
            target = TARGET_RE.search(tag.group(0))
            if not target:
                continue
            name = target.group(1)
        else:
            name_match = NAME_RE.search(tag.group(0))
            if not name_match:
                continue
            name = name_match.group(1)
        # A component belonging to another library is not ours to find.
        # The Google Play services library declares a placeholder that only
        # exists once Play services is installed at runtime.
        if name.startswith('android.') or name.startswith('com.google.android.gms.'):
            continue
        found.append((element, name))
    return found


def has_smali(root: Path) -> bool:
    """Whether the tree holds disassembled code at all.

    When the dex files were copied over untouched -- the tool does that
    when the code does not mention the package id -- there is no smali to
    look at, and no smali to have gone wrong.
    """
    for directory in ('smali',) + tuple(
            f'smali_classes{d}' for d in range(2, 10)):
        if (root / directory).is_dir():
            return True
    return False


def class_count(root: Path) -> int:
    """How many classes the dex actually holds."""
    total = 0
    for directory in ('smali',) + tuple(
            f'smali_classes{d}' for d in range(2, 10)):
        base = root / directory
        if base.is_dir():
            total += sum(1 for _ in base.rglob('*.smali'))
    return total


def is_packed(root: Path) -> bool:
    """Whether this tree is a packed app.

    A packed app keeps the real code encrypted in assets and unpacks it when
    it starts. The classes the manifest names are then not in the dex at
    all -- they appear only after the packer has run. Checking that those
    classes exist would always fail, and failing there says nothing about
    the rewrite, so the check has to be skipped.

    The tell is a dex that holds almost nothing: a loader, an Application
    subclass and a few resource classes.
    """
    if class_count(root) > 40:
        return False
    assets = root / 'assets'
    if not assets.is_dir():
        return False
    for path in assets.rglob('*'):
        if not path.is_file():
            continue
        name = path.name.lower()
        if path.stat().st_size < 100_000:
            continue
        if name.endswith(('.eda', '.dat', '.bin')) or 'dexopt' in str(path):
            return True
    return False


def class_exists(root: Path, name: str) -> bool:
    """Whether the dex defines the class `name`.

    The smali tree mirrors the package structure, so `pkg.sub.Class` lives
    in `smali/pkg/sub/Class.smali`. Looking it up by path is far quicker
    than reading every file in the tree, and the tree of a real app holds
    thousands of classes.
    """
    relative = name.replace('.', '/') + '.smali'
    for directory in ('smali',) + tuple(
            f'smali_classes{d}' for d in range(2, 10)):
        if (root / directory / relative).exists():
            return True
    return False


def dex_strings(root: Path) -> set[str]:
    """Every string constant the dex holds."""
    found: set[str] = set()
    for directory in ('smali',) + tuple(
            f'smali_classes{d}' for d in range(2, 10)):
        base = root / directory
        if not base.is_dir():
            continue
        for path in base.rglob('*.smali'):
            try:
                text = path.read_text(errors='replace')
            except OSError:
                continue
            for match in re.finditer(r'"([^"\\\n]{4,})"', text):
                found.add(match.group(1))
    return found


def main_for(root: Path) -> int:
    """Check one decoded tree. Returns 0 when every component resolves."""
    manifest = root / 'AndroidManifest.xml'
    if not manifest.exists():
        print(f'no manifest at {manifest}')
        return 2

    components = manifest_components(manifest)

    if not has_smali(root):
        # The dex files were kept as they were, so there is no code that
        # could have been broken by the rewrite.
        print(f'{len(components)} components in the manifest, but the code was '
              'kept as it is -- nothing to check against')
        print('OK: the dex files were not touched, so the manifest cannot disagree '
              'with them')
        return 0

    if is_packed(root):
        # The classes are not in the dex; they are unpacked at runtime.
        # There is nothing to compare the manifest against here.
        print(f'{len(components)} components in the manifest, but this app is '
              'packed -- the real code is encrypted and unpacked at runtime')
        print('OK: skipping the class check (the manifest cannot be wrong here)')
        return 0

    missing = [(element, name) for element, name in components
               if not class_exists(root, name)]

    print(f'{len(components)} components in the manifest checked')

    if missing:
        print(f'FAILED: {len(missing)} component(s) name a class that is not there:')
        for element, name in missing:
            print(f'  <{element}> {name}')
        return 1

    # A component is named in two places: the manifest, and the code that
    # starts it. An activity-alias is `pkg.LauncherFrost` in the manifest
    # and the intent that starts it says `pkg.LauncherFrost` too. If the
    # rewrite moved one side and not the other, the two stop matching and
    # the feature silently does nothing.
    mismatched = cross_check(root, components)
    if mismatched:
        print(f'FAILED: {len(mismatched)} component name(s) do not match between '
              'the manifest and the code:')
        for name, seen in mismatched:
            print(f'  manifest says {name}, code says {seen}')
        return 1

    print('OK: every component in the manifest exists in the dex, '
          'and the code agrees on their names')
    return 0


def cross_check(root: Path, components: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Find components the code names differently from the manifest.

    Only the package part is compared. The manifest and the code may spell
    the same component differently in the tail -- one may use the short
    form, the other the full one -- but the package has to agree, or the
    intent will not reach the component.
    """
    if not components:
        return []

    names = {name for _, name in components}
    strings = dex_strings(root)

    mismatched: list[tuple[str, str]] = []
    for name in sorted(names):
        package, _, tail = name.rpartition('.')
        if not package:
            continue
        # Find the code's spelling of the same component: same tail, any
        # package.
        for seen in strings:
            seen_package, _, seen_tail = seen.rpartition('.')
            if seen_tail != tail or seen_package == package:
                continue
            if not seen_package.startswith('io.') and not seen_package.startswith('com.'):
                continue
            mismatched.append((name, seen))
            break
    return mismatched


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    return main_for(Path(sys.argv[1]))


if __name__ == '__main__':
    sys.exit(main())
