#!/usr/bin/env python3
"""Regression tests for the package id rewrite.

These cover the cases that actually broke during development:

  * a resource id qualified by the package (`<pkg>:id/...`) must follow the
    new package, because Resources.getIdentifier() qualifies the lookup with
    the manifest package;
  * a MethodChannel name (`<pkg>/channel`) must NOT change, because Dart's AOT
    snapshot carries the same literal and cannot be edited;
  * class descriptors (`Lcom/foo/Bar;`) must not change;
  * resource names starting with '$' are illegal for aapt2 and must be renamed
    together with every reference to them.

Run: python3 tests/test_rewrite.py
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'tools'))

from rename_package import (  # noqa: E402
    fix_illegal_resource_names,
    replace_package_id,
    rewrite_package_id,
    rewrite_smali_text,
)

OLD = 'io.github.ccch1mneyyy.dsh_app'
NEW = 'io.github.ccch1mneyyy.dsh_app.clone2'


class TestIdempotency(unittest.TestCase):
    """Running the rewrite twice must not change the result again.

    The new id extends the old one, so the old id is a prefix of it. A naive
    substring replace turns `pkg.clone` into `pkg.clone.clone` on a second
    pass.
    """

    SAMPLES = [
        f'<manifest package="{OLD}"/>',
        f'<x android:name="{OLD}"/>',
        f'<x android:name="{OLD}.DYNAMIC_RECEIVER"/>',
        f'<x android:name="{OLD}:id/foo"/>',
        f'<x targetPackage="{OLD}.MainActivity"/>',
        f'<x android:name="{OLD}/remote_background"/>',
    ]

    def test_xml_rewrite_is_idempotent(self):
        for text in self.SAMPLES:
            with self.subTest(text=text):
                once, _ = replace_package_id(text, OLD, NEW)
                twice, hits = replace_package_id(once, OLD, NEW)
                self.assertEqual(once, twice)
                self.assertEqual(hits, 0)

    def test_smali_rewrite_is_idempotent(self):
        for text in self.SAMPLES:
            with self.subTest(text=text):
                once, _ = rewrite_smali_text(text, OLD, NEW)
                twice, hits = rewrite_smali_text(once, OLD, NEW)
                self.assertEqual(once, twice)
                self.assertEqual(hits, 0)

    def test_first_pass_actually_rewrites(self):
        for text in self.SAMPLES:
            with self.subTest(text=text):
                once, hits = replace_package_id(text, OLD, NEW)
                self.assertIn(NEW, once)
                self.assertGreaterEqual(hits, 1)


class TestSmaliRewrite(unittest.TestCase):
    def test_plain_package_id_is_replaced(self):
        text = '    const-string v0, "io.github.ccch1mneyyy.dsh_app"\n'
        out, hits = rewrite_smali_text(text, OLD, NEW)
        self.assertEqual(hits, 1)
        self.assertIn(NEW, out)
        self.assertNotIn(f'"{OLD}"', out)

    def test_package_id_with_suffix_is_replaced(self):
        text = '    const-string v1, "io.github.ccch1mneyyy.dsh_app.companion.REMINDER"\n'
        out, hits = rewrite_smali_text(text, OLD, NEW)
        self.assertEqual(hits, 1)
        self.assertIn(f'{NEW}.companion.REMINDER', out)

    def test_method_channel_name_is_left_alone(self):
        """Dart's AOT snapshot cannot be edited; both sides must agree."""
        text = '    const-string v6, "io.github.ccch1mneyyy.dsh_app/remote_background"\n'
        out, hits = rewrite_smali_text(text, OLD, NEW)
        self.assertEqual(hits, 0)
        self.assertIn(f'{OLD}/remote_background', out)

    def test_resource_id_prefix_follows_the_package(self):
        """Resources.getIdentifier() qualifies the lookup with the package."""
        text = '    const-string p3, "io.github.ccch1mneyyy.dsh_app:id/foo"\n'
        out, hits = rewrite_smali_text(text, OLD, NEW)
        self.assertEqual(hits, 1)
        self.assertIn(f'{NEW}:id/foo', out)

    def test_class_descriptors_are_left_alone(self):
        text = '    const-string v5, "onSpeechEdge(Lio/github/ccch1mneyyy/dsh_app/x;)V"\n'
        out, hits = rewrite_smali_text(text, OLD, NEW)
        self.assertEqual(hits, 0)
        self.assertIn('Lio/github/ccch1mneyyy/dsh_app/x;', out)

    def test_string_outside_a_literal_is_not_touched(self):
        text = '    const-string v0, "unrelated"\n    # io.github.ccch1mneyyy.dsh_app\n'
        out, hits = rewrite_smali_text(text, OLD, NEW)
        self.assertEqual(hits, 0)
        self.assertIn('# io.github.ccch1mneyyy.dsh_app', out)


