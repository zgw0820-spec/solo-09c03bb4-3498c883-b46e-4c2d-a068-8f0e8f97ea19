"""Subprocess helper for the constant-memory test.

Builds a split archive of the requested size, runs analyze + streaming
verify against it, and prints the tracemalloc peak as JSON.  Runs under
``python -I`` and never imports from the current working directory beyond
the explicitly inserted repository root.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import tracemalloc
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import archive as az  # noqa: E402
from tests import zip_builder as zb  # noqa: E402


def make_tiff(seed: int, size: int) -> bytes:
    state = zlib.crc32(str(seed).encode())
    buf = bytearray(b"II\x2a\x00")
    while len(buf) < size:
        state = zlib.crc32(state.to_bytes(4, "little"))
        buf += state.to_bytes(4, "little")
    return bytes(buf[:size])


def main(size: int) -> None:
    d = tempfile.mkdtemp(prefix="memcase_")
    data = make_tiff(99, size)
    names, sizes = zb.write_split_archive(
        d, {"img.tif": data}, cut_fracs=[0.5])
    ar = az.SplitArchive(az.discover_volumes(d, sizes))
    try:
        entries = ar.load_central_directory()
        plan = az.analyze_member(ar, entries[0])
        tracemalloc.start()
        result = az.verify_member(ar, plan)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert result.ok, result
        print(json.dumps({"size": size, "peak": peak, "ok": True}))
    finally:
        ar.close()


if __name__ == "__main__":
    main(int(sys.argv[1]))
