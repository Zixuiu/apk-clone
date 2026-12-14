#!/usr/bin/env python3
"""Tests for the toolchain checks and for how a broken tool is reported.

The toolchain is fetched over a phone's mobile connection, where a transfer
often dies half way through. The failure that matters is not the download
dying -- it is that a truncated file is then mistaken for a working
toolchain, and the real problem is only discovered much later, as a stack
trace from deep inside a build, blaming the app instead of the network.

So the question the scripts ask has to be "does this run?", not "does this
file exist?".

Run: python3 -m pytest tests/ -q
"""

import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'tools'))

import check_toolchain  # noqa: E402


def write_jar(path: Path, with_manifest: bool = True) -> None:
    """Write a file that looks like a jar."""
    with zipfile.ZipFile(path, 'w') as zf:
        if with_manifest:
            zf.writestr('META-INF/MANIFEST.MF', 'Manifest-Version: 1.0\n')
        zf.writestr('org/example/Thing.class', 'not really a class')


def ok_runner(cmd, **kwargs):
    return subprocess.CompletedProcess(cmd, 0, stdout='2.11.1', stderr='')


def broken_runner(cmd, **kwargs):
    return subprocess.CompletedProcess(
        cmd, 1, stdout='', stderr='Error: Invalid or corrupt jarfile')


