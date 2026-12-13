#!/usr/bin/env python3
"""Tests for the parts of the pipeline that deal with protected apps.

Three things came up while building clones of real apps:

  * a packer can break the binary manifest so that apktool cannot read it;
  * a packer can hide the real code in assets and check the signature before
    unpacking it -- such an app cannot be cloned at all;
  * a packer can copy the same dex into several files and rename the classes
    to single letters, which apktool cannot assemble. The way around that is
    not to touch the code at all, which is possible when the package id does
    not appear in it.

Run: python3 -m pytest tests/ -q
"""

import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'tools'))

import check_clonable  # noqa: E402
import check_components  # noqa: E402
import fix_axml  # noqa: E402
from rename_package import dex_needs_rewrite  # noqa: E402

HEADER = fix_axml.HEADER_STRUCT


def make_string_pool(strings: list[str], utf8: bool = True) -> bytes:
    """A real AXML string pool chunk holding the given strings."""
    flags = 0x100 if utf8 else 0
    data = b''
    offsets = []
    for s in strings:
        offsets.append(len(data))
        if utf8:
            encoded = s.encode('utf-8')
            # utf-8 pools store the length in two bytes, then the bytes, then 0
            data += bytes([len(encoded) & 0x7f, len(encoded) >> 7])
            data += encoded
            data += b'\x00'
        else:
            encoded = s.encode('utf-16-le')
            data += struct.pack('<H', len(encoded))
            data += encoded
            data += b'\x00\x00'

    header_size = 28
    strings_start = header_size + len(strings) * 4
    chunk_size = strings_start + len(data)
    header = HEADER.pack(fix_axml.RES_STRING_POOL_TYPE, header_size, chunk_size)
    header += struct.pack('<IIIII', len(strings), 0, flags, strings_start, 0)
    # The offsets array holds one entry per string; the strings themselves
    # start right after it.
    offset_array = b''.join(struct.pack('<I', o) for o in offsets)
    return header + offset_array + data


def make_xml_chunk(children: bytes) -> bytes:
    """The outer XML chunk that holds the string pool and the elements."""
    size = 8 + len(children)
    return HEADER.pack(fix_axml.RES_XML_TYPE, 8, size) + children


def make_element(name_index: int) -> bytes:
    """A minimal start-element chunk."""
    body = struct.pack('<HH', 0, 0)      # line number, comment
    body += struct.pack('<I', name_index)
    body += struct.pack('<H', 0)         # attribute start
    body += struct.pack('<H', 0)         # attribute size
    body += struct.pack('<H', 0)         # attribute count
    header = HEADER.pack(fix_axml.RES_XML_START_ELEMENT_TYPE, 8, 8 + len(body))
    return header + body


