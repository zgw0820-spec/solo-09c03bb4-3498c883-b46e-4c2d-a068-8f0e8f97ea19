"""End-to-end API behaviour against hand-built split ZIP volumes."""

from __future__ import annotations

import os
import sys
import tracemalloc
import zlib

from tests import zip_builder as zb


def make_tiff(seed: int, size: int) -> bytes:
    # Deterministic, incompressible payload with a TIFF-like header.
    state = zlib.crc32(str(seed).encode())
    buf = bytearray(b"II\x2a\x00")
    while len(buf) < size:
        state = zlib.crc32(state.to_bytes(4, "little"))
        buf += state.to_bytes(4, "little")
    return bytes(buf[:size])


def test_full_archive_plan_verified_and_download(client):
    c, vol_dir = client
    tiff = make_tiff(1, 4096)
    names, sizes = zb.write_split_archive(
        vol_dir, {"map_a.tif": tiff, "note.txt": b"hello"},
        cut_fracs=[0.5])
    resp = c.post("/api/plan", json={
        "selected": ["map_a.tif"], "original_sizes": sizes})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [v["volume"] for v in body["volumes"]] == names
    assert all(v["need"] == 0 for v in body["volumes"])
    img = body["images"][0]
    assert img["status"] == "verified" and img["verified"] is True

    dl = c.post("/api/download", json={
        "name": "map_a.tif", "original_sizes": sizes})
    assert dl.status_code == 200
    assert dl.headers["content-type"] == "image/tiff"
    assert len(dl.headers["x-crc32"]) == 8
    assert dl.content == tiff
    assert int(dl.headers["content-length"]) == len(tiff)


def test_partial_volumes_merge_needs_and_header_pending(client):
    c, vol_dir = client
    tiff1 = make_tiff(2, 60000)
    tiff2 = make_tiff(3, 60000)
    stream, meta = zb.build_stream({"a.tif": tiff1, "b.tif": tiff2})
    total = len(stream)
    # Three volumes; truncate only the middle one so the CD/EOCD in the last
    # volume stay intact and every request remains actionable.
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[total // 3, 2 * total // 3],
        prebuilt=stream, meta=meta)
    zb.truncate_volume(vol_dir, names[0], 20)
    mid_have = sizes[1] // 2
    zb.truncate_volume(vol_dir, names[1], mid_have)

    resp = c.post("/api/plan", json={
        "selected": ["a.tif", "b.tif"], "original_sizes": sizes})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total_need"] > 0
    needs = {v["volume"]: v["need"] for v in body["volumes"]}
    # Volume 1 stopped after 20 bytes; the next needed byte lives there.
    assert needs[names[0]] > 0
    assert needs[names[1]] == sizes[1] - mid_have
    assert needs[names[2]] == 0

    for img in body["images"]:
        if img["status"] == "header_pending":
            assert img["minimum_resume"], "头部未齐时必须给出最少续传量"
        else:
            assert img["status"] in ("incomplete", "verify_failed",
                                     "complete_unverified", "verified")


def test_header_straddle_gives_minimum_resume(client):
    c, vol_dir = client
    # Long member name so the LFH fixed area ends right around the cut.
    long_name = "x" * 60 + ".tif"
    tiff = make_tiff(4, 2000)
    stream, meta = zb.build_stream({long_name: tiff})
    # Cut at global offset 35; then only 25 bytes of volume 1 are received,
    # so the fixed 30-byte LFH itself is incomplete and the body range cannot
    # be determined yet.
    cut = 35
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[cut], prebuilt=stream, meta=meta)
    have = 25
    zb.truncate_volume(vol_dir, names[0], have)
    # Keep the last volume complete: its central directory + EOCD must stay
    # readable so the service can locate the member; only volume 1 is short.
    resp = c.post("/api/plan", json={
        "selected": [long_name], "original_sizes": sizes})
    assert resp.status_code == 200, resp.text
    img = resp.json()["images"][0]
    assert img["status"] == "header_pending"
    # Only the bytes still missing from the 30-byte fixed header are asked for.
    expected = 30 - have
    assert img["minimum_resume"] == {names[0]: expected}
    assert img["total_need"] == expected
    assert expected < sizes[0] - have


def test_header_name_area_straddle_after_fixed_header(client):
    # Fixed 30-byte LFH is fully on volume 1, but the long name/extra area
    # straddles the cut and volume 1 stops mid-name: body range is unknown.
    c, vol_dir = client
    long_name = "y" * 80 + ".tif"
    stream, meta = zb.build_stream({long_name: make_tiff(31, 5000)})
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[60], prebuilt=stream, meta=meta)
    zb.truncate_volume(vol_dir, names[0], 40)

    resp = c.post("/api/plan", json={
        "selected": [long_name], "original_sizes": sizes})
    assert resp.status_code == 200, resp.text
    img = resp.json()["images"][0]
    assert img["status"] == "header_pending"
    # Need exactly the 20 missing name-area bytes on volume 1, no more.
    assert img["minimum_resume"] == {names[0]: 20}
    assert img["total_need"] == 20


