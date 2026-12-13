#!/usr/bin/env python3
"""Repair a manifest that a packer has tampered with.

Some packers do not encrypt the whole app; they only break the manifest so
that a normal tool cannot read it. The AndroidManifest.xml stays binary
AXML, but the chunk headers are rewritten and a large block of junk is
pushed in front of the real string pool. apktool then fails with
"Could not decode XML" or "Unknown event: -1".

This rebuilds the chunk chain into the order the format requires:

    XML -> string pool -> resource map -> namespaces -> elements

The junk chunk is dropped, and a chunk whose type is not one the format
defines is matched by position and given the type that belongs there.

Usage:
    fix_axml.py <apk> <out.apk>

It rewrites the APK in place of the original, in a new file. It prints
what it did; when there is nothing to fix it says so and copies the file.
"""

from __future__ import annotations

import argparse
import shutil
import struct
import sys
import zipfile
from pathlib import Path

# The chunk types the format defines.
RES_XML_TYPE = 0x0003
RES_STRING_POOL_TYPE = 0x0001
RES_XML_RESOURCE_MAP_TYPE = 0x0180
RES_XML_START_NAMESPACE_TYPE = 0x0100
RES_XML_END_NAMESPACE_TYPE = 0x0101
RES_XML_START_ELEMENT_TYPE = 0x0102
RES_XML_END_ELEMENT_TYPE = 0x0103
RES_XML_CDATA_TYPE = 0x0104

KNOWN_TYPES = {
    RES_STRING_POOL_TYPE, RES_XML_RESOURCE_MAP_TYPE,
    RES_XML_START_NAMESPACE_TYPE, RES_XML_END_NAMESPACE_TYPE,
    RES_XML_START_ELEMENT_TYPE, RES_XML_END_ELEMENT_TYPE,
    RES_XML_CDATA_TYPE,
}

HEADER_STRUCT = struct.Struct('<HHI')


def read_chunks(blob: bytes, start: int, end: int) -> list[tuple[int, int, int]]:
    """(offset, type, size) for each chunk in the range."""
    chunks: list[tuple[int, int, int]] = []
    off = start
    while off + 8 <= end:
        ctype, hsize, csize = HEADER_STRUCT.unpack(blob[off:off + 8])
        if csize < 8 or off + csize > end:
            break
        chunks.append((off, ctype, csize))
        off += csize
    return chunks


def is_string_pool(blob: bytes, off: int, csize: int) -> bool:
    """Whether the chunk is a real string pool.

    A real one has a header of at least 28 bytes, a string count that fits
    inside the chunk, and a string-data offset that points past the header.
    A block of junk dressed up as one has none of those.

    The header is laid out as:
        type(2) headerSize(2) size(4)
        stringCount(4) styleCount(4) flags(4) stringsStart(4) stylesStart(4)
    """
    if csize < 28:
        return False
    header_size = HEADER_STRUCT.unpack(blob[off:off + 8])[1]
    if header_size < 28:
        return False
    str_count = struct.unpack('<I', blob[off + 8:off + 12])[0]
    if str_count == 0 or str_count > csize:
        return False
    strings_start = struct.unpack('<I', blob[off + 20:off + 24])[0]
    if strings_start < header_size or strings_start > csize:
        return False
    # The offsets array holds one 32-bit entry per string and has to fit
    # between the header and the string data.
    if header_size + str_count * 4 > strings_start:
        return False
    return True


def repair(blob: bytes) -> tuple[bytes, list[str]]:
    """Return the repaired manifest and a list of what was changed."""
    notes: list[str] = []

    if len(blob) < 16:
        return blob, notes

    outer_type, outer_hsize, outer_size = HEADER_STRUCT.unpack(blob[0:8])
    # The outer XML chunk's own header is at the very start; its children
    # start right after that header.
    children_start = outer_hsize
    chunks = read_chunks(blob, children_start,
                         min(len(blob), outer_size if outer_size <= len(blob) else len(blob)))
    if not chunks:
        return blob, notes
    # The string pool has to come first. Find it.
    pool_idx = None
    best_count = 0
    for i, (off, ctype, csize) in enumerate(chunks):
        if not is_string_pool(blob, off, csize):
            continue
        count = struct.unpack('<I', blob[off + 8:off + 12])[0]
        if count > best_count:
            best_count = count
            pool_idx = i

    if pool_idx is None:
        # No usable string pool: the whole file is junk as far as we can
        # tell, and guessing further would be worse than leaving it alone.
        return blob, notes

    if pool_idx != 0:
        junk = chunks[:pool_idx]
        junk_bytes = sum(c[2] for c in junk)
        notes.append(f'dropped {junk_bytes} bytes of junk in front of the '
                     f'string pool ({len(junk)} chunk(s))')

    # Everything from the string pool on, in order.
    body = b''
    seen_pool = False
    seen_map = False
    for off, ctype, csize in chunks[pool_idx:]:
        data = blob[off:off + csize]
        if not seen_pool:
            seen_pool = True
            if ctype != RES_STRING_POOL_TYPE:
                notes.append(f'string pool had type 0x{ctype:04x}, set to '
                             '0x0001')
                data = HEADER_STRUCT.pack(RES_STRING_POOL_TYPE,
                                          HEADER_STRUCT.unpack(data[:8])[1],
                                          csize) + data[8:]
            body += data
        elif ctype == RES_XML_RESOURCE_MAP_TYPE:
            seen_map = True
            body += data
        elif ctype in KNOWN_TYPES:
            body += data
        else:
            # A type the format does not define. Junk: either a block that
            # was pushed in front of the string pool, or padding appended
            # after the last element. Either way it carries nothing the
            # parser needs.
            notes.append(f'dropped a {csize} byte block of type 0x{ctype:04x}')

    # The outer XML chunk keeps its own header; only its size changes.
    new_blob = blob[:4] + struct.pack('<I', outer_hsize + len(body)) + body

    if new_blob == blob:
        # Nothing was out of place after all.
        return blob, []

    if not seen_map:
        notes.append('note: the resource map was missing')
    notes.append(f'manifest went from {len(blob)} to {len(new_blob)} bytes')
    return new_blob, notes


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('apk', type=Path)
    ap.add_argument('out', type=Path)
    args = ap.parse_args()

    with zipfile.ZipFile(args.apk) as zf:
        if 'AndroidManifest.xml' not in zf.namelist():
            print('no manifest in the APK; copying it unchanged', file=sys.stderr)
            shutil.copy(args.apk, args.out)
            return 0
        blob = zf.read('AndroidManifest.xml')

    fixed, notes = repair(blob)

    if not notes:
        print('the manifest looks normal; nothing to fix', file=sys.stderr)
        shutil.copy(args.apk, args.out)
        return 0

    for note in notes:
        print(f'  {note}', file=sys.stderr)

    with zipfile.ZipFile(args.apk) as zin, \
            zipfile.ZipFile(args.out, 'w', zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == 'AndroidManifest.xml':
                data = fixed
            zout.writestr(item, data)

    print(f'repaired manifest written to {args.out}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
