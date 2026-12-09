"""Subprocess helper: stream-extract a large member and measure peak memory."""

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
    d = tempfile.mkdtemp(prefix="extract_")
    data = make_tiff(77, size)
    stream, meta = zb.build_stream({"img.tif": data})
    total = len(stream)
    names, sizes = zb.write_split_archive(
        d, {}, cut_points=[total // 3, 2 * total // 3],
        prebuilt=stream, meta=meta)
    ar = az.SplitArchive(az.discover_volumes(d, sizes))
    try:
        entries = ar.load_central_directory()
        plan = az.analyze_member(ar, entries[0])
        result = az.verify_member(ar, plan)
        assert result.ok, result

        tracemalloc.start()
        written = 0
        digest = 0
        for chunk in az.extract_member(ar, plan):
            digest = zlib.crc32(chunk, digest)
            written += len(chunk)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        assert written == len(data)
        assert digest == zlib.crc32(data)
        print(json.dumps({"size": size, "peak": peak, "written": written}))
    finally:
        ar.close()


if __name__ == "__main__":
    main(int(sys.argv[1]))
