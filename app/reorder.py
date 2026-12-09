"""卷序核对：在不改名、不写入的前提下穷举待辨认卷的排列并整单校验。

背景：外业站曾按到件顺序给分卷改名，末卷（含中央目录）仍可辨认，其余卷
失去了与 ``.z01 ... .zNN`` 编号的对应关系。本模块把末卷固定在最后，把
2~5 个待辨认卷作全排列，逐个还原成“计划中的拼接字节流”，然后做整档级
校验：

1. 每种排法必须用齐所有卷，且每卷实际长度与交接单按原顺序登记的卷长逐
   一对上（卷长也是约束，不是仅靠内容硬凑）；
2. 末卷的 EOCD / 中央目录必须完好，中央目录指向的每个本地文件头都要对
   得上成员名与大小；
3. 每个成员的正文都必须完整解码（仅 32 位 Deflate），解码长度与 CRC32
   全部吻合。

只有恰好一种排法通过全部校验才给出更名建议；有多种排法可行时只列可行
顺序、不作任何推荐；无解或目录损坏则给出原因。

真实分卷 ZIP 的续盘中，若某盘首字节是上一个成员的正文续段，盘首会带 4
字节跨盘标记 ``PK\\x07\\x08``（APPNOTE 8.5.5）。中央目录登记的本地头偏移
是相对**物理盘首**（含该标记），标记只在顺序拼接读取时跳过。本模块按此
约定实现，并对标记签名本身做校验。

所有正文均以固定大小分块流式解码，只保留滚动 CRC32 与累计长度，峰值内存
不随卷/成员大小增长。整个流程只以 ``O_RDONLY`` 打开文件，绝不写入源文件。
"""

from __future__ import annotations

import itertools
import os
import struct
import zlib
from dataclasses import dataclass, field

from .errors import CentralDirectoryError, FormatError, ReorderError

# ZIP signatures ------------------------------------------------------------
LFH_SIG = b"PK\x03\x04"
CDH_SIG = b"PK\x01\x02"
EOCD_SIG = b"PK\x05\x06"
ZIP64_EOCD_LOC_SIG = b"PK\x06\x07"
SPAN_SIG = b"PK\x07\x08"          # temporary spanning-volume signature

UINT32_MAX = 0xFFFFFFFF
MAX_EOCD_COMMENT = 0xFFFF
MAX_EOCD_SCAN = 22 + MAX_EOCD_COMMENT
COMPRESSION_DEFLATE = 8
GPBF_ENCRYPTED = 0x01
GPBF_DATA_DESCRIPTOR = 0x08
GPBF_UTF8 = 0x0800
CHUNK_SIZE = 64 * 1024


# ---------------------------------------------------------------------------
# Request-side validation
# ---------------------------------------------------------------------------

def _check_filename(name: str) -> None:
    """Filenames are plain names inside the mount; never a path component."""
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise ReorderError(f"非法文件名: {name!r}")


def validate_request(last_volume: str, unknown_volumes: list[str],
                     original_sizes: list[int], volume_dir: str) -> None:
    if not isinstance(last_volume, str):
        raise ReorderError("last_volume 必须是文件名字符串")
    _check_filename(last_volume)
    if not 2 <= len(unknown_volumes) <= 5:
        raise ReorderError("待辨认卷数量必须在 2~5 个之间")
    for name in unknown_volumes:
        if not isinstance(name, str):
            raise ReorderError("unknown_volumes 必须全部是文件名字符串")
        _check_filename(name)
    all_names = [last_volume] + list(unknown_volumes)
    if len(set(all_names)) != len(all_names):
        raise ReorderError("末卷与待辨认卷中存在重复文件名")
    expected = 1 + len(unknown_volumes)
    if len(original_sizes) != expected:
        raise ReorderError(
            f"交接单卷长 {len(original_sizes)} 条与卷文件数 {expected} 不一致"
        )
    if any((not isinstance(s, int)) or s <= 0 for s in original_sizes):
        raise ReorderError("交接单卷长必须全部为正整数")
    for name in all_names:
        path = os.path.join(volume_dir, name)
        if not os.path.isfile(path):
            raise ReorderError(f"只读目录中找不到卷文件: {name}")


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


