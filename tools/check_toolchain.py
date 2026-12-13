#!/usr/bin/env python3
"""Check that the tools this project needs are present and actually work.

The tools are fetched over a phone's mobile connection, and a transfer that
dies half way through leaves a truncated file behind. A truncated jar is
worse than no jar at all: it looks like the toolchain is installed, and the
real problem only surfaces much later as a confusing failure deep inside a
build -- blaming the app rather than the network.

So the question asked here is never "does this file exist?" but "does this
run?".

Usage:
    check_toolchain.py --jar /path/to/apktool.jar
    check_toolchain.py --aapt2 /path/to/aapt2
    check_toolchain.py --jar ... --aapt2 ...      # all must work
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import zipfile
from pathlib import Path

# A whole jar starts with the zip local-file-header magic. A fragment
# downloaded part way through usually does not -- but the check below does
# not rely on it, because some transfers land on a byte boundary.
ZIP_MAGIC = b'PK\x03\x04'


def jar_is_intact(jar: Path) -> bool:
    """Whether the file is a whole jar rather than a fragment of one."""
    try:
        with zipfile.ZipFile(jar) as zf:
            # A jar always carries a manifest. Its absence means the file
            # is a fragment, or something else entirely.
            names = zf.namelist()
            if not any(n.endswith('MANIFEST.MF') for n in names):
                return False
            bad = zf.testzip()
            return bad is None
    except (OSError, zipfile.BadZipFile, RuntimeError):
        return False


def _run(cmd, runner) -> subprocess.CompletedProcess:
    try:
        return runner(cmd)
    except (OSError, subprocess.SubprocessError):
        return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='')


def apktool_works(jar: Path, runner=None) -> bool:
    """Whether apktool can be run from this jar.

    The file is checked before java is asked to run it: handing a fragment
    to java produces a message about a corrupt jarfile, which says nothing
    about the real problem, and on a slow connection costs a JVM start.
    """
    if not jar or not Path(jar).exists():
        return False
    if not jar_is_intact(Path(jar)):
        return False
    runner = runner or subprocess.run
    out = _run(['java', '-jar', str(jar), '--version'], runner)
    return out.returncode == 0


def aapt2_works(binary: Path, runner=None) -> bool:
    """Whether aapt2 runs."""
    if not binary or not Path(binary).exists():
        return False
    runner = runner or subprocess.run
    out = _run([str(binary), 'version'], runner)
    return out.returncode == 0


def _report(label: str, path: Path, ok: bool) -> bool:
    if ok:
        print(f'    {label}: ok ({path})')
    else:
        print(f'    {label}: broken ({path})', file=sys.stderr)
    return ok


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--jar', type=Path, help='apktool jar to check')
    ap.add_argument('--aapt2', type=Path, help='aapt2 binary to check')
    ap.add_argument('--quiet', action='store_true',
                    help='print nothing; the exit status is the answer')
    args = ap.parse_args()

    checks = []
    if args.jar:
        checks.append(_report('apktool', args.jar,
                              apktool_works(args.jar)))
    if args.aapt2:
        checks.append(_report('aapt2', args.aapt2,
                              aapt2_works(args.aapt2)))

    if not checks:
        ap.error('nothing to check')

    return 0 if all(checks) else 1


if __name__ == '__main__':
    sys.exit(main())
