"""Orchestration: request validation, plan merging and verified downloads."""

from __future__ import annotations

import os
import urllib.parse
from dataclasses import asdict

from . import archive as az
from .errors import ArchiveError, CentralDirectoryError, FormatError


def _check_name_safe(name: str) -> None:
    # Archive members are addressed by name only; never let a name escape
    # into filesystem paths.
    if not name or name.startswith(("/", "\\")) or ".." in name.replace("\\", "/").split("/"):
        raise ArchiveError(f"非法成员名: {name!r}")


def open_archive(volume_dir: str, original_sizes: list[int]) -> az.SplitArchive:
    volumes = az.discover_volumes(volume_dir, original_sizes)
    ar = az.SplitArchive(volumes)
    return ar


def _entry_by_name(entries: list[az.CentralEntry], name: str) -> az.CentralEntry | None:
    for e in entries:
        if e.name == name or e.name.rstrip("/") == name:
            return e
    return None


def _serialize_plan(ar: az.SplitArchive, plan: az.MemberPlan) -> dict:
    data = {
        "name": plan.name,
        "status": plan.status,
        "verified": plan.verified,
        "total_need": plan.total_need,
        "needs": (
            {ar.volumes[i].name: n for i, n in plan.needs.items()}
            if plan.needs else {}
        ),
        "minimum_resume": (
            {ar.volumes[i].name: n for i, n in plan.minimum_resume.items()}
            if plan.minimum_resume else None
        ),
        "failed_volumes": plan.failed_volumes,
        "error": plan.error,
    }
    if plan.status == "complete_unverified" or plan.verified:
        data["body"] = {
            "compression": "deflate" if plan.method == 8 else plan.method,
            "crc32": f"{plan.crc32:08x}" if plan.crc32 is not None else None,
            "uncompressed_size": plan.uncomp_size,
            "global_offset": plan.body_global_off,
            "global_end": plan.body_end,
        }
    return data


def build_plan(ar: az.SplitArchive, selected: list[str],
               verify: bool = True) -> dict:
    if not selected:
        raise ArchiveError("selected 图片名列表不能为空")
    for name in selected:
        _check_name_safe(name)
    if len(set(selected)) != len(selected):
        raise ArchiveError("selected 中存在重复图名")

    entries = ar.load_central_directory()  # raises CentralDirectoryError on damage
    by_name = {e.name: e for e in entries}

    images: list[dict] = []
    # Merged per-volume demand across every selected image.
    merged: dict[int, int] = {}

    for name in selected:
        entry = _entry_by_name(entries, name)
        if entry is None:
            images.append({
                "name": name,
                "status": "not_found",
                "verified": False,
                "total_need": 0,
                "needs": {},
                "minimum_resume": None,
                "failed_volumes": None,
                "error": "中央目录中不存在该成员",
            })
            continue

        plan = az.analyze_member(ar, entry)

        if verify and plan.status == "complete_unverified":
            result = az.verify_member(ar, plan)
            if result.ok:
                plan.status = "verified"
                plan.verified = True
            else:
                plan.status = "verify_failed"
                plan.verified = False
                plan.error = result.error
                plan.failed_volumes = result.failed_volumes

        if plan.needs:
            for idx, need in plan.needs.items():
                merged[idx] = max(merged.get(idx, 0), need)

        images.append(_serialize_plan(ar, plan))

    volumes_out = []
    for i, vol in enumerate(ar.volumes):
        volumes_out.append({
            "volume": vol.name,
            "index": i,
            "original_size": vol.orig_size,
            "received_size": vol.cur_size,
            "need": merged.get(i, 0),
        })

    return {
        "volumes": volumes_out,
        "total_need": sum(merged.values()),
        "images": images,
        "selected": selected,
    }


def list_members(ar: az.SplitArchive) -> dict:
    entries = ar.load_central_directory()
    return {
        "count": len(entries),
        "members": [
            {
                "name": e.name,
                "compression": "deflate" if e.method == 8 else e.method,
                "compressed_size": e.comp_size,
                "uncompressed_size": e.uncomp_size,
                "crc32": f"{e.crc:08x}",
                "start_disk": e.start_disk,
            }
            for e in entries
        ],
    }


def prepare_download(ar: az.SplitArchive, name: str):
    """Return (plan, verified result, output byte count) for a ready image."""
    _check_name_safe(name)
    entries = ar.load_central_directory()
    entry = _entry_by_name(entries, name)
    if entry is None:
        raise ArchiveError(f"中央目录中不存在成员 {name!r}")
    plan = az.analyze_member(ar, entry)
    if plan.status not in ("complete_unverified", "verified"):
        raise ArchiveError(
            f"成员 {name!r} 当前状态为 {plan.status}，未收齐或头部不可用，拒绝下载"
        )
    result = az.verify_member(ar, plan)
    if not result.ok:
        plan.status = "verify_failed"
        raise ArchiveError(
            f"校验失败，拒绝下载: {result.error}；涉及卷: "
            f"{','.join(result.failed_volumes or [])}"
        )
    plan.status = "verified"
    plan.verified = True
    return plan, result


def content_disposition(filename: str) -> str:
    quoted = urllib.parse.quote(filename, safe="")
    fallback = urllib.parse.quote(os.path.basename(filename), safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quoted}"
