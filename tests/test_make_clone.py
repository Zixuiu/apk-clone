#!/usr/bin/env python3
"""Tests for the front door of the tool: scripts/make_clone.sh.

make_clone.sh is what a person (or an agent) actually runs. It is a bash
script, so the behaviour worth pinning down is the decisions it makes
before it hands the work to clone.sh: which package id the clone gets,
and what the file on the phone is called.

The decisions are made in bash, so they are tested by running the script
with the tools it calls replaced by stubs. That way the real control
flow is exercised without needing an APK, an aapt2, or a signing key.

Run: python3 -m pytest tests/ -q
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAKE_CLONE = ROOT / 'scripts' / 'make_clone.sh'


def make_stub(dirname: Path, name: str, output: str = '') -> None:
    """Write an executable stub that prints `output` and exits 0."""
    path = dirname / name
    path.write_text(f'#!/usr/bin/env bash\necho "{output}"\n')
    path.chmod(0o755)


class MakeCloneTest(unittest.TestCase):
    """make_clone.sh has to decide the package id and the file name."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

        # A fake APK the stubs can pretend to read.
        self.apk = self.tmp / 'app.apk'
        self.apk.write_bytes(b'not really an apk')

        # A directory that stands in for the tools.
        self.tools = self.tmp / 'tools'
        self.tools.mkdir()
        self.scripts = self.tmp / 'scripts'
        self.scripts.mkdir()
        shutil.copy(MAKE_CLONE, self.scripts / 'make_clone.sh')

        # The stub that stands in for clone.sh: it records what it was
        # asked to do, so the test can look at the decision.
        self.calls = self.tmp / 'calls.txt'
        clone_stub = self.scripts / 'clone.sh'
        clone_stub.write_text(
            '#!/usr/bin/env bash\n'
            'echo "$@" >> "$CALLS"\n'
            'echo "    分身安装包: /tmp/out.apk"\n'
        )
        clone_stub.chmod(0o755)

        # check_toolchain.py: always happy.
        (self.tools / 'check_toolchain.py').write_text(
            '#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n')

        # check_clonable.py: always happy.
        (self.tools / 'check_clonable.py').write_text(
            '#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n')

        # aapt2: reports the original package id.
        make_stub(self.tools, 'aapt2',
                  "package: name='io.github.ccch1mneyyy.dsh_app' versionCode='1'")

        # find_apk.py: no app by that package id is on the device.
        (self.tools / 'find_apk.py').write_text(
            '#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n')

    def run_make_clone(self, *args):
        env = dict(os.environ)
        env['CALLS'] = str(self.calls)
        env['PATH'] = f"{self.tools}:{env['PATH']}"
        return subprocess.run(
            ['bash', str(self.scripts / 'make_clone.sh'), *args],
            capture_output=True, text=True, env=env)

    def clone_args(self):
        """The arguments the script passed on to clone.sh."""
        self.assertTrue(self.calls.exists(), 'clone.sh was never called')
        return self.calls.read_text()

    # ---------------------------------------------------------- package id

    def test_the_clone_gets_the_original_id_plus_clone(self):
        self.run_make_clone('--apk', str(self.apk))
        self.assertIn('--id io.github.ccch1mneyyy.dsh_app.clone',
                      self.clone_args())

    def test_an_explicit_id_is_used_as_it_is(self):
        self.run_make_clone('--apk', str(self.apk),
                            '--id', 'io.github.ccch1mneyyy.dsh_app.lianyuan')
        self.assertIn('--id io.github.ccch1mneyyy.dsh_app.lianyuan',
                      self.clone_args())

    def test_an_explicit_id_may_not_be_the_original(self):
        """The clone cannot share the original's id -- they would overwrite
        each other on the device."""
        r = self.run_make_clone('--apk', str(self.apk),
                                '--id', 'io.github.ccch1mneyyy.dsh_app')
        self.assertNotEqual(0, r.returncode)
        self.assertIn('package id of its own', r.stderr)

    def test_an_explicit_id_that_is_taken_is_refused(self):
        """find_apk.py finds an app with that id already on the device."""
        (self.tools / 'find_apk.py').write_text(
            '#!/usr/bin/env python3\n'
            'import sys\n'
            'print("/sdcard/Download/other.apk")\n')

        r = self.run_make_clone('--apk', str(self.apk),
                                '--id', 'com.example.taken')
        self.assertNotEqual(0, r.returncode)
        self.assertIn('already taken', r.stderr)
        self.assertFalse(self.calls.exists(),
                         'the build ran even though the id was taken')

    def test_replace_allows_upgrading_a_clone_that_is_already_there(self):
        """Upgrading a clone means building the same id again."""
        (self.tools / 'find_apk.py').write_text(
            '#!/usr/bin/env python3\n'
            'import sys\n'
            'print("/sdcard/Download/old-clone.apk")\n')

        r = self.run_make_clone('--apk', str(self.apk),
                                '--id', 'com.example.upgrade', '--replace')
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertIn('--id com.example.upgrade', self.clone_args())
        self.assertIn('replacing', r.stdout)

    # ------------------------------------------------------------ file name

    def test_the_file_is_named_after_the_app(self):
        self.run_make_clone('--apk', str(self.apk), '--name', 'DSH Go')
        self.assertIn('--file DSH Go分身.apk', self.clone_args())

    def test_the_file_name_does_not_repeat_the_package_id(self):
        """The package id is already in the output; repeating its last
        part in the file name only makes the name harder to read."""
        self.run_make_clone('--apk', str(self.apk), '--name', 'DSH Go')
        self.assertNotIn('clone.apk', self.clone_args())

    def test_a_taken_file_name_gets_a_number(self):
        """An older clone may still be installed; do not overwrite it."""
        out = self.tmp / 'out'
        out.mkdir()
        (out / 'DSH Go分身.apk').write_bytes(b'old')

        self.run_make_clone('--apk', str(self.apk), '--name', 'DSH Go',
                            '--out', str(out))
        self.assertIn('--file DSH Go分身-2.apk', self.clone_args())


if __name__ == '__main__':
    unittest.main()
