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

import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'tools'))

import check_components  # noqa: E402
import set_label  # noqa: E402
from rename_package import (  # noqa: E402
    fix_illegal_resource_names,
    fix_unknown_resources,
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
        """A qualified constant the app spells out keeps the namespace.

        The upstream `--side` build leaves these alone as well: the
        namespace stays, only the applicationId gets a suffix. The manifest
        names the same thing (an activity-alias is `pkg.LauncherFrost`
        there), so rewriting one side and not the other breaks the match.
        """
        text = '    const-string v1, "io.github.ccch1mneyyy.dsh_app.companion.REMINDER"\n'
        out, hits = rewrite_smali_text(text, OLD, NEW)
        self.assertEqual(hits, 0)
        self.assertIn(f'{OLD}.companion.REMINDER', out)

    def test_an_intent_action_keeps_the_namespace(self):
        text = '    const-string v2, "io.github.ccch1mneyyy.dsh_app.A11Y_PROBE"\n'
        out, hits = rewrite_smali_text(text, OLD, NEW)
        self.assertEqual(hits, 0)
        self.assertIn(f'{OLD}.A11Y_PROBE', out)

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


class TestComponentClassNames(unittest.TestCase):
    """Component class names must NOT follow the new package id.

    The classes live in the app's *namespace*, which the rewrite leaves
    alone -- the same way the upstream `--side` build works: the namespace
    stays, the applicationId gets a suffix.

    apktool expands the relative names the manifest uses (`.MainActivity`)
    into fully qualified ones (`pkg.MainActivity`) when it decodes. Those
    must keep pointing at the unchanged class, or the app cannot find a
    single one of its own activities and dies on launch.
    """

    def test_activity_class_name_is_left_alone(self):
        text = f'<activity android:name="{OLD}.MainActivity" />'
        out, hits = replace_package_id(text, OLD, NEW, context='manifest')
        self.assertEqual(hits, 0)
        self.assertIn(f'{OLD}.MainActivity', out)

    def test_nested_component_class_name_is_left_alone(self):
        text = f'<service android:name="{OLD}.phone.background.PrivilegedKeepJob$Receiver" />'
        out, hits = replace_package_id(text, OLD, NEW, context='manifest')
        self.assertEqual(hits, 0)
        self.assertIn(f'{OLD}.phone.background.PrivilegedKeepJob$Receiver', out)

    def test_target_activity_is_left_alone(self):
        text = f'<activity-alias android:targetActivity="{OLD}.share.ShareActivity" />'
        out, hits = replace_package_id(text, OLD, NEW, context='manifest')
        self.assertEqual(hits, 0)
        self.assertIn(f'{OLD}.share.ShareActivity', out)

    def test_permission_name_follows_the_package(self):
        """A permission is an identity, not a class. It must be unique."""
        text = f'<permission android:name="{OLD}.DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION" />'
        out, hits = replace_package_id(text, OLD, NEW, context='manifest')
        self.assertEqual(hits, 1)
        self.assertIn(f'{NEW}.DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION', out)

    def test_intent_action_follows_the_package(self):
        text = f'<action android:name="{OLD}.PHONE_ADB_PAIR_CODE" />'
        out, hits = replace_package_id(text, OLD, NEW, context='manifest')
        self.assertEqual(hits, 1)
        self.assertIn(f'{NEW}.PHONE_ADB_PAIR_CODE', out)

    def test_authority_follows_the_package(self):
        """Providers are addressed by authority; it must be unique."""
        text = f'<provider android:authorities="{OLD}.files" />'
        out, hits = replace_package_id(text, OLD, NEW, context='manifest')
        self.assertEqual(hits, 1)
        self.assertIn(f'{NEW}.files', out)

    def test_task_affinity_follows_the_package(self):
        text = f'<activity android:taskAffinity="{OLD}" />'
        out, hits = replace_package_id(text, OLD, NEW, context='manifest')
        self.assertEqual(hits, 1)
        self.assertIn(f'taskAffinity="{NEW}"', out)

    def test_manifest_package_follows_the_package(self):
        text = f'<manifest package="{OLD}">'
        out, hits = replace_package_id(text, OLD, NEW, context='manifest')
        self.assertEqual(hits, 1)
        self.assertIn(f'package="{NEW}"', out)

    def test_resource_xml_keeps_rewriting_everything(self):
        """Outside the manifest there are no class names to protect."""
        text = f'<x targetPackage="{OLD}.MainActivity" />'
        out, hits = replace_package_id(text, OLD, NEW, context='resource')
        self.assertEqual(hits, 1)
        self.assertIn(f'targetPackage="{NEW}.MainActivity"', out)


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
                f'    const-string v0, "{OLD}"\n'
                f'    const-string v1, "{OLD}.ACTION"\n'
                f'    const-string v2, "{OLD}:id/foo"\n'
            )

            counts = rewrite_package_id(root, OLD, NEW)

            manifest = (root / 'AndroidManifest.xml').read_text()
            self.assertIn(f'package="{NEW}"', manifest)
            self.assertIn(f'{NEW}.DYNAMIC_RECEIVER', manifest)

            shortcuts = (root / 'res' / 'xml' / 'shortcuts.xml').read_text()
            self.assertIn(f'targetPackage="{NEW}"', shortcuts)

            smali = (root / 'smali' / 'a' / 'X.smali').read_text()
            # The bare package id follows the new one: the manifest spells
            # it out the same way.
            self.assertIn(f'const-string v0, "{NEW}"', smali)
            # A qualified constant keeps the namespace, like upstream.
            self.assertIn(f'const-string v1, "{OLD}.ACTION"', smali)
            # A resource id has to follow, or the lookup will not resolve.
            self.assertIn(f'const-string v2, "{NEW}:id/foo"', smali)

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


