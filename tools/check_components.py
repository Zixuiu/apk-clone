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


def main_for(root: Path) -> int:
    """Check one decoded tree. Returns 0 when every component resolves."""
    manifest = root / 'AndroidManifest.xml'
    if not manifest.exists():
        print(f'no manifest at {manifest}')
        return 2

    components = manifest_components(manifest)

    missing = [(element, name) for element, name in components
               if not class_exists(root, name)]

    print(f'{len(components)} components in the manifest checked')

    if missing:
        print(f'FAILED: {len(missing)} component(s) name a class that is not there:')
        for element, name in missing:
            print(f'  <{element}> {name}')
        return 1

    print('OK: every component in the manifest exists in the dex')
    return 0


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    return main_for(Path(sys.argv[1]))


if __name__ == '__main__':
    sys.exit(main())
