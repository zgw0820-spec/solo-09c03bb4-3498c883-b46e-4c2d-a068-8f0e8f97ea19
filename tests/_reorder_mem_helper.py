"""Subprocess helper: measure peak memory of a full volume-order verification.

Runs under ``python -I`` against a hand-built multi-volume split archive whose
single member spans every disk, and prints the tracemalloc peak as JSON.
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

from app import reorder as ro  # noqa: E402
from tests import zip_builder as zb  # noqa: E402


def make_tiff(seed: int, size: int) -> bytes:
    state = zlib.crc32(str(seed).encode())
    buf = bytearray(b"II\x2a\x00")
    while len(buf) < size:
        state = zlib.crc32(state.to_bytes(4, "little"))
        buf += state.to_bytes(4, "little")
    return bytes(buf[:size])


def main(size: int) -> None:
    d = tempfile.mkdtemp(prefix="reorder_mem_")
    data = make_tiff(42, size)
    stream, meta = zb.build_stream({"img.tif": data})
    total = len(stream)
    names, sizes = zb.write_marker_split_archive(
        d, {"img.tif": data},
        cut_points=[total // 4, total // 2, 3 * total // 4])

    last = names[-1]
    unknown = list(reversed(names[:-1]))  # force the API to recover order
    tracemalloc.start()
    verdict = ro.check_volume_order(d, last, unknown, sizes)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert verdict["result"] == "unique", verdict
    print(json.dumps({"size": size, "peak": peak,
                      "order": verdict["unique_order"]}))


if __name__ == "__main__":
    main(int(sys.argv[1]))
