"""卷序核对 API 的端到端测试。

覆盖：唯一解、多解（不推荐）、无解（卷长不符/正文损坏/中央目录损坏）、
真实跨盘标记 PK\\x07\\x08、成员跨多卷、本地头与中央目录不一致、入参校验、
只读保证，以及峰值内存不随卷大小增长。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zlib

from tests import zip_builder as zb

VERIFY_PATH = "/api/volume-order/verify"


def make_tiff(seed: int, size: int) -> bytes:
    state = zlib.crc32(str(seed).encode())
    buf = bytearray(b"II\x2a\x00")
    while len(buf) < size:
        state = zlib.crc32(state.to_bytes(4, "little"))
        buf += state.to_bytes(4, "little")
    return bytes(buf[:size])


def _scramble(vol_dir: str, names: list[str], sizes: list[int]):
    """Rename the non-final volumes to arrival-order style names.

    Each physical volume keeps its bytes; only its filename changes.  The
    returned ``unknown_volumes`` list is then shuffled so the API must recover
    the true order itself.
    """
    last = names[-1]
    unknown = names[:-1]
    arrival = [f"recv_{i + 1:02d}.bin" for i in range(len(unknown))]
    for src, dst in zip(unknown, arrival):
        os.rename(os.path.join(vol_dir, src), os.path.join(vol_dir, dst))
    shuffled = list(arrival)
    shuffled.reverse()
    return last, shuffled, sizes


def test_unique_solution_returns_rename_suggestion(client):
    c, vol_dir = client
    tiff = make_tiff(1, 120_000)
    stream, meta = zb.build_stream({"map_a.tif": tiff, "note.txt": b"hi" * 40})
    total = len(stream)
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[total // 4, total // 2, 3 * total // 4],
        prebuilt=stream, meta=meta)
    last, unknown, original_sizes = _scramble(vol_dir, names, sizes)

    resp = c.post(VERIFY_PATH, json={
        "last_volume": last, "unknown_volumes": unknown,
        "original_sizes": original_sizes})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["result"] == "unique"
    # The recovered order maps each scrambled name back to its original slot.
    recovered = [os.path.basename(s["current_name"]) for s in
                 body["rename_suggestion"]]
    assert body["unique_order"] == recovered
    assert [s["target_name"] for s in body["rename_suggestion"]] == names
    assert body["valid_order_count"] == 1
    assert body["members_verified"] == 2

    suggestion = body["rename_suggestion"]
    assert [s["target_name"] for s in suggestion] == names
    assert all(isinstance(s["rename_required"], bool) for s in suggestion)
    by_current = {s["current_name"]: s for s in suggestion}
    # The last volume keeps its standard .zip name.
    assert by_current[last]["target_name"].endswith(".zip")
    assert by_current[last]["rename_required"] is False
    # Every scrambled volume must be mapped back to a .zNN target.
    for pos, s in enumerate(suggestion[:-1], start=1):
        assert s["target_name"].endswith(f".z{pos:02d}")
        assert s["rename_required"] is True


def test_ambiguous_two_valid_orders_no_recommendation(client):
    # Two physically identical, equal-size volumes: swapping them preserves
    # every byte, so both orders must pass.  The identical middle volumes are
    # built from Z_FULL_FLUSH-segmented deflate blocks: the full flush resets
    # the LZ dictionary, so the same plaintext segment compresses to the same
    # byte string twice while the concatenation stays one valid raw stream.
    c, vol_dir = client

    def seg(data: bytes) -> bytes:
        co = zlib.compressobj(6, zlib.DEFLATED, -15)
        return co.compress(data) + co.flush(zlib.Z_FULL_FLUSH)

    a = bytes((i * 37 + 11) % 256 for i in range(16_384))
    b = bytes((i * 91 + 5) % 256 for i in range(16_384))
    plain = a + b + b
    payload = seg(a) + seg(b) + seg(b)
    assert seg(b) == seg(b)  # full-flush segments are reproducible
    stream, meta = zb.build_stream_with_payload(
        payload, "rep.tif", len(plain), zlib.crc32(plain))

    body_start = meta[0]["body_start"]
    s0, s1 = len(seg(a)), len(seg(b))
    cut1 = body_start + s0
    cut2 = cut1 + s1
    cut3 = cut2 + s1
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[cut1, cut2, cut3],
        prebuilt=stream, meta=meta)
    assert sizes[1] == sizes[2]
    with open(os.path.join(vol_dir, names[1]), "rb") as fh:
        middle = fh.read()
    with open(os.path.join(vol_dir, names[2]), "wb") as fh:
        fh.write(middle)

    last = names[-1]
    unknown = names[:-1]
    resp = c.post(VERIFY_PATH, json={
        "last_volume": last, "unknown_volumes": unknown,
        "original_sizes": sizes})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["result"] == "ambiguous"
    assert body["valid_order_count"] >= 2
    assert len(body["valid_orders"]) == 2
    assert "rename_suggestion" not in body
    assert "unique_order" not in body
    # The two reported orders genuinely differ.
    assert body["valid_orders"][0] != body["valid_orders"][1]
    # Every listed order still ends with the fixed last volume and uses all
    # volumes exactly once.
    for order in body["valid_orders"]:
        assert order[-1] == last
        assert sorted(order) == sorted(names)


def test_no_solution_when_manifest_size_mismatch(client):
    c, vol_dir = client
    tiff = make_tiff(2, 40_000)
    names, sizes = zb.write_split_archive(
        vol_dir, {"a.tif": tiff}, cut_fracs=[0.33, 0.66])
    last, unknown, _ = _scramble(vol_dir, names, sizes)
    wrong_sizes = list(sizes)
    wrong_sizes[0] += 7  # manifest disagrees with the real first-volume length

    resp = c.post(VERIFY_PATH, json={
        "last_volume": last, "unknown_volumes": unknown,
        "original_sizes": wrong_sizes})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["result"] == "no_solution"
    assert body["valid_order_count"] == 0
    assert body["candidates_checked"] >= 2
    assert body["failure_summary"]
    assert any("长度" in item["reason"] for item in body["failure_summary"])
    for fail in body["failed_orders"]:
        assert fail["reason"] and fail["failed_volumes"]


def test_no_solution_when_body_corrupted(client):
    c, vol_dir = client
    tiff = make_tiff(3, 80_000)
    stream, meta = zb.build_stream({"a.tif": tiff})
    total = len(stream)
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[total // 3, 2 * total // 3],
        prebuilt=stream, meta=meta)
    # Corrupt a deflate body byte inside the first volume (after its LFH).
    zb.patch_byte(vol_dir, names[0], 60, 0xFF)
    last, unknown, _ = _scramble(vol_dir, names, sizes)

    resp = c.post(VERIFY_PATH, json={
        "last_volume": last, "unknown_volumes": unknown,
        "original_sizes": sizes})
    body = resp.json()
    assert body["result"] == "no_solution"
    joined = " ".join(item["reason"] for item in body["failure_summary"])
    assert "CRC" in joined or "Deflate" in joined or "长度" in joined


def test_central_directory_damaged_returns_422(client):
    c, vol_dir = client
    tiff = make_tiff(4, 4_096)
    stream, meta = zb.build_stream({"a.tif": tiff})
    total = len(stream)
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[total // 3, 2 * total // 3],
        prebuilt=stream, meta=meta)
    # Truncate the final volume: EOCD/central directory gone.  The manifest
    # length is adjusted to the truncated size so request validation passes
    # and the damaged-directory path is what actually answers.
    zb.truncate_volume(vol_dir, names[-1], 12)
    damaged_sizes = list(sizes)
    damaged_sizes[-1] = 12
    last, unknown, _ = _scramble(vol_dir, names, sizes)

    resp = c.post(VERIFY_PATH, json={
        "last_volume": last, "unknown_volumes": unknown,
        "original_sizes": damaged_sizes})
    assert resp.status_code == 422
    assert resp.json()["error"] == "central_directory_damaged"


def test_marker_split_archive_member_spans_disks(client):
    # Real Info-ZIP-style layout: continuation disks start with PK\x07\x08 and
    # the single member body spans all of them.
    c, vol_dir = client
    tiff = make_tiff(5, 200_000)
    stream, meta = zb.build_stream({"big.tif": tiff})
    total = len(stream)
    names, sizes = zb.write_marker_split_archive(
        vol_dir, {"big.tif": tiff},
        cut_points=[total // 4, total // 2, 3 * total // 4])
    # The two middle disks must physically carry the spanning marker.
    for name in names[1:-1]:
        with open(os.path.join(vol_dir, name), "rb") as fh:
            assert fh.read(4) == zb.SPAN_SIG

    last, unknown, original_sizes = _scramble(vol_dir, names, sizes)
    resp = c.post(VERIFY_PATH, json={
        "last_volume": last, "unknown_volumes": unknown,
        "original_sizes": original_sizes})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["result"] == "unique"
    # Suggested targets follow the original standard split naming.
    assert [s["target_name"] for s in body["rename_suggestion"]] == names
    # And the recovered ordering uses every scrambled filename exactly once.
    assert sorted(body["unique_order"]) == sorted([last] + unknown)


def test_marker_archive_wrong_order_rejected(client):
    # Exhaustive permutation search means a wrong *submission* order still
    # surfaces the unique correct ordering; so verify at the candidate level
    # that the genuinely wrong permutation itself fails every check.
    c, vol_dir = client
    tiff = make_tiff(6, 150_000)
    stream, meta = zb.build_stream({"big.tif": tiff})
    total = len(stream)
    names, sizes = zb.write_marker_split_archive(
        vol_dir, {"big.tif": tiff},
        cut_points=[total // 3, 2 * total // 3])

    from app import reorder as ro

    entries = ro.parse_last_volume(os.path.join(vol_dir, names[-1]), len(names))
    files = [ro.VolumeFile(i, os.path.join(vol_dir, n), n, sizes[i])
             for i, n in enumerate(names)]
    good = ro.verify_candidate(files, entries, sizes)
    assert good.ok is True

    swapped = [files[1], files[0], files[2]]
    bad = ro.verify_candidate(swapped, entries, sizes)
    assert bad.ok is False and bad.reason
    assert set(bad.failed_volumes) <= set(names)


def test_lfh_name_mismatch_rejected(client):
    c, vol_dir = client
    tiff = make_tiff(7, 8_000)
    stream, meta = zb.build_stream({"a.tif": tiff})
    total = len(stream)
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[total // 3, 2 * total // 3],
        prebuilt=stream, meta=meta)
    # Corrupt the member name inside the local header on the first volume.
    zb.patch_byte(vol_dir, names[0], 30, ord("B"))
    last, unknown, _ = _scramble(vol_dir, names, sizes)
    resp = c.post(VERIFY_PATH, json={
        "last_volume": last, "unknown_volumes": unknown,
        "original_sizes": sizes})
    body = resp.json()
    assert body["result"] == "no_solution"
    assert any("成员名" in item["reason"]
               for item in body["failure_summary"])


def test_non_deflate_member_rejected(client):
    c, vol_dir = client
    payload = b"II\x2a\x00" + b"stored-content" * 64
    stream, meta = zb.build_stream({"a.tif": payload}, method=0)
    total = len(stream)
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[total // 3, 2 * total // 3],
        prebuilt=stream, meta=meta)
    last, unknown, _ = _scramble(vol_dir, names, sizes)
    resp = c.post(VERIFY_PATH, json={
        "last_volume": last, "unknown_volumes": unknown,
        "original_sizes": sizes})
    assert resp.status_code == 200
    body = resp.json()
    assert body["result"] == "no_solution"
    assert any("Deflate" in item["reason"]
               for item in body["failure_summary"])


def test_data_descriptor_member_uses_central_directory_sizes(client):
    # GPBF bit 3: the local header carries zero CRC/sizes and a data
    # descriptor follows the body.  Verification must fall back to the central
    # directory's authoritative sizes and still decode/CRC the whole member.
    c, vol_dir = client
    tiff = make_tiff(20, 90_000)
    stream, meta = zb.build_stream(
        {"dd.tif": tiff}, data_descriptor=True)
    total = len(stream)
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[total // 3, 2 * total // 3],
        prebuilt=stream, meta=meta)
    last, unknown, original_sizes = _scramble(vol_dir, names, sizes)
    resp = c.post(VERIFY_PATH, json={
        "last_volume": last, "unknown_volumes": unknown,
        "original_sizes": original_sizes})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["result"] == "unique"
    assert body["members_verified"] == 1


def test_lfh_physically_after_spanning_marker(client):
    # Real Info-ZIP layout where a member's local header is the first content
    # of a continuation disk: disk 1 physically starts PK\\x07\\x08 and the LFH
    # sits at physical offset 4 (the CD offset includes the marker bytes).
    c, vol_dir = client
    files = {"a.txt": b"AAA" * 30,
             "b.tif": bytes((i * 7) % 256 for i in range(120_000))}
    stream, meta = zb.build_stream(files)
    cut1 = meta[1]["lfh_start"]          # disk 1 begins exactly at LFH #2
    names, sizes = zb.write_marker_split_archive(
        vol_dir, files, cut_points=[cut1, len(stream) // 2])
    with open(os.path.join(vol_dir, names[1]), "rb") as fh:
        head = fh.read(8)
    assert head[:4] == zb.SPAN_SIG and head[4:8] == zb.LFH_SIG

    last, unknown, original_sizes = _scramble(vol_dir, names, sizes)
    resp = c.post(VERIFY_PATH, json={
        "last_volume": last, "unknown_volumes": unknown,
        "original_sizes": original_sizes})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["result"] == "unique"
    assert body["members_verified"] == 2


def test_local_header_straddles_volume_boundary(client):
    # A long member name pushes the LFH name area across a cut so the header
    # itself spans two volumes; header reads must follow the stream boundary.
    c, vol_dir = client
    long_name = "scene_" + "z" * 70 + ".tif"
    stream, meta = zb.build_stream({long_name: make_tiff(30, 50_000)})
    cut = 40  # inside the 30 + 79-byte LFH, so it straddles disk 0/1
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[cut, len(stream) // 2],
        prebuilt=stream, meta=meta)
    last, unknown, original_sizes = _scramble(vol_dir, names, sizes)
    resp = c.post(VERIFY_PATH, json={
        "last_volume": last, "unknown_volumes": unknown,
        "original_sizes": original_sizes})
    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "unique"


def test_request_validation_errors(client):
    c, vol_dir = client
    tiff = make_tiff(8, 1_024)
    names, sizes = zb.write_split_archive(
        vol_dir, {"a.tif": tiff}, cut_fracs=[0.33, 0.66])
    last, unknown, _ = _scramble(vol_dir, names, sizes)

    base = {"last_volume": last, "unknown_volumes": unknown,
            "original_sizes": sizes}

    # Too few unknown volumes.
    r = c.post(VERIFY_PATH, json={**base, "unknown_volumes": unknown[:1]})
    assert r.status_code in (400, 422)

    # Size list length mismatch.
    r = c.post(VERIFY_PATH, json={**base, "original_sizes": sizes[:-1]})
    assert r.status_code == 400 and r.json()["error"] == "bad_request"

    # Path traversal in a filename.
    r = c.post(VERIFY_PATH, json={**base,
                                  "unknown_volumes": ["../x"] + unknown[1:]})
    assert r.status_code == 400

    # Duplicate filenames.
    r = c.post(VERIFY_PATH, json={
        **base, "unknown_volumes": [unknown[0], unknown[0], unknown[1]]})
    assert r.status_code == 400

    # Missing file on disk.
    r = c.post(VERIFY_PATH, json={
        **base, "unknown_volumes": ["ghost.bin"] + unknown[1:]})
    assert r.status_code == 400

    # Non-positive manifest length.
    r = c.post(VERIFY_PATH, json={**base,
                                  "original_sizes": [0] + sizes[1:]})
    assert r.status_code == 400


def test_verification_never_writes_source_files(client):
    c, vol_dir = client
    tiff = make_tiff(9, 60_000)
    names, sizes = zb.write_split_archive(
        vol_dir, {"a.tif": tiff}, cut_fracs=[0.33, 0.66])
    last, unknown, _ = _scramble(vol_dir, names, sizes)
    present = {n: (os.path.getsize(os.path.join(vol_dir, n)),
                   os.stat(os.path.join(vol_dir, n)).st_mtime_ns)
               for n in [last] + unknown}

    resp = c.post(VERIFY_PATH, json={
        "last_volume": last, "unknown_volumes": unknown,
        "original_sizes": sizes})
    assert resp.status_code == 200

    after = {n: (os.path.getsize(os.path.join(vol_dir, n)),
                 os.stat(os.path.join(vol_dir, n)).st_mtime_ns)
             for n in present}
    assert after == present
    # No unexpected files appeared in the read-only directory.
    assert set(os.listdir(vol_dir)) == set(present)


def _measure_peak_in_subprocess(size: int) -> int:
    helper = os.path.join(os.path.dirname(__file__), "_reorder_mem_helper.py")
    out = subprocess.run(
        [sys.executable, "-I", helper, str(size)],
        capture_output=True, text=True, check=True)
    return json.loads(out.stdout)["peak"]


def test_peak_memory_does_not_grow_with_volume_size(client):
    peak_small = _measure_peak_in_subprocess(256 * 1024)
    peak_big = _measure_peak_in_subprocess(8 * 1024 * 1024)
    assert peak_big < peak_small + 1024 * 1024, (peak_small, peak_big)


def test_five_unknown_volumes_supported(client):
    c, vol_dir = client
    tiff = make_tiff(11, 300_000)
    stream, meta = zb.build_stream({"a.tif": tiff, "b.tif": make_tiff(12, 9_000)})
    total = len(stream)
    cuts = [total * i // 6 for i in range(1, 6)]
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=cuts, prebuilt=stream, meta=meta)
    assert len(names) == 6  # 5 unknown + 1 last
    last, unknown, original_sizes = _scramble(vol_dir, names, sizes)
    assert len(unknown) == 5
    resp = c.post(VERIFY_PATH, json={
        "last_volume": last, "unknown_volumes": unknown,
        "original_sizes": original_sizes})
    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "unique"