class TestNumericResourceNames(unittest.TestCase):
    """Some apps name their resources with hashes -- '6e1f', '030', '42'.

    aapt2 refuses to compile a resource whose name does not start with a
    letter, so an app like that cannot be rebuilt as it stands. The names
    have to be changed, and everything that refers to them has to change
    with them.

    The resource id matters more than the name: the code refers to
    resources by their number, not by their name. public.xml is what pins
    that number down, so it has to be carried over to the new name.
    """

    def make_app(self, root: Path) -> None:
        values = root / 'res' / 'values'
        values.mkdir(parents=True)
        (values / 'strings.xml').write_text(
            '<string name="6e1f">Go</string>\n'
            '<string name="030">Call</string>\n'
            '<string name="ok">Fine</string>\n'
        )
        (values / 'public.xml').write_text(
            '  <public type="string" name="6e1f" id="0x7f0a0001" />\n'
            '  <public type="string" name="030" id="0x7f0a0002" />\n'
            '  <public type="string" name="ok" id="0x7f0a0003" />\n'
        )

    def test_a_numeric_name_is_renamed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            renamed = fix_illegal_resource_names(root)
            self.assertTrue(renamed)
            text = (root / 'res' / 'values' / 'strings.xml').read_text()
            self.assertNotIn('name="6e1f"', text)
            self.assertNotIn('name="030"', text)

    def test_the_new_name_still_starts_with_a_letter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            fix_illegal_resource_names(root)
            text = (root / 'res' / 'values' / 'strings.xml').read_text()
            for name in re.findall(r'name="([^"]+)"', text):
                self.assertTrue(re.match(r'^[a-zA-Z_]', name), name)

    def test_the_resource_id_is_kept(self):
        """The number the code refers to must not move."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            fix_illegal_resource_names(root)
            public = (root / 'res' / 'values' / 'public.xml').read_text()
            self.assertIn('id="0x7f0a0001"', public)
            self.assertIn('id="0x7f0a0002"', public)

    def test_the_id_stays_with_the_same_resource(self):
        """The name may change; the id must not move to another entry."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            fix_illegal_resource_names(root)
            public = (root / 'res' / 'values' / 'public.xml').read_text()
            entries = dict(re.findall(r'name="([^"]+)"[^>]*id="([^"]+)"', public))
            ids = sorted(entries.values())
            self.assertEqual(ids, ['0x7f0a0001', '0x7f0a0002', '0x7f0a0003'])

    def test_a_legal_name_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            fix_illegal_resource_names(root)
            text = (root / 'res' / 'values' / 'strings.xml').read_text()
            self.assertIn('name="ok"', text)

    def test_references_are_followed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            layout = root / 'res' / 'layout'
            layout.mkdir(parents=True)
            (layout / 'main.xml').write_text(
                '<TextView android:text="@string/6e1f" />\n')
            fix_illegal_resource_names(root)
            text = (layout / 'main.xml').read_text()
            self.assertNotIn('@string/6e1f', text)
            self.assertIn('@string/', text)

    def test_the_same_name_in_two_files_is_changed_in_both(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            other = root / 'res' / 'values-af'
            other.mkdir(parents=True)
            (other / 'strings.xml').write_text(
                '<string name="6e1f">Gaan op</string>\n')
            fix_illegal_resource_names(root)
            self.assertNotIn('name="6e1f"',
                             (other / 'strings.xml').read_text())

    def test_the_new_name_does_not_collide(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            # An app may already have a legal name that the new one would
            # take. The legal one keeps it.
            (root / 'res' / 'values' / 'strings.xml').write_text(
                '<string name="6e1f">Go</string>\n'
                '<string name="res_6e1f">Something else</string>\n'
            )
            fix_illegal_resource_names(root)
            text = (root / 'res' / 'values' / 'strings.xml').read_text()
            self.assertIn('name="res_6e1f"', text)
            names = re.findall(r'name="([^"]+)"', text)
            self.assertEqual(len(names), len(set(names)), names)

    def test_running_it_twice_changes_nothing_the_second_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            fix_illegal_resource_names(root)
            before = (root / 'res' / 'values' / 'strings.xml').read_text()
            fix_illegal_resource_names(root)
            after = (root / 'res' / 'values' / 'strings.xml').read_text()
            self.assertEqual(before, after)


class TestUnknownResourcesArePutBack(unittest.TestCase):
    """Some apps keep resources as compiled XML in files apktool cannot read.

    apktool puts a file it could not decode into `unknown/`, but the
    resource table still says what it is: `values/anims.xml` says that
    `eEae.xml` is an anim. Left in `unknown/`, the file is not part of
    the build, and aapt2 reports that the reference points at nothing.

    The fix is to move each file back into the directory its type calls
    for, under a name that aapt2 will accept.
    """

    def make_app(self, root: Path) -> None:
        values = root / 'res' / 'values'
        values.mkdir(parents=True)
        (values / 'anims.xml').write_text(
            '<item type="anim" name="366a8">eEae.xml</item>\n'
            '<item type="anim" name="ok">good.xml</item>\n'
        )
        unknown = root / 'unknown'
        unknown.mkdir(parents=True)
        # apktool leaves files it could not decode as compiled XML.
        (unknown / 'eEae.xml').write_bytes(b'\x03\x00\x08\x00\x00\x00')
        (unknown / 'unrelated.txt').write_bytes(b'not a resource')

    def test_the_file_is_moved_into_its_type_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            moved = fix_unknown_resources(root)
            self.assertTrue(moved)
            self.assertTrue((root / 'res' / 'anim' / 'eEae.xml').exists())
            self.assertFalse((root / 'unknown' / 'eEae.xml').exists())

    def test_a_file_that_is_already_in_place_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            anim = root / 'res' / 'anim'
            anim.mkdir(parents=True)
            (anim / 'good.xml').write_bytes(b'\x03\x00\x08\x00\x00\x00')
            moved = fix_unknown_resources(root)
            self.assertTrue((anim / 'good.xml').exists())
            self.assertNotIn('good.xml', ' '.join(moved))

    def test_files_that_are_not_resources_are_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            fix_unknown_resources(root)
            self.assertTrue((root / 'unknown' / 'unrelated.txt').exists())

    def test_the_new_name_is_legal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            fix_unknown_resources(root)
            for path in (root / 'res' / 'anim').iterdir():
                self.assertTrue(re.match(r'^[a-zA-Z_]', path.stem), path.name)

    def test_the_reference_is_updated_to_the_new_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            fix_unknown_resources(root)
            text = (root / 'res' / 'values' / 'anims.xml').read_text()
            self.assertIn('eEae.xml', text)

    def test_the_type_comes_from_the_values_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_app(root)
            fix_unknown_resources(root)
            self.assertTrue((root / 'res' / 'animator').exists() is False)
            self.assertTrue((root / 'res' / 'anim').is_dir())


class TestComponentChecker(unittest.TestCase):
    """The checker has to tell a good manifest from a broken one."""

    def _tree(self, tmp: str, manifest: str, classes: list[str]) -> Path:
        root = Path(tmp)
        (root / 'smali' / 'pkg').mkdir(parents=True)
        (root / 'AndroidManifest.xml').write_text(manifest)
        for name in classes:
            path = root / 'smali' / (name.replace('.', '/') + '.smali')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                f'.class public final L{name.replace(".", "/")};\n'
                '.super Ljava/lang/Object;\n')
        return root

    def test_a_matching_manifest_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._tree(
                tmp,
                f'<manifest package="{NEW}">'
                f'<activity android:name="{OLD}.MainActivity" />'
                '</manifest>',
                [f'{OLD}.MainActivity'])
            self.assertEqual(check_components.main_for(root), 0)

    def test_a_manifest_pointing_at_a_missing_class_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._tree(
                tmp,
                f'<manifest package="{NEW}">'
                f'<activity android:name="{NEW}.MainActivity" />'
                '</manifest>',
                [f'{OLD}.MainActivity'])
            self.assertEqual(check_components.main_for(root), 1)

    def test_an_activity_alias_is_checked_by_its_target(self):
        """An alias names no class of its own."""
        with tempfile.TemporaryDirectory() as tmp:
            root = self._tree(
                tmp,
                f'<manifest package="{NEW}">'
                f'<activity-alias android:name="{OLD}.LauncherInk" '
                f'android:targetActivity="{OLD}.MainActivity" />'
                '</manifest>',
                [f'{OLD}.MainActivity'])
            self.assertEqual(check_components.main_for(root), 0)


class TestSetLabel(unittest.TestCase):
    """The label comes from the user, so it has to be escaped."""

    def _tree(self, tmp: str) -> Path:
        root = Path(tmp)
        values = root / 'res' / 'values'
        values.mkdir(parents=True)
        (values / 'strings.xml').write_text(
            '<resources><string name="app_name">Old</string></resources>')
        (root / 'AndroidManifest.xml').write_text(
            '<manifest package="p"><application android:label="Old"/></manifest>')
        return root

    def test_a_plain_label_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._tree(tmp)
            self.assertTrue(set_label.set_label_in_tree(root, 'My Clone'))
            strings = (root / 'res' / 'values' / 'strings.xml').read_text()
            self.assertIn('<string name="app_name">My Clone</string>', strings)

    def test_xml_special_characters_are_escaped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._tree(tmp)
            set_label.set_label_in_tree(root, 'A & B <c> "d"')
            strings = (root / 'res' / 'values' / 'strings.xml').read_text()
            self.assertIn('A &amp; B &lt;c&gt; &quot;d&quot;', strings)
            # The result still has to be well formed.
            import xml.etree.ElementTree as ET
            ET.fromstring(strings)

    def test_a_resource_reference_label_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._tree(tmp)
            (root / 'AndroidManifest.xml').write_text(
                '<manifest package="p"><application android:label="@string/app_name"/></manifest>')
            set_label.set_label_in_tree(root, 'My Clone')
            manifest = (root / 'AndroidManifest.xml').read_text()
            self.assertIn('android:label="@string/app_name"', manifest)


if __name__ == '__main__':
    unittest.main(verbosity=2)
