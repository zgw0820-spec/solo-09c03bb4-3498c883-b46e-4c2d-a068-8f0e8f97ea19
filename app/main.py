"""HTTP API: split-ZIP resume planning, volume-order verification, TIFF download."""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import List

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import archive as az
from .errors import ArchiveError, CentralDirectoryError, FormatError, ReorderError
from .reorder import check_volume_order
from .service import (
    build_plan,
    content_disposition,
    list_members,
    open_archive,
    prepare_download,
)

VOLUME_DIR = os.environ.get("VOLUME_DIR", "/data/volumes")


class ReorderRequest(BaseModel):
    last_volume: str = Field(..., description="仍可辨认的末卷文件名（含中央目录，.zip）")
    unknown_volumes: List[str] = Field(
        ..., min_length=2, max_length=5,
        description="2~5 个待辨认卷的文件名（不含末卷，不得重复）",
    )
    original_sizes: List[int] = Field(
        ...,
        description="交接单按原顺序(.z01..zNN,.zip)登记的各卷卷长，条数须等于卷文件数",
    )
    volume_subdir: str | None = Field(
        None, description="挂载目录下存放本套分卷的子目录名(可选)"
    )


class PlanRequest(BaseModel):
    selected: List[str] = Field(..., description="急用的图名(中央目录成员名)")
    original_sizes: List[int] = Field(
        ..., description="交接单上各卷原长，按 .z01..zNN,.zip 顺序排列"
    )
    verify: bool = True
    volume_subdir: str | None = Field(
        None, description="挂载目录下存放本套分卷的子目录名(可选)"
    )


class DownloadRequest(BaseModel):
    name: str
    original_sizes: List[int]
    volume_subdir: str | None = None


class MembersRequest(BaseModel):
    original_sizes: List[int]
    volume_subdir: str | None = None


@contextmanager
def archive_scope(original_sizes: list[int], subdir: str | None = None):
    target = VOLUME_DIR
    if subdir:
        # Only allow a single safe path component; never escape the mount.
        if "/" in subdir or "\\" in subdir or subdir in (".", ".."):
            raise ArchiveError(f"非法 volume_subdir: {subdir!r}")
        target = os.path.join(VOLUME_DIR, subdir)
    ar = None
    try:
        ar = open_archive(target, original_sizes)
        yield ar
    finally:
        if ar is not None:
            ar.close()


def _error(status: int, code: str, message: str, extra: dict | None = None):
    payload = {"error": code, "message": message}
    if extra:
        payload.update(extra)
    return JSONResponse(status_code=status, content=payload)


def create_app() -> FastAPI:
    app = FastAPI(
        title="分卷 ZIP 续传测算与卷序核对服务",
        description=(
            "读取只读挂载的 32 位分卷 ZIP（Deflate 成员）：按所选 TIFF "
            "计算每卷最少续传字节、CRC/长度校验通过后提供下载，并对改名后"
            "失去编号的待辨认卷做卷序核对与更名建议。"
        ),
        version="1.1.0",
    )

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "volume_dir": VOLUME_DIR}

    @app.post("/api/volume-order/verify")
    def api_volume_order(req: ReorderRequest):
        target = VOLUME_DIR
        if req.volume_subdir:
            if "/" in req.volume_subdir or "\\" in req.volume_subdir \
                    or req.volume_subdir in (".", ".."):
                return _error(400, "bad_request",
                              f"非法 volume_subdir: {req.volume_subdir!r}")
            target = os.path.join(VOLUME_DIR, req.volume_subdir)
        try:
            return check_volume_order(
                target, req.last_volume, req.unknown_volumes,
                list(req.original_sizes),
            )
        except CentralDirectoryError as exc:
            return _error(422, "central_directory_damaged", str(exc))
        except FormatError as exc:
            return _error(422, "unsupported_format", str(exc))
        except ReorderError as exc:
            return _error(400, "bad_request", str(exc))

    @app.post("/api/members")
    def api_members(req: MembersRequest):
        try:
            with archive_scope(req.original_sizes, req.volume_subdir) as ar:
                return list_members(ar)
        except CentralDirectoryError as exc:
            return _error(422, "central_directory_damaged", str(exc))
        except FormatError as exc:
            return _error(422, "unsupported_format", str(exc))
        except ArchiveError as exc:
            return _error(400, "bad_request", str(exc))

    @app.post("/api/plan")
    def api_plan(req: PlanRequest):
        try:
            with archive_scope(req.original_sizes, req.volume_subdir) as ar:
                return build_plan(ar, req.selected, verify=req.verify)
        except CentralDirectoryError as exc:
            return _error(422, "central_directory_damaged", str(exc))
        except FormatError as exc:
            return _error(422, "unsupported_format", str(exc))
        except ArchiveError as exc:
            return _error(400, "bad_request", str(exc))

    @app.post("/api/download")
    def api_download(req: DownloadRequest):
        try:
            target = VOLUME_DIR
            if req.volume_subdir:
                if "/" in req.volume_subdir or "\\" in req.volume_subdir \
                        or req.volume_subdir in (".", ".."):
                    raise ArchiveError(f"非法 volume_subdir: {req.volume_subdir!r}")
                target = os.path.join(VOLUME_DIR, req.volume_subdir)
            ar = open_archive(target, req.original_sizes)
        except CentralDirectoryError as exc:
            return _error(422, "central_directory_damaged", str(exc))
        except FormatError as exc:
            return _error(422, "unsupported_format", str(exc))
        except ArchiveError as exc:
            return _error(400, "bad_request", str(exc))

        try:
            plan, result = prepare_download(ar, req.name)
        except CentralDirectoryError as exc:
            ar.close()
            return _error(422, "central_directory_damaged", str(exc))
        except ArchiveError as exc:
            ar.close()
            return _error(409, "not_downloadable", str(exc))

        def generate():
            try:
                yield from az.extract_member(ar, plan)
            finally:
                ar.close()

        media_type = "image/tiff"
        return StreamingResponse(
            generate(),
            media_type=media_type,
            headers={
                "Content-Length": str(result.uncomp_size),
                "Content-Disposition": content_disposition(req.name),
                "X-CRC32": f"{result.crc32:08x}",
            },
        )

    return app


app = create_app()