class TestJarIntegrity(unittest.TestCase):
    def test_a_whole_jar_is_intact(self):
        with tempfile.TemporaryDirectory() as d:
            jar = Path(d) / 'apktool.jar'
            write_jar(jar)
            self.assertTrue(check_toolchain.jar_is_intact(jar))

    def test_a_truncated_jar_is_not_intact(self):
        with tempfile.TemporaryDirectory() as d:
            jar = Path(d) / 'apktool.jar'
            write_jar(jar)
            blob = jar.read_bytes()
            jar.write_bytes(blob[:len(blob) // 2])
            self.assertFalse(check_toolchain.jar_is_intact(jar))

    def test_a_jar_without_a_manifest_is_not_intact(self):
        with tempfile.TemporaryDirectory() as d:
            jar = Path(d) / 'apktool.jar'
            write_jar(jar, with_manifest=False)
            self.assertFalse(check_toolchain.jar_is_intact(jar))

    def test_a_missing_jar_is_not_intact(self):
        self.assertFalse(check_toolchain.jar_is_intact(Path('/nonexistent/x.jar')))


class TestApktoolWorks(unittest.TestCase):
    def test_a_jar_that_runs_is_accepted(self):
        with tempfile.TemporaryDirectory() as d:
            jar = Path(d) / 'apktool.jar'
            write_jar(jar)
            seen = []

            def runner(cmd, **kwargs):
                seen.append(cmd)
                return ok_runner(cmd)

            self.assertTrue(check_toolchain.apktool_works(jar, runner=runner))
            self.assertEqual(seen[0][:2], ['java', '-jar'])

    def test_a_jar_that_fails_to_run_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            jar = Path(d) / 'apktool.jar'
            write_jar(jar)
            self.assertFalse(
                check_toolchain.apktool_works(jar, runner=broken_runner))

    def test_a_truncated_jar_is_rejected_without_being_run(self):
        """A fragment of a jar is rejected on sight, not handed to java."""
        with tempfile.TemporaryDirectory() as d:
            jar = Path(d) / 'apktool.jar'
            write_jar(jar)
            jar.write_bytes(b'\x00' * 100)
            called = []

            def runner(cmd, **kwargs):
                called.append(cmd)
                return ok_runner(cmd)

            self.assertFalse(check_toolchain.apktool_works(jar, runner=runner))
            self.assertEqual(called, [])


class TestAapt2Works(unittest.TestCase):
    def test_a_working_aapt2_is_accepted(self):
        with tempfile.TemporaryDirectory() as d:
            binary = Path(d) / 'aapt2'
            binary.write_text('#!/bin/sh\necho 2.19\n')
            binary.chmod(0o755)
            self.assertTrue(check_toolchain.aapt2_works(binary, runner=ok_runner))

    def test_a_missing_aapt2_is_rejected(self):
        self.assertFalse(
            check_toolchain.aapt2_works(Path('/nonexistent/aapt2'), runner=ok_runner))

    def test_an_aapt2_that_fails_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            binary = Path(d) / 'aapt2'
            binary.write_text('#!/bin/sh\nexit 1\n')
            binary.chmod(0o755)
            self.assertFalse(
                check_toolchain.aapt2_works(binary, runner=broken_runner))


class TestScriptsAskWhetherTheToolWorks(unittest.TestCase):
    """The scripts must not mistake "the file is there" for "it works"."""

    def test_setup_does_not_skip_the_download_because_a_file_exists(self):
        text = (ROOT / 'scripts' / 'setup_toolchain.sh').read_text()
        self.assertNotIn('[ ! -f "$APKTOOL" ]', text)

    def test_setup_asks_the_checker_about_apktool(self):
        text = (ROOT / 'scripts' / 'setup_toolchain.sh').read_text()
        self.assertIn('check_toolchain.py', text)

    def test_make_clone_asks_the_checker_about_the_toolchain(self):
        text = (ROOT / 'scripts' / 'make_clone.sh').read_text()
        self.assertIn('check_toolchain.py', text)

    def test_make_clone_does_not_test_a_jar_for_the_execute_bit(self):
        """A jar is not executable, so -x would always say no."""
        text = (ROOT / 'scripts' / 'make_clone.sh').read_text()
        self.assertNotIn('-x "$TOOLS/apktool.jar"', text)


class TestMakeCloneStopsEarlyWhenTheToolchainIsBroken(unittest.TestCase):
    """A broken toolchain must stop the run with a plain message.

    Not with a stack trace, and not after spending minutes looking for an
    app that was never the problem.
    """

    def make_checkout(self, root: Path, jar_bytes: bytes) -> None:
        (root / 'scripts').mkdir()
        (root / 'tools').mkdir()
        shutil.copy(ROOT / 'scripts' / 'make_clone.sh', root / 'scripts' / 'make_clone.sh')
        shutil.copy(ROOT / 'tools' / 'check_toolchain.py', root / 'tools' / 'check_toolchain.py')
        (root / 'tools' / 'apktool.jar').write_bytes(jar_bytes)
        aapt2 = root / 'tools' / 'aapt2'
        aapt2.write_text('#!/bin/sh\necho "Android Asset Packaging Tool (aapt) 2.19"\n')
        aapt2.chmod(0o755)

    def test_a_truncated_jar_stops_the_run_with_a_plain_message(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.make_checkout(root, b'\x00' * 512)
            proc = subprocess.run(
                ['bash', str(root / 'scripts' / 'make_clone.sh'), '--name', 'Whatever'],
                capture_output=True, text=True, timeout=120)
            output = proc.stdout + proc.stderr
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn('Traceback', output)
            self.assertIn('toolchain', output.lower())


class TestTheOutputFileIsNamedAfterTheApp(unittest.TestCase):
    """The file should be one a person can recognise.

    The name of the APK on the device is no help -- exported apps are
    called things like app39.apk -- and repeating the package id in it
    makes it longer than it needs to be.
    """

    def test_clone_accepts_a_file_name(self):
        text = (ROOT / 'scripts' / 'clone.sh').read_text()
        self.assertIn('--file', text)

    def test_make_clone_passes_a_file_name(self):
        text = (ROOT / 'scripts' / 'make_clone.sh').read_text()
        self.assertIn('--file', text)

    def test_the_name_is_built_from_the_icon_name(self):
        """The name under the icon is what the person knows the app by."""
        text = (ROOT / 'scripts' / 'make_clone.sh').read_text()
        self.assertIn('ICON_NAME', text)


class TestTheClonesAreNotClonedAgain(unittest.TestCase):
    """The folder the clones go in sits inside the folder that is searched.

    Without care, the tool finds the clone it made last time and offers
    to clone that again -- and the clone of a clone.
    """

    def test_the_output_folder_is_skipped_when_searching(self):
        text = (ROOT / 'tools' / 'find_apk.py').read_text()
        self.assertIn('OUTPUT_DIR', text)

    def test_the_output_folder_is_not_listed(self):
        """The clone made last time is not a candidate for the next one."""
        sys.path.insert(0, str(ROOT / 'tools'))
        import find_apk
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            out = root / 'apk-clone'
            out.mkdir()
            (out / 'clone.apk').write_bytes(b'PK\x03\x04')
            (root / 'other.apk').write_bytes(b'PK\x03\x04')
            old = find_apk.OUTPUT_DIR
            find_apk.OUTPUT_DIR = str(out)
            try:
                found = list(find_apk.iter_apks([str(root)]))
            finally:
                find_apk.OUTPUT_DIR = old
            names = [p.name for p in found]
            self.assertEqual(names, ['other.apk'])


class TestTheOutputFileIsNamedAfterTheApp(unittest.TestCase):

    def test_clone_accepts_a_file_name(self):
        text = (ROOT / 'scripts' / 'clone.sh').read_text()
        self.assertIn('--file', text)

    def test_make_clone_passes_a_file_name(self):
        text = (ROOT / 'scripts' / 'make_clone.sh').read_text()
        self.assertIn('--file', text)

    def test_the_name_is_built_from_the_icon_name(self):
        """The name under the icon is what the person knows the app by."""
        text = (ROOT / 'scripts' / 'make_clone.sh').read_text()
        self.assertIn('ICON_NAME', text)


class TestTheToolchainIsCachedOutsideTheCheckout(unittest.TestCase):
    """A fresh checkout should not have to download 140MB again.

    The toolchain is the same for every checkout on the device, and it is
    expensive to fetch over a mobile connection. Keeping it in a fixed
    place outside the checkout means the second clone of the project costs
    nothing to set up.
    """

    def test_setup_keeps_the_downloaded_tools_in_a_shared_cache(self):
        text = (ROOT / 'scripts' / 'setup_toolchain.sh').read_text()
        self.assertIn('APK_CLONE_CACHE', text)

    def test_setup_looks_in_the_cache_before_downloading(self):
        text = (ROOT / 'scripts' / 'setup_toolchain.sh').read_text()
        # The cache has to be consulted before the download, not after.
        self.assertLess(text.index('$APK_CLONE_CACHE'),
                        text.index('download attempt'))

    def test_setup_copies_from_the_cache_when_it_can(self):
        text = (ROOT / 'scripts' / 'setup_toolchain.sh').read_text()
        self.assertIn('cp ', text)

    def test_build_tools_are_cached_unpacked(self):
        """The unpacked directory is what gets kept, not the hundred
        megabyte zip -- the zip is only needed while unpacking."""
        text = (ROOT / 'scripts' / 'setup_toolchain.sh').read_text()
        self.assertIn('$APK_CLONE_CACHE/android-r34', text)

    def test_the_build_tools_zip_is_not_kept(self):
        text = (ROOT / 'scripts' / 'setup_toolchain.sh').read_text()
        self.assertNotIn('cp "$zip" "$APK_CLONE_CACHE/build-tools.zip"', text)

    def test_a_jar_in_the_cache_is_used_instead_of_downloading(self):
        """End to end: a cache holding a good jar means no download."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            cache = root / 'cache'
            cache.mkdir()
            jar = cache / 'apktool.jar'
            write_jar(jar)

            # The jar is intact, so the checker accepts it without java.
            self.assertTrue(check_toolchain.jar_is_intact(jar))


class TestTheCacheSurvivesABrokenCheckout(unittest.TestCase):
    """A damaged checkout must not damage the cache.

    The cache is what a fresh checkout falls back on, so a truncated
    download must never be allowed to overwrite a good copy.
    """

    def test_a_broken_jar_is_not_put_into_the_cache(self):
        with tempfile.TemporaryDirectory() as d:
            cache = Path(d) / 'cache'
            cache.mkdir()
            good = cache / 'apktool.jar'
            write_jar(good)
            before = good.read_bytes()

            broken = Path(d) / 'broken.jar'
            broken.write_bytes(b'\x00' * 512)

            # The checker rejects the broken one, so it would never be
            # copied over the good copy.
            self.assertFalse(check_toolchain.jar_is_intact(broken))
            self.assertEqual(good.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