class TestTreeRewrite(unittest.TestCase):
    def test_manifest_and_resources_are_rewritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'res' / 'xml').mkdir(parents=True)
            (root / 'smali' / 'a').mkdir(parents=True)

            (root / 'AndroidManifest.xml').write_text(
                f'<manifest package="{OLD}">'
                f'<permission android:name="{OLD}.DYNAMIC_RECEIVER"/>'
                '</manifest>'
            )
            (root / 'res' / 'xml' / 'shortcuts.xml').write_text(
                f'<shortcut targetPackage="{OLD}" />'
            )
            (root / 'smali' / 'a' / 'X.smali').write_text(
                f'    const-string v0, "{OLD}.ACTION"\n'
            )

            counts = rewrite_package_id(root, OLD, NEW)

            manifest = (root / 'AndroidManifest.xml').read_text()
            self.assertIn(f'package="{NEW}"', manifest)
            self.assertIn(f'{NEW}.DYNAMIC_RECEIVER', manifest)

            shortcuts = (root / 'res' / 'xml' / 'shortcuts.xml').read_text()
            self.assertIn(f'targetPackage="{NEW}"', shortcuts)

            smali = (root / 'smali' / 'a' / 'X.smali').read_text()
            self.assertIn(f'{NEW}.ACTION', smali)

            self.assertGreaterEqual(counts.get('AndroidManifest.xml', 0), 1)


class TestIllegalResourceNames(unittest.TestCase):
    def test_dollar_prefixed_resource_is_renamed_with_its_references(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drawable = root / 'res' / 'drawable'
            drawable.mkdir(parents=True)
            (drawable / '$ic_launcher_background__0.xml').write_text('<shape />')

            values = root / 'res' / 'values'
            values.mkdir(parents=True)
            (values / 'public.xml').write_text(
                '  <public name="$ic_launcher_background__0" type="drawable" />\n'
            )
            (values / 'strings.xml').write_text(
                '<string name="icon">@$ic_launcher_background__0</string>\n'
            )

            renamed = fix_illegal_resource_names(root)

            self.assertTrue(renamed)
            self.assertFalse((drawable / '$ic_launcher_background__0.xml').exists())
            self.assertTrue((drawable / 'ic_launcher_background__0.xml').exists())

            public = (values / 'public.xml').read_text()
            self.assertIn('name="ic_launcher_background__0"', public)
            self.assertNotIn('$ic_launcher', public)

            strings = (values / 'strings.xml').read_text()
            self.assertIn('@ic_launcher_background__0', strings)
            self.assertNotIn('$ic_launcher', strings)

    def test_legal_names_are_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drawable = root / 'res' / 'drawable'
            drawable.mkdir(parents=True)
            (drawable / 'ic_launcher.xml').write_text('<shape />')
            renamed = fix_illegal_resource_names(root)
            self.assertEqual(renamed, [])
            self.assertTrue((drawable / 'ic_launcher.xml').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