@dataclass(frozen=True)
class VolumeFile:
    """One physical volume file at a fixed position in a candidate ordering."""
    index: int
    path: str
    name: str
    size: int


@dataclass
class CandidateResult:
    order: list[str]
    ok: bool
    reason: str | None = None
    failed_volumes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Last-volume parsing: EOCD + central directory (parsed once, it is fixed)
# ---------------------------------------------------------------------------

def parse_last_volume(path: str, disk_count: int) -> list[CentralEntry]:
    """Parse the EOCD and central directory from the fixed final volume."""
    size = os.path.getsize(path)
    if size < 22:
        raise CentralDirectoryError("末卷长度不足以容纳 EOCD 记录，中央目录缺损")
    fd = os.open(path, os.O_RDONLY)
    try:
        scan_len = min(MAX_EOCD_SCAN, size)
        tail = os.pread(fd, scan_len, size - scan_len)
        pos = tail.rfind(EOCD_SIG)
        if pos < 0:
            raise CentralDirectoryError(
                "末卷已收部分中找不到 EOCD 记录(PK\\x05\\x06)，中央目录不完整"
            )
        eocd = tail[pos:]
        if len(eocd) < 22:
            raise CentralDirectoryError("EOCD 记录被截断，中央目录不完整")
        (_, disk_no, cd_disk, disk_entries, total_entries,
         cd_size, cd_off_on_disk, comment_len) = struct.unpack("<IHHHHIIH", eocd[:22])
        if len(eocd) < 22 + comment_len:
            raise CentralDirectoryError("EOCD 注释长度超出末卷，中央目录不完整")

        loc_pos = pos - 20
        if loc_pos >= 0 and tail[loc_pos:loc_pos + 4] == ZIP64_EOCD_LOC_SIG:
            raise FormatError("检测到 ZIP64 EOCD 定位器，本服务仅支持 32 位分卷 ZIP")
        if (disk_entries == 0xFFFF or total_entries == 0xFFFF
                or cd_size == UINT32_MAX or cd_off_on_disk == UINT32_MAX):
            raise FormatError("EOCD 中出现 32 位饱和值，疑似 ZIP64 档案，本服务不支持")

        last_disk = disk_count - 1
        if disk_no != last_disk or cd_disk != last_disk:
            raise CentralDirectoryError(
                f"EOCD 位于盘 {disk_no}、中央目录声明在盘 {cd_disk}，"
                f"与分卷数(末盘 {last_disk})不符，中央目录缺损"
            )
        if disk_entries != total_entries or total_entries == 0:
            raise CentralDirectoryError(
                "EOCD 声明中央目录跨多盘或条目数为 0，无法仅从末卷取得完整中央目录"
            )
        if cd_off_on_disk + cd_size > size:
            raise CentralDirectoryError(
                "EOCD 声明的中央目录范围超出末卷长度，中央目录缺损"
            )

        cd_blob = os.pread(fd, cd_size, cd_off_on_disk)
        if len(cd_blob) != cd_size:
            raise CentralDirectoryError("中央目录读取不完整")

        entries: list[CentralEntry] = []
        p = 0
        for n in range(total_entries):
            if p + 46 > len(cd_blob) or cd_blob[p:p + 4] != CDH_SIG:
                raise CentralDirectoryError(
                    f"中央目录第 {n + 1} 条记录签名缺失或损坏"
                )
            (_, _made_by, _ver, gpbf, method, _mt, _md, crc,
             comp_size, uncomp_size, name_len, extra_len, comment_len2,
             start_disk, _ia, _ea, lfh_off) = struct.unpack(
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
            if start_disk >= disk_count:
                raise CentralDirectoryError(
                    f"成员 {name} 声明起始盘 {start_disk}，超出分卷数 {disk_count}"
                )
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
        return entries
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Candidate ordering: physical volumes + spanning-marker-aware stream reads
# ---------------------------------------------------------------------------

class OrderedVolumeSet:
    """Read-only, streaming view over one candidate permutation of volumes.

    Volumes are addressed by *physical* coordinates ``(disk, offset)``: the
    central directory's LFH offsets are physical offsets.  Sequential reads
    transparently skip the 4-byte spanning marker (``PK\\x07\\x08``) when a
    continuation disk begins with one, matching the APPNOTE layout.
    """

    def __init__(self, volumes: list[VolumeFile]):
        self.volumes = volumes
        self._fds: list[int | None] = [None] * len(volumes)
        self._marker_at_start: list[bool | None] = [None] * len(volumes)

    def close(self) -> None:
        for i, fd in enumerate(self._fds):
            if fd is not None:
                os.close(fd)
                self._fds[i] = None

    def __enter__(self) -> "OrderedVolumeSet":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _fd(self, disk: int) -> int:
        fd = self._fds[disk]
        if fd is None:
            fd = os.open(self.volumes[disk].path, os.O_RDONLY)
            self._fds[disk] = fd
        return fd

    def disk_starts_with_marker(self, disk: int) -> bool:
        """Whether disk *disk* physically begins with the spanning signature."""
        if disk == 0:
            return False
        seen = self._marker_at_start[disk]
        if seen is None:
            head = os.pread(self._fd(disk), 4, 0)
            seen = head == SPAN_SIG
            self._marker_at_start[disk] = seen
        return seen

    def read_exact_physical(self, disk: int, offset: int, size: int) -> bytes:
        """Read exactly *size* physical bytes from one disk, or raise."""
        if size == 0:
            return b""
        vol = self.volumes[disk]
        if offset < 0 or offset + size > vol.size:
            raise CentralDirectoryError(
                f"读取越过卷 {vol.name} 边界(偏移 {offset}，长度 {size})"
            )
        parts: list[bytes] = []
        remaining = size
        local = offset
        while remaining:
            got = os.pread(self._fd(disk), remaining, local)
            if not got:
                raise CentralDirectoryError(
                    f"卷 {vol.name} 在偏移 {local} 处短读，分卷可能被截断"
                )
            parts.append(got)
            remaining -= len(got)
            local += len(got)
        return parts[0] if len(parts) == 1 else b"".join(parts)

    def read_physical_span(self, disk: int, offset: int, size: int) -> bytes:
        """Read *size* bytes starting at a physical position, crossing disks.

        Local file headers may straddle a volume boundary.  Each continuation
        disk is entered after its spanning marker (verified) is skipped.
        """
        parts: list[bytes] = []
        cur_disk, cur_off, remaining = disk, offset, size
        while remaining:
            vol = self.volumes[cur_disk]
            take = min(remaining, vol.size - cur_off)
            if take <= 0:
                if cur_disk == len(self.volumes) - 1:
                    raise CentralDirectoryError(
                        f"读取在末卷 {vol.name} 边界处提前结束，结构不完整"
                    )
                next_disk = cur_disk + 1
                cur_disk = next_disk
                cur_off = 4 if self.disk_starts_with_marker(next_disk) else 0
                continue
            parts.append(self.read_exact_physical(cur_disk, cur_off, take))
            remaining -= take
            cur_off += take
        return b"".join(parts)

    def stream_from(self, disk: int, offset: int, total: int,
                    chunk_size: int = CHUNK_SIZE):
        """Yield *total* logical bytes starting at a physical (disk, offset).

        At a continuation-disk boundary the spanning marker (``PK\\x07\\x08``)
        is skipped *when present*.  The marker only appears on disks whose
        first bytes are a mid-member continuation; a disk that begins with a
        fresh local file header has none, so its first payload byte is at
        offset 0.  When a marker is present its signature is still verified.
        Peak memory is bounded by a few chunk sizes regardless of member size.
        """
        remaining = total
        cur_disk = disk
        cur_off = offset
        while remaining:
            vol = self.volumes[cur_disk]
            take = min(chunk_size, remaining, vol.size - cur_off)
            if take <= 0:
                # Reached the physical end of this disk.
                if cur_disk == len(self.volumes) - 1:
                    raise CentralDirectoryError(
                        f"成员正文在末卷 {vol.name} 边界处提前结束，数据不完整"
                    )
                next_disk = cur_disk + 1
                cur_disk = next_disk
                cur_off = 4 if self.disk_starts_with_marker(next_disk) else 0
                continue
            data = self.read_exact_physical(cur_disk, cur_off, take)
            yield data
            remaining -= len(data)
            cur_off += len(data)
        if remaining < 0:  # pragma: no cover - arithmetic guard
            raise CentralDirectoryError("成员正文读取量超出声明长度")


# ---------------------------------------------------------------------------
# Per-candidate full verification
# ---------------------------------------------------------------------------

def _fail(result: CandidateResult, reason: str,
          volumes: list[VolumeFile], disks) -> CandidateResult:
    names = sorted({volumes[d].name for d in disks})
    result.ok = False
    result.reason = reason
    result.failed_volumes = names
    return result


def verify_candidate(volumes: list[VolumeFile], entries: list[CentralEntry],
                     expected_sizes: list[int]) -> CandidateResult:
    """Run every structural and content check for one candidate ordering."""
    order = [v.name for v in volumes]
    result = CandidateResult(order=order, ok=True)

    # Rule 1: every volume is used and every physical length matches the
    # manifest length registered for that position.
    for pos, vol in enumerate(volumes):
        if vol.size != expected_sizes[pos]:
            return _fail(
                result,
                f"卷 {vol.name} 实际长度 {vol.size} 与交接单第 {pos + 1} 卷登记长度 "
                f"{expected_sizes[pos]} 不符",
                volumes, [pos],
            )

    # The first disk must be a real archive start, not a spanning continuation.
    with OrderedVolumeSet(volumes) as vs:
        first_head = os.pread(vs._fd(0), 4, 0)
        if first_head == SPAN_SIG:
            return _fail(result, "首卷盘首是跨盘续段标记 PK\\x07\\x08，不能作为第 1 卷",
                         volumes, [0])
        if first_head != LFH_SIG:
            return _fail(result, "首卷盘首不是本地文件头签名 PK\\x03\\x04，排序不成立",
                         volumes, [0])

        touched: set[int] = set()
        for entry in entries:
            touched.add(entry.start_disk)
            try:
                _verify_one_member(vs, volumes, entry, touched)
            except CentralDirectoryError as exc:
                return _fail(result, str(exc), volumes, touched)
            except FormatError as exc:
                return _fail(result, str(exc), volumes, touched)
            except zlib.error as exc:
                return _fail(result, f"成员 {entry.name} Deflate 解码失败: {exc}",
                             volumes, touched)

    result.ok = True
    return result


def _verify_one_member(vs: OrderedVolumeSet, volumes: list[VolumeFile],
                       entry: CentralEntry, touched: set[int]) -> None:
    disk = entry.start_disk
    off = entry.lfh_disk_off
    vol = volumes[disk]
    if off < 0 or off >= vol.size:
        raise CentralDirectoryError(
            f"成员 {entry.name} 的本地头偏移 {off} 超出卷 {vol.name} 长度 {vol.size}"
        )

    # The fixed 30-byte LFH is reached at the physical offset the central
    # directory points at; it may itself straddle a volume boundary.
    fixed = vs.read_physical_span(disk, off, 30)
    if fixed[:4] != LFH_SIG:
        raise CentralDirectoryError(
            f"成员 {entry.name} 在卷 {vol.name} 偏移 {off} 处找不到本地文件头签名 "
            "PK\\x03\\x04，中央目录与本地头对不上"
        )
    (_, _ver, lfh_gpbf, lfh_method, _mt, _md, lfh_crc, lfh_comp,
     lfh_uncomp, name_len, extra_len) = struct.unpack("<IHHHHHIIIHH", fixed)
    header_total = 30 + name_len + extra_len
    header_blob = vs.read_physical_span(disk, off, header_total)
    raw_name = header_blob[30:30 + name_len]
    try:
        lfh_name = raw_name.decode(
            "utf-8" if lfh_gpbf & GPBF_UTF8 else "cp437")
    except UnicodeDecodeError:
        lfh_name = raw_name.decode("utf-8", errors="replace")

    # Rule 2a: central directory and local header must agree on the member name.
    if lfh_name != entry.name:
        raise CentralDirectoryError(
            f"本地头成员名 {lfh_name!r} 与中央目录 {entry.name!r} 不一致"
        )
    # Encrypted members cannot be decoded/verified at all.
    if lfh_gpbf & GPBF_ENCRYPTED or entry.gpbf & GPBF_ENCRYPTED:
        raise FormatError(f"成员 {entry.name} 已加密，本服务不支持加密分卷")
    if lfh_method != entry.method:
        raise CentralDirectoryError(
            f"成员 {entry.name} 本地头压缩方式 {lfh_method} 与中央目录 {entry.method} 不一致"
        )
    if lfh_method != COMPRESSION_DEFLATE:
        raise FormatError(
            f"成员 {entry.name} 压缩方式为 {lfh_method}，本服务仅支持 32 位 Deflate(8)"
        )

    # Rule 2b: sizes must agree.  With a data descriptor the local header's
    # size/CRC fields are zero by design; the central directory then carries
    # the authoritative values (still checked against the decoded body below).
    if lfh_gpbf & GPBF_DATA_DESCRIPTOR and lfh_comp == 0 and lfh_uncomp == 0:
        comp_size = entry.comp_size
        uncomp_size = entry.uncomp_size
        want_crc = entry.crc
    else:
        if lfh_comp != entry.comp_size:
            raise CentralDirectoryError(
                f"成员 {entry.name} 本地头压缩大小 {lfh_comp} 与中央目录 {entry.comp_size} 不一致"
            )
        if lfh_uncomp != entry.uncomp_size:
            raise CentralDirectoryError(
                f"成员 {entry.name} 本地头原始大小 {lfh_uncomp} 与中央目录 "
                f"{entry.uncomp_size} 不一致"
            )
        comp_size = entry.comp_size
        uncomp_size = entry.uncomp_size
        want_crc = entry.crc
        if lfh_crc not in (0, entry.crc):
            raise CentralDirectoryError(
                f"成员 {entry.name} 本地头 CRC {lfh_crc:08x} 与中央目录 "
                f"{entry.crc:08x} 不一致"
            )

    # Body starts right after the full local header, possibly on a later disk;
    # crossing a boundary verifies the spanning marker there.
    body_disk, body_off = _advance_physical(vs, disk, off, header_total)

    # Rule 3: decode the whole body in fixed chunks; length and CRC must match.
    decomp = zlib.decompressobj(-15)  # raw DEFLATE, no zlib/gzip wrapper
    crc = 0
    produced = 0
    consumed = 0
    for chunk in vs.stream_from(body_disk, body_off, comp_size):
        consumed += len(chunk)
        out = decomp.decompress(chunk, CHUNK_SIZE * 4)
        if out:
            crc = zlib.crc32(out, crc)
            produced += len(out)
    # Every physical disk the compressed body travels over is in scope for a
    # failure report; compute it once from the full compressed span.
    touched.update(_disks_covering(vs, body_disk, body_off, comp_size))
    tail = decomp.flush()
    if tail:
        crc = zlib.crc32(tail, crc)
        produced += len(tail)
    if consumed != comp_size:
        raise CentralDirectoryError(
            f"成员 {entry.name} 正文仅可读 {consumed} 字节，声明压缩长度 {comp_size}，数据不完整"
        )
    if decomp.unused_data:
        raise CentralDirectoryError(
            f"成员 {entry.name} 压缩流后存在多余字节，成员数据可能错位"
        )
    if produced != uncomp_size:
        raise CentralDirectoryError(
            f"成员 {entry.name} 解码长度 {produced} 与声明原始大小 {uncomp_size} 不一致"
        )
    if crc != want_crc:
        raise CentralDirectoryError(
            f"成员 {entry.name} CRC32 校验失败: 计算 {crc:08x} != 声明 {want_crc:08x}"
        )


def _advance_physical(vs: OrderedVolumeSet, disk: int, off: int,
                      distance: int) -> tuple[int, int]:
    """Advance *distance* physical bytes from (disk, off), crossing markers."""
    remaining = distance
    cur_disk, cur_off = disk, off
    while remaining:
        vol = vs.volumes[cur_disk]
        avail = vol.size - cur_off
        if remaining < avail:
            return cur_disk, cur_off + remaining
        remaining -= avail
        cur_disk += 1
        if cur_disk >= len(vs.volumes):
            raise CentralDirectoryError("本地头跨越分卷边界后超出末卷，头部损坏")
        cur_off = 4 if vs.disk_starts_with_marker(cur_disk) else 0
    return cur_disk, cur_off


def _disks_covering(vs: OrderedVolumeSet, start_disk: int, start_off: int,
                    logical_len: int) -> list[int]:
    disks = [start_disk]
    disk, off = start_disk, start_off
    remaining = logical_len
    while remaining:
        avail = vs.volumes[disk].size - off
        if remaining <= avail:
            break
        remaining -= avail
        disk += 1
        off = 4 if vs.disk_starts_with_marker(disk) else 0
        disks.append(disk)
    return disks


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def _target_stem(last_volume: str) -> str:
    stem, dot, ext = last_volume.rpartition(".")
    if dot and ext.lower() == "zip" and stem:
        return stem
    return last_volume


def rename_suggestion(stem: str, order: list[str]) -> list[dict]:
    """Map every file in a verified order to its standard split name."""
    suggestions = []
    last_index = len(order) - 1
    for pos, name in enumerate(order):
        if pos == last_index:
            target = f"{stem}.zip"
        else:
            target = f"{stem}.z{pos + 1:02d}"
        suggestions.append({
            "position": pos + 1,
            "current_name": name,
            "target_name": target,
            "rename_required": name != target,
        })
    return suggestions


def check_volume_order(volume_dir: str, last_volume: str,
                       unknown_volumes: list[str],
                       original_sizes: list[int]) -> dict:
    """Exhaust every permutation and return the API-ready verdict dict."""
    validate_request(last_volume, unknown_volumes, original_sizes, volume_dir)

    last_path = os.path.join(volume_dir, last_volume)
    disk_count = 1 + len(unknown_volumes)
    # The central directory is parsed once: the last volume is fixed and its
    # contents do not depend on how the other volumes are permuted.
    entries = parse_last_volume(last_path, disk_count)

    last_size = os.path.getsize(last_path)
    last_file = VolumeFile(disk_count - 1, last_path, last_volume, last_size)

    unknown_files = [
        VolumeFile(-1, os.path.join(volume_dir, name), name,
                   os.path.getsize(os.path.join(volume_dir, name)))
        for name in unknown_volumes
    ]

    successes: list[CandidateResult] = []
    failures: list[CandidateResult] = []
    seen_orders: set[tuple[str, ...]] = set()

    # Enumerate every distinct permutation (at most 5! = 120 candidates) so
    # the reported valid-order count is exact; the response only ever shows
    # the first two valid orders, per the no-recommendation rule.
    for perm in itertools.permutations(unknown_files):
        key = tuple(v.name for v in perm)
        if key in seen_orders:
            continue
        seen_orders.add(key)
        volumes = [
            VolumeFile(i, v.path, v.name, v.size) for i, v in enumerate(perm)
        ] + [VolumeFile(disk_count - 1, last_file.path, last_file.name,
                        last_file.size)]
        result = verify_candidate(volumes, entries, list(original_sizes))
        (successes if result.ok else failures).append(result)

    total_candidates = len(seen_orders)
    stem = _target_stem(last_volume)

    if len(successes) == 1:
        order = successes[0].order
        return {
            "result": "unique",
            "message": "仅有一种排法通过全部校验，可按建议更名",
            "last_volume": last_volume,
            "candidates_checked": total_candidates,
            "valid_order_count": 1,
            "unique_order": order,
            "rename_suggestion": rename_suggestion(stem, order),
            "members_verified": len(entries),
        }

    if len(successes) >= 2:
        return {
            "result": "ambiguous",
            "message": "存在多种排法通过全部校验，无法唯一确定卷序，不作更名推荐",
            "last_volume": last_volume,
            "candidates_checked": total_candidates,
            "valid_order_count": len(successes),
            "valid_orders": [r.order for r in successes[:2]],
            "members_verified": len(entries),
        }

    # No viable ordering: summarize the distinct failure reasons.
    reason_counts: dict[str, int] = {}
    for r in failures:
        reason_counts[r.reason or "未知原因"] = reason_counts.get(
            r.reason or "未知原因", 0) + 1
    return {
        "result": "no_solution",
        "message": "没有任何排法通过校验，卷序无法确定或档案已损坏",
        "last_volume": last_volume,
        "candidates_checked": total_candidates,
        "valid_order_count": 0,
        "failure_summary": [
            {"reason": reason, "occurrences": count}
            for reason, count in sorted(
                reason_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "failed_orders": [
            {"order": r.order, "reason": r.reason,
             "failed_volumes": r.failed_volumes}
            for r in failures
        ],
        "members_in_central_directory": len(entries),
    }