class TestAxmlRepair(unittest.TestCase):
    """A manifest whose chunks were shuffled has to be put back together."""

    def _normal_manifest(self) -> bytes:
        pool = make_string_pool(['manifest', 'package', 'com.example.app'])
        element = make_element(0)
        return make_xml_chunk(pool + element)

    def test_a_normal_manifest_is_left_alone(self):
        blob = self._normal_manifest()
        fixed, notes = fix_axml.repair(blob)
        self.assertEqual(fixed, blob)
        self.assertEqual(notes, [])

    def test_junk_in_front_of_the_string_pool_is_dropped(self):
        normal = self._normal_manifest()
        # A chunk whose type the format does not define, full of zeros.
        junk = HEADER.pack(0x5328, 8, 4096) + b'\x00' * 4088
        # Put it in front of the string pool.
        outer = normal[:8]
        rest = normal[8:]
        tampered = outer + junk + rest
        # And fix the outer size.
        tampered = tampered[:4] + struct.pack('<I', len(tampered)) + tampered[8:]

        fixed, notes = fix_axml.repair(tampered)
        self.assertTrue(notes)
        self.assertLess(len(fixed), len(tampered))
        # The string pool has to be the first child again.
        child_type = HEADER.unpack(fixed[8:16])[0]
        self.assertEqual(child_type, fix_axml.RES_STRING_POOL_TYPE)

    def test_a_chunk_with_an_illegal_type_after_the_pool_is_dropped(self):
        normal = self._normal_manifest()
        pool_size = HEADER.unpack(normal[8:16])[2]
        garbage = HEADER.pack(0x0000, 8, 64) + b'\xff' * 56
        tampered = normal[:8 + pool_size] + garbage + normal[8 + pool_size:]
        tampered = tampered[:4] + struct.pack('<I', len(tampered)) + tampered[8:]

        fixed, notes = fix_axml.repair(tampered)
        self.assertTrue(any('dropped' in n for n in notes))
        self.assertNotIn(b'\xff' * 56, fixed)

    def test_a_pool_with_no_strings_is_not_mistaken_for_a_pool(self):
        """A block of junk that claims to be a pool has to be recognised."""
        fake = HEADER.pack(fix_axml.RES_STRING_POOL_TYPE, 8, 64) + b'\x00' * 56
        blob = make_xml_chunk(fake)
        fixed, notes = fix_axml.repair(blob)
        # Nothing that looks like a real pool, so nothing is done.
        self.assertEqual(fixed, blob)


