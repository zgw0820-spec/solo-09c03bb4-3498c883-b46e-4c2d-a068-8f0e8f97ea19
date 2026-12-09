"""Streaming access to partially received 32-bit split ZIP volumes.

A split ZIP is just an ordinary 32-bit ZIP whose byte stream is cut into
fixed-or-variable sized pieces (``.z01`` ... ``.zNN`` plus a final ``.zip``
volume).  Field stations resume every volume independently, so each file on
disk may be shorter than its original length.  This module presents the
concatenation of the *planned* volumes as one addressable byte stream and
maps every global offset back to ``(volume index, offset inside volume)``.

Only the bytes already on disk are ever read.  Nothing here buffers a member
body: callers consume the stream in fixed-size chunks so peak memory is
independent of image size.
"""

from __future__ import annotations

import bisect
import os
import re
import struct
from dataclasses import dataclass

from .errors import CentralDirectoryError, FormatError

# ZIP signatures ------------------------------------------------------------
LFH_SIG = b"PK\x03\x04"
CDH_SIG = b"PK\x01\x02"
EOCD_SIG = b"PK\x05\x06"
ZIP64_EOCD_LOC_SIG = b"PK\x06\x07"

UINT32_MAX = 0xFFFFFFFF
MAX_EOCD_COMMENT = 0xFFFF
MAX_EOCD_SCAN = 22 + MAX_EOCD_COMMENT
COMPRESSION_DEFLATE = 8
GPBF_DATA_DESCRIPTOR = 0x08
GPBF_UTF8 = 0x0800

