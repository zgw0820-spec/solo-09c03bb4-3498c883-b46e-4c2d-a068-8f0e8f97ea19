"""Test fixtures: hand-built 32-bit split ZIP archives.

Python's zipfile cannot emit split-volume headers (disk numbers, disk-relative
offsets), so the builder here packs LFH/CDH/EOCD records itself and cuts the
byte stream at explicit boundaries.  Every archive is created inside the
pytest ``tmp_path`` sandbox directory.
"""

from __future__ import annotations

import os
import struct
import zlib

LFH_SIG = b"PK\x03\x04"
CDH_SIG = b"PK\x01\x02"
EOCD_SIG = b"PK\x05\x06"


def _deflate(data: bytes, level: int = 6) -> bytes:
    co = zlib.compressobj(level, zlib.DEFLATED, -15)
    return co.compress(data) + co.flush()


def build_stream(files: dict[str, bytes], method: int = 8,
                 eocd_comment: bytes = b"") -> tuple[bytearray, list[dict]]:
    """Return (full zip byte stream, per-member location metadata)."""
    stream = bytearray()
    meta = []
    for name, data in files.items():
        name_b = name.encode("utf-8")
        crc = zlib.crc32(data)
        if method == 8:
            payload = _deflate(data)
        elif method == 0:
            payload = data
        else:
            raise ValueError(method)
        lfh_start = len(stream)
        stream += struct.pack(
            "<IHHHHHIIIHH", 0x04034b50, 20, 0, method,
            0, 0, crc, len(payload), len(data), len(name_b), 0,
        )
        stream += name_b
        body_start = len(stream)
        stream += payload
        meta.append({
            "name": name, "crc": crc, "method": method,
            "comp_size": len(payload), "uncomp_size": len(data),
            "lfh_start": lfh_start, "body_start": body_start,
            "body_end": len(stream), "name_b": name_b,
        })

    cd_start = len(stream)
    for m in meta:
        stream += struct.pack(
            "<IHHHHHHIIIHHHHHII",
            0x02014b50, 20, 20, 0, m["method"], 0, 0, m["crc"],
            m["comp_size"], m["uncomp_size"], len(m["name_b"]), 0, 0,
            0, 0, 0, 0,  # disk number / attrs / lfh offset patched later
        )
        stream += m["name_b"]
    cd_size = len(stream) - cd_start

    eocd_start = len(stream)
    stream += struct.pack(
        "<IHHHHIIH", 0x06054b50, 0, 0, len(meta), len(meta),
        cd_size, 0, len(eocd_comment),
    )
    stream += eocd_comment
    return stream, meta


def _disk_of(offsets: list[int], global_off: int) -> int:
    for i, bound in enumerate(offsets):
        if global_off < bound:
            return i
    raise ValueError("offset beyond stream")


def write_split_archive(dst_dir: str, files: dict[str, bytes],
                        cut_points: list[int] | None = None, *,
                        cut_fracs: list[float] | None = None,
                        stem: str = "survey",
                        method: int = 8, eocd_comment: bytes = b"",
                        prebuilt: bytearray | None = None,
                        meta: list[dict] | None = None
                        ) -> tuple[list[str], list[int]]:
    """Cut the archive at global offsets and write .z01.../.zip files."""
    if prebuilt is None:
        stream, meta = build_stream(files, method=method,
                                    eocd_comment=eocd_comment)
    else:
        stream = prebuilt

    if cut_fracs is not None:
        cut_points = [max(1, int(len(stream) * f)) for f in cut_fracs]
    if cut_points is None:
        cut_points = [max(1, len(stream) // 2)]
    safe_cuts = [c for c in cut_points if 0 < c < len(stream)]
    if not safe_cuts:
        raise ValueError(f"没有有效切点: {cut_points}，流长度 {len(stream)}")
    bounds = list(safe_cuts) + [len(stream)]
    if bounds != sorted(set(bounds)):
        raise ValueError("切分点必须严格递增且小于流总长度")
    cut_points = safe_cuts
    # Patch CDH disk numbers and disk-relative LFH offsets, and the EOCD.
    for m in meta:
        disk = _disk_of(bounds, m["lfh_start"])
        base = bounds[disk - 1] if disk else 0
        m["start_disk"] = disk
        m["lfh_disk_off"] = m["lfh_start"] - base
    # locate actual cd start from first CDH signature
    cd_sig_pos = stream.find(CDH_SIG)
    p = cd_sig_pos
    for m in meta:
        name_len = len(m["name_b"])
        struct.pack_into("<H", stream, p + 34, m["start_disk"])
        struct.pack_into("<I", stream, p + 42, m["lfh_disk_off"])
        p += 46 + name_len

    last_disk = len(bounds) - 1
    eocd_pos = stream.rfind(EOCD_SIG)
    last_base = bounds[-2] if last_disk else 0
    struct.pack_into("<H", stream, eocd_pos + 4, last_disk)
    struct.pack_into("<H", stream, eocd_pos + 6, last_disk)
    struct.pack_into("<I", stream, eocd_pos + 16, cd_sig_pos - last_base)

    names = []
    sizes = []
    start = 0
    for i, bound in enumerate(bounds):
        if i == last_disk:
            name = f"{stem}.zip"
        else:
            name = f"{stem}.z{i + 1:02d}"
        path = os.path.join(dst_dir, name)
        with open(path, "wb") as fh:
            fh.write(stream[start:bound])
        names.append(name)
        sizes.append(bound - start)
        start = bound
    return names, sizes


def truncate_volume(dst_dir: str, name: str, length: int) -> None:
    with open(os.path.join(dst_dir, name), "r+b") as fh:
        fh.truncate(length)


def patch_byte(dst_dir: str, name: str, offset: int, value: int) -> None:
    with open(os.path.join(dst_dir, name), "r+b") as fh:
        fh.seek(offset)
        fh.write(bytes([value]))


def append_bytes(dst_dir: str, name: str, data: bytes) -> None:
    with open(os.path.join(dst_dir, name), "ab") as fh:
        fh.write(data)