class TestPackedAppDetection(unittest.TestCase):
    """A packed app cannot be cloned, and the tool has to say so."""

    def _apk(self, tmp: str, dex: bytes, assets: dict[str, bytes]) -> Path:
        path = Path(tmp) / 'app.apk'
        with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr('classes.dex', dex)
            z.writestr('AndroidManifest.xml', b'\x03\x00\x08\x00')
            for name, data in assets.items():
                z.writestr(name, data)
        return path

    def test_a_packed_app_is_blocked(self):
        """A tiny dex plus an opaque blob in assets is a packer."""
        with tempfile.TemporaryDirectory() as tmp:
            apk = self._apk(tmp, b'dex\n035\x00' + b'\x00' * 100,
                            {'assets/payload.eda': b'\x00' * 500_000})
            level, reasons = check_clonable.verdict(check_clonable.scan(apk))
            self.assertEqual(level, 'blocked')
            self.assertTrue(any('packed' in r for r in reasons))

    def test_an_ordinary_app_is_not_flagged_as_packed(self):
        """A normal app has a real dex and must not be called packed."""
        with tempfile.TemporaryDirectory() as tmp:
            apk = self._apk(tmp, b'dex\n035\x00' + b'\x00' * 3_000_000,
                            {'assets/something.txt': b'hello'})
            level, _ = check_clonable.verdict(check_clonable.scan(apk))
            self.assertNotEqual(level, 'blocked')

    def test_a_flutter_app_is_not_flagged_as_packed(self):
        """Flutter keeps its code out of the dex but in libapp.so."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'app.apk'
            with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
                z.writestr('classes.dex', b'dex\n035\x00' + b'\x00' * 200_000)
                z.writestr('lib/arm64-v8a/libapp.so', b'\x7fELF' + b'\x00' * 4_000_000)
                z.writestr('AndroidManifest.xml', b'\x03\x00\x08\x00')
            level, reasons = check_clonable.verdict(check_clonable.scan(path))
            self.assertNotIn('packed', ' '.join(reasons))

    def test_a_packed_app_with_a_big_dex_is_still_blocked(self):
        """Some packers leave a large dex behind.

        The loader is small, but the packer may add its own libraries to
        it, so the size of the dex alone cannot decide this. The packer's
        own library in assets can.
        """
        with tempfile.TemporaryDirectory() as tmp:
            apk = self._apk(tmp, b'dex\n035\x00' + b'\x00' * 8_000_000,
                            {'assets/libjiagu_64.so': b'\x7fELF' + b'\x00' * 800_000,
                             'assets/jiagu_config': b'{}'})
            level, reasons = check_clonable.verdict(check_clonable.scan(apk))
            self.assertEqual(level, 'blocked')
            self.assertTrue(any('jiagu' in r or 'packed' in r for r in reasons),
                            reasons)

    def test_a_packer_that_flattens_the_resources_is_blocked(self):
        """A packer that keeps every resource in the APK's root.

        The resources are still compiled and correct, but a tool cannot
        rebuild them, because it cannot tell which file belongs to which
        resource type.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'app.apk'
            with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
                z.writestr('classes.dex', b'dex\n035\x00' + b'\x00' * 2_000_000)
                z.writestr('AndroidManifest.xml', b'\x03\x00\x08\x00')
                z.writestr('resources.arsc', b'\x02\x00\x0c\x00')
                z.writestr('eEae.xml', b'\x03\x00\x08\x00' + b'\x00' * 380)
                z.writestr('7a.xml', b'\x03\x00\x08\x00' + b'\x00' * 380)
            level, reasons = check_clonable.verdict(check_clonable.scan(path))
            self.assertEqual(level, 'blocked')
            self.assertTrue(any('root' in r or 'packed' in r for r in reasons),
                            reasons)

    def test_an_app_with_normal_resources_is_not_blocked(self):
        """Resources under res/ are normal and must not raise a flag."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'app.apk'
            with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
                z.writestr('classes.dex', b'dex\n035\x00' + b'\x00' * 2_000_000)
                z.writestr('AndroidManifest.xml', b'\x03\x00\x08\x00')
                z.writestr('resources.arsc', b'\x02\x00\x0c\x00')
                z.writestr('res/values/strings.xml', b'<resources />')
                z.writestr('res/drawable/icon.png', b'\x89PNG')
            level, reasons = check_clonable.verdict(check_clonable.scan(path))
            self.assertNotEqual(level, 'blocked')
            self.assertNotIn('root', ' '.join(reasons))


class TestDexRewriteDecision(unittest.TestCase):
    """When the code does not mention the package id, the code stays as it is."""

    def _apk(self, tmp: str, dex: bytes) -> Path:
        path = Path(tmp) / 'app.apk'
        with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr('classes.dex', dex)
        return path

    def test_code_without_the_package_id_needs_no_rewrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            apk = self._apk(tmp, b'dex\n035\x00' + b'\x00' * 1000)
            self.assertFalse(dex_needs_rewrite(apk, 'com.example.app'))

    def test_code_with_the_package_id_has_to_be_rewritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            apk = self._apk(tmp, b'dex\n035\x00com.example.app\x00')
            self.assertTrue(dex_needs_rewrite(apk, 'com.example.app'))


class TestPackedAppComponentCheck(unittest.TestCase):
    """The component check has to know when it cannot say anything."""

    def test_a_tree_without_smali_passes(self):
        """The dex was kept as it was, so there is nothing to disagree with."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'AndroidManifest.xml').write_text(
                '<manifest package="com.example.app">'
                '<activity android:name="com.example.app.MainActivity" />'
                '</manifest>')
            self.assertEqual(check_components.main_for(root), 0)

    def test_a_packed_tree_passes(self):
        """The classes are unpacked at runtime, so they are not in the dex."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'AndroidManifest.xml').write_text(
                '<manifest package="com.example.app">'
                '<activity android:name="com.example.app.MainActivity" />'
                '</manifest>')
            (root / 'smali' / 'com' / 'example').mkdir(parents=True)
            (root / 'smali' / 'com' / 'example' / 'App.smali').write_text(
                '.class public final Lcom/example/App;\n')
            (root / 'assets').mkdir()
            (root / 'assets' / 'payload.eda').write_bytes(b'\x00' * 200_000)
            self.assertEqual(check_components.main_for(root), 0)


if __name__ == '__main__':
    unittest.main()