def test_central_directory_damaged_rejected(client):
    c, vol_dir = client
    tiff = make_tiff(5, 1024)
    names, sizes = zb.write_split_archive(
        vol_dir, {"a.tif": tiff}, cut_fracs=[0.4])
    # Chop the tail off the final volume: EOCD/central directory missing.
    zb.truncate_volume(vol_dir, names[1], 10)

    resp = c.post("/api/plan", json={
        "selected": ["a.tif"], "original_sizes": sizes})
    assert resp.status_code == 422
    assert resp.json()["error"] == "central_directory_damaged"

    dl = c.post("/api/download", json={
        "name": "a.tif", "original_sizes": sizes})
    assert dl.status_code == 422


def test_corrupt_body_fails_verification_and_lists_volumes(client):
    c, vol_dir = client
    tiff = make_tiff(6, 3000)
    names, sizes = zb.write_split_archive(
        vol_dir, {"a.tif": tiff}, cut_fracs=[0.5])
    # Flip a byte inside the deflate stream on volume 1 (after the LFH).
    zb.patch_byte(vol_dir, names[0], sizes[0] // 2, 0x00)

    resp = c.post("/api/plan", json={
        "selected": ["a.tif"], "original_sizes": sizes})
    body = resp.json()
    img = body["images"][0]
    assert img["status"] == "verify_failed"
    assert img["verified"] is False
    assert names[0] in img["failed_volumes"]
    assert "CRC" in img["error"] or "Deflate" in img["error"]

    dl = c.post("/api/download", json={
        "name": "a.tif", "original_sizes": sizes})
    assert dl.status_code == 409
    assert "校验失败" in dl.json()["message"]


def test_download_blocked_while_incomplete(client):
    c, vol_dir = client
    tiff = make_tiff(7, 30000)
    stream, meta = zb.build_stream({"a.tif": tiff})
    total = len(stream)
    # Three volumes; truncate only the middle one so the CD/EOCD in the last
    # volume remain intact and the request is actionable (409), not 422.
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[total // 3, 2 * total // 3],
        prebuilt=stream, meta=meta)
    zb.truncate_volume(vol_dir, names[1], sizes[1] // 2)

    dl = c.post("/api/download", json={
        "name": "a.tif", "original_sizes": sizes})
    assert dl.status_code == 409
    assert dl.json()["error"] == "not_downloadable"


def test_not_found_member(client):
    c, vol_dir = client
    tiff = make_tiff(8, 512)
    names, sizes = zb.write_split_archive(
        vol_dir, {"a.tif": tiff}, cut_fracs=[0.5])
    resp = c.post("/api/plan", json={
        "selected": ["ghost.tif"], "original_sizes": sizes})
    img = resp.json()["images"][0]
    assert img["status"] == "not_found"


def test_members_endpoint_and_eocd_comment(client):
    c, vol_dir = client
    tiff = make_tiff(9, 1024)
    names, sizes = zb.write_split_archive(
        vol_dir, {"a.tif": tiff}, cut_fracs=[0.5],
        eocd_comment=b"manifest-2026")
    resp = c.post("/api/members", json={"original_sizes": sizes})
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["count"] == 1
    assert payload["members"][0]["name"] == "a.tif"
    assert len(payload["members"][0]["crc32"]) == 8


def test_size_count_mismatch_rejected(client):
    c, vol_dir = client
    tiff = make_tiff(10, 512)
    names, sizes = zb.write_split_archive(
        vol_dir, {"a.tif": tiff}, cut_fracs=[0.5])
    resp = c.post("/api/plan", json={
        "selected": ["a.tif"], "original_sizes": sizes + [999]})
    assert resp.status_code in (400, 422)


def _measure_peak_in_subprocess(size: int) -> int:
    """Run a plan+verify in a fresh interpreter and print its tracemalloc peak."""
    import json
    import subprocess
    helper = os.path.join(os.path.dirname(__file__), "_mem_helper.py")
    env = dict(os.environ)
    out = subprocess.run(
        [sys.executable, "-I", helper, str(size)],
        capture_output=True, text=True, check=True, env=env,
    )
    return json.loads(out.stdout)["peak"]


def test_peak_memory_does_not_grow_with_image_size(client):
    # The HTTP client fixture is not used here; each size is measured in its
    # own clean process so allocator warm-up cannot skew the comparison.
    peak_small = _measure_peak_in_subprocess(256 * 1024)
    peak_big = _measure_peak_in_subprocess(8 * 1024 * 1024)

    # 32x more data must not materially raise Python-level peak memory.
    assert peak_big < peak_small + 1024 * 1024, (peak_small, peak_big)


def test_extract_streaming_constant_memory_and_crc():
    import json
    import subprocess
    helper = os.path.join(os.path.dirname(__file__), "_extract_helper.py")
    peaks = {}
    for size in (256 * 1024, 8 * 1024 * 1024):
        out = subprocess.run(
            [sys.executable, "-I", helper, str(size)],
            capture_output=True, text=True, check=True)
        payload = json.loads(out.stdout)
        assert payload["written"] == size
        peaks[size] = payload["peak"]
    # Extraction across three volumes stays flat as the image grows 32x.
    assert peaks[8 * 1024 * 1024] < peaks[256 * 1024] + 1024 * 1024


def test_resume_then_verify_path(client):
    c, vol_dir = client
    tiff = make_tiff(13, 40960)
    stream, meta = zb.build_stream({"a.tif": tiff})
    total = len(stream)
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[total // 3, 2 * total // 3],
        prebuilt=stream, meta=meta)
    have = sizes[1] // 3
    zb.truncate_volume(vol_dir, names[1], have)

    plan = c.post("/api/plan", json={
        "selected": ["a.tif"], "original_sizes": sizes}).json()
    assert plan["total_need"] > 0

    # Simulate station resuming the remaining bytes of the middle volume.
    src_dir = os.path.join(os.path.dirname(vol_dir), "full_copy")
    os.makedirs(src_dir)
    zb.write_split_archive(
        src_dir, {}, cut_points=[total // 3, 2 * total // 3],
        prebuilt=bytearray(stream), meta=list(meta))
    with open(os.path.join(src_dir, names[1]), "rb") as fh:
        full_mid = fh.read()
    with open(os.path.join(vol_dir, names[1]), "ab") as fh:
        fh.write(full_mid[have:])

    resp = c.post("/api/plan", json={
        "selected": ["a.tif"], "original_sizes": sizes})
    img = resp.json()["images"][0]
    assert img["status"] == "verified"

    dl = c.post("/api/download", json={
        "name": "a.tif", "original_sizes": sizes})
    assert dl.content == tiff


def test_non_deflate_member_rejected(client):
    c, vol_dir = client
    payload = b"II\x2a\x00" + b"stored-content" * 8
    names, sizes = zb.write_split_archive(
        vol_dir, {"a.tif": payload}, cut_fracs=[0.5], method=0)
    resp = c.post("/api/plan", json={
        "selected": ["a.tif"], "original_sizes": sizes})
    img = resp.json()["images"][0]
    assert img["status"] == "header_corrupt"
    assert "Deflate" in img["error"]


def test_three_volume_split_member_spans_boundaries(client):
    c, vol_dir = client
    tiff = make_tiff(14, 20000)
    stream, meta = zb.build_stream({"big.tif": tiff})
    total = len(stream)
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[total // 3, 2 * total // 3],
        prebuilt=stream, meta=meta)
    # Middle volume only half received; third untouched-ish but EOCD needed,
    # so instead fully receive everything except a gap in the middle volume.
    zb.truncate_volume(vol_dir, names[1], sizes[1] // 2)
    # The central directory sits in the last volume, keep it intact.
    resp = c.post("/api/plan", json={
        "selected": ["big.tif"], "original_sizes": sizes})
    body = resp.json()
    img = body["images"][0]
    assert img["status"] == "incomplete"
    needs = {v["volume"]: v["need"] for v in body["volumes"]}
    assert needs[names[1]] == sizes[1] - sizes[1] // 2
    assert needs[names[0]] == 0 and needs[names[2]] == 0


def test_download_member_spanning_three_volumes(client):
    c, vol_dir = client
    tiff = make_tiff(21, 120000)
    stream, meta = zb.build_stream({"big.tif": tiff})
    total = len(stream)
    names, sizes = zb.write_split_archive(
        vol_dir, {}, cut_points=[total // 3, 2 * total // 3],
        prebuilt=stream, meta=meta)
    dl = c.post("/api/download", json={
        "name": "big.tif", "original_sizes": sizes})
    assert dl.status_code == 200, dl.text
    assert dl.content == tiff
    assert dl.headers["content-type"] == "image/tiff"


def test_verify_false_skips_crc_but_reports_complete(client):
    c, vol_dir = client
    tiff = make_tiff(22, 4096)
    names, sizes = zb.write_split_archive(
        vol_dir, {"a.tif": tiff}, cut_fracs=[0.5])
    resp = c.post("/api/plan", json={
        "selected": ["a.tif"], "original_sizes": sizes, "verify": False})
    img = resp.json()["images"][0]
    assert img["status"] == "complete_unverified"
    assert img["verified"] is False
    # Download always verifies, regardless of the plan flag.
    dl = c.post("/api/download", json={
        "name": "a.tif", "original_sizes": sizes})
    assert dl.status_code == 200 and dl.content == tiff


def test_healthz(client):
    c, _ = client
    assert c.get("/healthz").json()["status"] == "ok"