_VOL_SUFFIX = re.compile(r"^z(\d+)$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Volume discovery
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Volume:
    index: int          # 0-based, global stream position = sum(orig[:i]) + off
    path: str
    name: str
    orig_size: int
    cur_size: int


def discover_volumes(volume_dir: str, original_sizes: list[int]) -> list[Volume]:
    """Pair the files in *volume_dir* with the original lengths on the manifest.

    Accepted layouts: ``a.z01`` ... ``a.zNN`` + ``a.zip`` (any shared stem),
    or plain ``.z01/.z02/...`` plus ``.zip``.  If *volume_dir* contains a
    single subdirectory and no volume files, that subdirectory is entered, so
    several independent split sets can coexist under the mount point.
    """
    if not original_sizes or any(s < 0 for s in original_sizes):
        raise CentralDirectoryError("交接单上的各卷原长不能为空或为负数")

    entries = [e for e in os.listdir(volume_dir)
               if os.path.isfile(os.path.join(volume_dir, e))]
    if not entries:
        subs = [e for e in os.listdir(volume_dir)
                if os.path.isdir(os.path.join(volume_dir, e))]
        if len(subs) == 1:
            volume_dir = os.path.join(volume_dir, subs[0])
            entries = [e for e in os.listdir(volume_dir)
                       if os.path.isfile(os.path.join(volume_dir, e))]
        elif len(subs) > 1:
            raise CentralDirectoryError(
                "挂载目录下存在多个子目录且根目录无分卷，无法确定使用哪一套分卷"
            )

    numbered: list[tuple[int, str]] = []
    final: list[str] = []
    for name in entries:
        stem, dot, ext = name.rpartition(".")
        if not dot:
            continue
        m = _VOL_SUFFIX.match(ext)
        if m:
            numbered.append((int(m.group(1)), name))
        elif ext.lower() == "zip":
            final.append(name)

    if len(final) != 1 or not numbered:
        raise CentralDirectoryError(
            "分卷目录中应包含 .z01..zNN 分卷与唯一的末卷 .zip，"
            f"当前发现 {len(numbered)} 个数字分卷、{len(final)} 个末卷"
        )

    numbered.sort()
    seq = [n for n, _ in numbered]
    if seq != list(range(1, len(numbered) + 1)):
        raise CentralDirectoryError(f"数字分卷编号不连续: {seq}")

    ordered_names = [name for _, name in numbered] + final
    if len(ordered_names) != len(original_sizes):
        raise CentralDirectoryError(
            f"分卷文件数 {len(ordered_names)} 与交接单原长条数 {len(original_sizes)} 不一致"
        )

    volumes: list[Volume] = []
    for i, (name, orig) in enumerate(zip(ordered_names, original_sizes)):
        path = os.path.join(volume_dir, name)
        cur = os.path.getsize(path)
        if cur > orig:
            raise CentralDirectoryError(
                f"卷 {name} 已收 {cur} 字节，超过交接单原长 {orig}"
            )
        volumes.append(Volume(i, path, name, orig, cur))
    return volumes


# ---------------------------------------------------------------------------
# Concatenated, partially available read stream
# ---------------------------------------------------------------------------

class SplitArchive:
    """Random/streaming reads over the planned concatenation of volumes."""

    def __init__(self, volumes: list[Volume]):
        self.volumes = volumes
        self.bounds = []
        total = 0
        for v in volumes:
            total += v.orig_size
            self.bounds.append(total)
        self.total_size = total
        self._fds: list[int | None] = [None] * len(volumes)

    def close(self) -> None:
        for i, fd in enumerate(self._fds):
            if fd is not None:
                os.close(fd)
                self._fds[i] = None

    def __enter__(self) -> "SplitArchive":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _fd(self, index: int) -> int:
        fd = self._fds[index]
        if fd is None:
            fd = os.open(self.volumes[index].path, os.O_RDONLY)
            self._fds[index] = fd
        return fd

    def locate(self, global_off: int) -> tuple[int, int]:
        """Map a global stream offset to (volume index, offset in volume)."""
        if global_off < 0 or global_off > self.total_size:
            raise ValueError(f"偏移 {global_off} 超出分卷总长度 {self.total_size}")
        idx = bisect.bisect_right(self.bounds, global_off)
        base = self.bounds[idx - 1] if idx else 0
        return idx, global_off - base

    def first_gap(self, start: int, end: int) -> int | None:
        """First not-yet-received global offset within [start, end).

        A volume that stops before its planned boundary creates a gap even when
        the *next* volume is fully present: byte N of a truncated volume is
        simply not available until that volume resumes.
        """
        if end > self.total_size:
            end = self.total_size
        off = start
        while off < end:
            idx, local = self.locate(off)
            vol = self.volumes[idx]
            seg_end = min(end, self.bounds[idx])
            if local < vol.cur_size:
                # Available up to the received boundary, but no further.
                avail_end = self.bounds[idx] - (vol.orig_size - vol.cur_size)
                if seg_end <= avail_end:
                    off = seg_end
                    continue
                return avail_end
            return off
        return None

    def read_range(self, start: int, size: int) -> bytes:
        """Read up to *size* bytes; a short result ends at the first gap.

        A truncated volume is a normal condition here: the read is clamped to
        the bytes actually present on disk and returns less than requested.
        """
        end = min(start + size, self.total_size)
        gap = self.first_gap(start, end)
        if gap is not None:
            end = gap
        chunks: list[bytes] = []
        off = start
        while off < end:
            idx, local = self.locate(off)
            vol = self.volumes[idx]
            vol_end = min(end, self.bounds[idx])
            # Never read past the bytes this volume has actually received.
            vol_end = min(vol_end, self.bounds[idx] - (vol.orig_size - vol.cur_size))
            take = vol_end - off
            if take <= 0:
                break
            remaining = take
            while remaining:
                got = os.pread(self._fd(idx), remaining, local)
                if not got:
                    break
                chunks.append(got)
                remaining -= len(got)
                local += len(got)
            off += take
        return b"".join(chunks)

    def _read_chunk(self, idx: int, local: int, size: int) -> bytes:
        """Read exactly *size* bytes from one volume, tolerating short preads."""
        parts: list[bytes] = []
        remaining = size
        while remaining:
            got = os.pread(self._fd(idx), remaining, local)
            if not got:
                # Normal truncation: signal via a short result.
                break
            parts.append(got)
            remaining -= len(got)
            local += len(got)
        return b"".join(parts) if len(parts) > 1 else (parts[0] if parts else b"")

    def stream(self, start: int, size: int, chunk_size: int = 65536):
        """Yield fixed-size chunks from the planned range, without buffering.

        Raises ``CentralDirectoryError`` on the first missing byte; callers
        must check :meth:`first_gap` beforehand if partial reads are expected.
        Peak memory stays at a few chunk sizes regardless of member size.
        """
        end = min(start + size, self.total_size)
        off = start
        while off < end:
            idx, local = self.locate(off)
            vol = self.volumes[idx]
            bound = self.bounds[idx]
            take = min(chunk_size, end - off, bound - off)
            if local + take > vol.cur_size:
                raise CentralDirectoryError(
                    f"全局偏移 {off} 起的成员数据在卷 {vol.name} 处尚未收齐"
                )
            data = self._read_chunk(idx, local, take)
            if len(data) != take:
                raise CentralDirectoryError(
                    f"卷 {vol.name} 在偏移 {local} 处短读，分卷可能被截断"
                )
            yield data
            off += take

    # ------------------------------------------------------------------
    # End of central directory + central directory (last volume only)
    # ------------------------------------------------------------------

    def load_central_directory(self) -> list["CentralEntry"]:
        last = self.volumes[-1]
        scan_len = min(MAX_EOCD_SCAN, last.cur_size)
        # Read the tail of the *last* volume in local coordinates.
        tail_start_local = last.cur_size - scan_len
        fd = self._fd(len(self.volumes) - 1)
        tail = os.pread(fd, scan_len, tail_start_local)

        pos = tail.rfind(EOCD_SIG)
        if pos < 0:
            raise CentralDirectoryError(
                "末卷已收部分中找不到 EOCD 记录(PK\\x05\\x06)，中央目录不完整"
            )
        eocd = tail[pos:]
        if len(eocd) < 22:
            raise CentralDirectoryError("EOCD 记录被截断，中央目录不完整")
        (sig, disk_no, cd_disk, disk_entries, total_entries,
         cd_size, cd_off_on_disk, comment_len) = struct.unpack("<IHHHHIIH", eocd[:22])
        if len(eocd) < 22 + comment_len:
            raise CentralDirectoryError("EOCD 注释长度超出已收末卷，中央目录不完整")

        # ZIP64 locator may sit right before the EOCD.
        loc_pos = pos - 20
        if loc_pos >= 0 and tail[loc_pos:loc_pos + 4] == ZIP64_EOCD_LOC_SIG:
            raise FormatError("检测到 ZIP64 分卷，本服务仅支持 32 位分卷 ZIP")
        last_disk = len(self.volumes) - 1
        if (disk_entries == 0xFFFF or total_entries == 0xFFFF
                or cd_size == UINT32_MAX or cd_off_on_disk == UINT32_MAX):
            raise FormatError("EOCD 中出现 32 位饱和值，疑似 ZIP64 档案，本服务不支持")
        if disk_no != last_disk or cd_disk != last_disk:
            raise CentralDirectoryError(
                f"EOCD 位于盘 {disk_no}、中央目录声明在盘 {cd_disk}，"
                f"与分卷数(末盘 {last_disk})不符，中央目录缺损"
            )
        if disk_entries != total_entries:
            raise CentralDirectoryError(
                f"EOCD 声明中央目录跨多盘(本盘 {disk_entries}/共 {total_entries})，"
                "无法仅从末卷取得完整中央目录"
            )

        # Central directory lives in the final volume; the EOCD offset is
        # relative to the start of that volume.
        cd_global = self.bounds[-2] + cd_off_on_disk if len(self.bounds) > 1 else cd_off_on_disk
        cd_end = cd_global + cd_size
        gap = self.first_gap(cd_global, cd_end)
        if gap is not None:
            idx, local = self.locate(gap)
            raise CentralDirectoryError(
                f"中央目录在卷 {self.volumes[idx].name} 偏移 {local} 处缺字节，"
                "末卷未收齐，无法确定成员清单"
            )
        cd_blob = self.read_range(cd_global, cd_size)
        if len(cd_blob) != cd_size:
            raise CentralDirectoryError("中央目录读取不完整")

        entries: list[CentralEntry] = []
        p = 0
        for n in range(total_entries):
            if p + 46 > len(cd_blob) or cd_blob[p:p + 4] != CDH_SIG:
                raise CentralDirectoryError(
                    f"中央目录第 {n + 1} 条记录签名缺失或损坏"
                )
            (_, made_by, version, gpbf, method, mtime, mdate, crc,
             comp_size, uncomp_size, name_len, extra_len, comment_len2,
             start_disk, int_attr, ext_attr, lfh_off) = struct.unpack(
                "<IHHHHHHIIIHHHHHII", cd_blob[p:p + 46])
            name_start = p + 46
            name_end = name_start + name_len
            extra_end = name_end + extra_len
            comment_end = extra_end + comment_len2
            if comment_end > len(cd_blob):
                raise CentralDirectoryError(
                    f"中央目录第 {n + 1} 条记录越界，名称/扩展/注释字段损坏"
                )
            raw_name = cd_blob[name_start:name_end]
            try:
                name = raw_name.decode("utf-8" if gpbf & GPBF_UTF8 else "cp437")
            except UnicodeDecodeError:
                name = raw_name.decode("utf-8", errors="replace")
            for val, label in ((comp_size, "压缩大小"), (uncomp_size, "原始大小"),
                               (lfh_off, "本地头偏移")):
                if val == UINT32_MAX:
                    raise FormatError(f"成员 {name} 的{label}为 32 位饱和值，属 ZIP64 档案")
            entries.append(CentralEntry(
                name=name, method=method, gpbf=gpbf, crc=crc,
                comp_size=comp_size, uncomp_size=uncomp_size,
                start_disk=start_disk, lfh_disk_off=lfh_off,
            ))
            p = comment_end

        if p != cd_size:
            raise CentralDirectoryError(
                f"中央目录解析 {p} 字节与声明长度 {cd_size} 不符，目录已损坏"
            )
        if len(entries) != total_entries:
            raise CentralDirectoryError(
                f"中央目录条目数 {len(entries)} 与 EOCD 声明 {total_entries} 不符"
            )
        return entries


# ---------------------------------------------------------------------------
# Parsed records
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CentralEntry:
    name: str
    method: int
    gpbf: int
    crc: int
    comp_size: int
    uncomp_size: int
    start_disk: int
    lfh_disk_off: int


def lfh_global_offset(ar: SplitArchive, entry: CentralEntry) -> int:
    if entry.start_disk >= len(ar.volumes):
        raise CentralDirectoryError(
            f"成员 {entry.name} 声明起始盘 {entry.start_disk}，超出分卷数"
        )
    base = ar.bounds[entry.start_disk - 1] if entry.start_disk else 0
    return base + entry.lfh_disk_off


@dataclass
class MemberPlan:
    """Everything known about one requested image against current bytes."""

    name: str
    status: str                      # verified | complete_unverified | incomplete
                                     # header_pending | header_corrupt | not_found
    method: int | None = None
    crc32: int | None = None
    uncomp_size: int | None = None
    lfh_global_off: int | None = None
    body_global_off: int | None = None
    body_end: int | None = None
    needs: dict[int, int] | None = None      # volume index -> extra bytes
    total_need: int = 0
    minimum_resume: dict[int, int] | None = None  # header_pending hint
    verified: bool = False
    error: str | None = None
    failed_volumes: list[str] | None = None


def volume_need_for_range(ar: SplitArchive, start: int, end: int) -> dict[int, int]:
    """Extra bytes each volume must receive to make [start, end) available."""
    out: dict[int, int] = {}
    off = start
    while off < end:
        idx, local = ar.locate(off)
        vol = ar.volumes[idx]
        seg_end = min(end, ar.bounds[idx])
        # Translate the segment end to this volume's local coordinate.
        local_end = local + (seg_end - off)
        if local_end > vol.cur_size:
            out[idx] = max(out.get(idx, 0), local_end - vol.cur_size)
        off = seg_end
    return out


def analyze_member(ar: SplitArchive, entry: CentralEntry) -> MemberPlan:
    """Compute resume requirements, streaming, for one central entry."""
    plan = MemberPlan(name=entry.name, status="incomplete")
    lfh_off = lfh_global_offset(ar, entry)
    plan.lfh_global_off = lfh_off

    # Step 1: the fixed 30-byte local file header must be fully present.
    fixed = ar.read_range(lfh_off, 30)
    if len(fixed) < 30:
        fixed_end = min(lfh_off + 30, ar.total_size)
        gap = ar.first_gap(lfh_off, fixed_end)
        # Minimal resumable amount: enough to finish the fixed header on the
        # volume where transmission stopped; name/extra lengths live in it.
        needs = volume_need_for_range(ar, lfh_off, fixed_end)
        idx = next(iter(needs)) if needs else (
            ar.locate(gap if gap is not None else lfh_off + len(fixed))[0])
        plan.status = "header_pending"
        plan.minimum_resume = needs
        plan.needs = needs
        plan.total_need = sum(needs.values())
        plan.error = (
            f"本地文件头固定区(30 字节)未收齐，卡在卷 {ar.volumes[idx].name}；"
            "先按 minimum_resume 续传后才能确定正文范围"
        )
        return plan

    if fixed[:4] != LFH_SIG:
        plan.status = "header_corrupt"
        plan.error = "本地文件头签名不是 PK\\x03\\x04，分卷内容可能损坏"
        plan.failed_volumes = [ar.volumes[entry.start_disk].name]
        return plan

    (sig, ver, gpbf, method, mtime, mdate, lfh_crc, lfh_comp,
     lfh_uncomp, name_len, extra_len) = struct.unpack("<IHHHHHIIIHH", fixed)
    header_total = 30 + name_len + extra_len
    header_end = lfh_off + header_total

    # Step 2: header may straddle a volume boundary; wait for the rest.
    if header_end > ar.total_size:
        plan.status = "header_corrupt"
        plan.error = (
            f"本地头总长度 {header_total} 字节超出分卷总长度，头部字段损坏"
        )
        plan.failed_volumes = [ar.volumes[entry.start_disk].name]
        return plan
    gap = ar.first_gap(lfh_off, header_end)
    if gap is not None:
        needs = volume_need_for_range(ar, lfh_off, header_end)
        idx = next(iter(needs))
        plan.status = "header_pending"
        plan.minimum_resume = needs
        plan.needs = needs
        plan.total_need = sum(needs.values())
        plan.error = (
            f"本地文件头的文件名/扩展区未收齐(共需 {header_total} 字节)，"
            f"卡在卷 {ar.volumes[idx].name}"
        )
        return plan

    if method != COMPRESSION_DEFLATE:
        plan.status = "header_corrupt"
        plan.method = method
        plan.error = f"成员压缩方式为 {method}，本服务仅支持 Deflate(8)"
        plan.failed_volumes = [ar.volumes[entry.start_disk].name]
        return plan

    body_off = header_end
    # Sizes are carried in the local header as required; fall back to the
    # central directory only as a cross-check.
    comp_size = lfh_comp if lfh_comp != 0 or entry.comp_size == 0 else entry.comp_size
    if gpbf & GPBF_DATA_DESCRIPTOR and lfh_comp == 0:
        comp_size = entry.comp_size
    body_end = body_off + comp_size
    if body_end > ar.total_size:
        plan.status = "header_corrupt"
        plan.error = (
            f"本地头声明压缩大小 {comp_size} 超出分卷总长度，头部字段损坏"
        )
        plan.failed_volumes = sorted({
            ar.volumes[i].name
            for i in _volumes_touched(ar, body_off, min(body_end, ar.total_size))
        })
        return plan

    plan.method = method
    plan.crc32 = lfh_crc or entry.crc
    plan.uncomp_size = lfh_uncomp or entry.uncomp_size
    plan.body_global_off = body_off
    plan.body_end = body_end
    plan.needs = volume_need_for_range(ar, body_off, body_end)
    plan.total_need = sum(plan.needs.values())
    if plan.total_need == 0:
        plan.status = "complete_unverified"
    return plan


def _volumes_touched(ar: SplitArchive, start: int, end: int) -> list[int]:
    touched = []
    off = start
    while off < end:
        idx, _ = ar.locate(off)
        touched.append(idx)
        off = ar.bounds[idx]
    return touched


# ---------------------------------------------------------------------------
# Streaming verification & extraction (constant memory)
# ---------------------------------------------------------------------------

@dataclass
class VerifyResult:
    ok: bool
    name: str
    uncomp_size: int
    crc32: int
    error: str | None = None
    failed_volumes: list[str] | None = None


def verify_member(ar: SplitArchive, plan: MemberPlan,
                  chunk_size: int = 65536) -> VerifyResult:
    """Inflate a complete member in fixed-size chunks, checking CRC and length."""
    import zlib

    if plan.body_global_off is None or plan.body_end is None:
        return VerifyResult(False, plan.name, 0, 0,
                            "正文范围尚未确定，无法校验", plan.failed_volumes)
    if plan.total_need:
        return VerifyResult(False, plan.name, 0, 0,
                            "成员正文尚未收齐，无法校验", plan.failed_volumes)

    touched = [ar.volumes[i].name for i in _volumes_touched(
        ar, plan.body_global_off, plan.body_end)]
    decomp = zlib.decompressobj(-15)  # raw DEFLATE, no zlib/gzip wrapper
    crc = 0
    produced = 0
    try:
        for chunk in ar.stream(plan.body_global_off,
                               plan.body_end - plan.body_global_off, chunk_size):
            out = decomp.decompress(chunk, chunk_size * 4)
            if out:
                crc = zlib.crc32(out, crc)
                produced += len(out)
        tail = decomp.flush()
        if tail:
            crc = zlib.crc32(tail, crc)
            produced += len(tail)
    except zlib.error as exc:
        return VerifyResult(False, plan.name, produced, crc,
                            f"Deflate 解码失败: {exc}", touched)
    except CentralDirectoryError as exc:
        return VerifyResult(False, plan.name, produced, crc, str(exc), touched)

    if decomp.unused_data:
        return VerifyResult(False, plan.name, produced, crc,
                            "压缩流后存在多余字节，成员数据可能错位", touched)
    if plan.uncomp_size is not None and produced != plan.uncomp_size:
        return VerifyResult(
            False, plan.name, produced, crc,
            f"解码长度 {produced} 与头部声明 {plan.uncomp_size} 不一致", touched)
    if plan.crc32 is not None and crc != plan.crc32:
        return VerifyResult(
            False, plan.name, produced, crc,
            f"CRC32 校验失败: 计算 {crc:08x} != 声明 {plan.crc32:08x}", touched)
    return VerifyResult(True, plan.name, produced, crc)


def extract_member(ar: SplitArchive, plan: MemberPlan, chunk_size: int = 65536):
    """Yield the verified original bytes as constant-size chunks."""
    import zlib

    decomp = zlib.decompressobj(-15)
    for chunk in ar.stream(plan.body_global_off,
                           plan.body_end - plan.body_global_off, chunk_size):
        out = decomp.decompress(chunk, chunk_size * 4)
        if out:
            yield out
    tail = decomp.flush()
    if tail:
        yield tail
