"""分区备份/还原、镜像克隆、擦除、坏道检测，仅用于镜像。

写入只经认证写入器（partition_edit.MemoryWriter / FileImageWriter 及子类）；
读取只接受认证读取器（上述写入器、rawdisk.RawReader、vdisk.VirtualDiskReader），
设备类数据源一律拒绝——真实磁盘请先用 rawdisk.make_image 制成镜像。
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass

from . import partition_edit
from . import rawdisk
from . import vdisk
from .partition_edit import DiskWriter

Reader = rawdisk.RawReader | vdisk.VirtualDiskReader | partition_edit.DiskWriter

CHUNK = 1024 * 1024
MAX_CHUNK = 64 * 1024 * 1024
ERASE_PHRASE = "ERASE IMAGE"
PARTIAL_SUFFIX = ".partial"


class ImagingError(OSError):
    """读写或写后校验中途失败：目标未完成。bytes_written 为已写字节数。"""

    def __init__(self, message: str, bytes_written: int = 0) -> None:
        super().__init__(message)
        self.bytes_written = bytes_written


@dataclass(frozen=True)
class ImagingResult:
    operation: str
    bytes_written: int
    total_bytes: int
    completed: bool
    sha256: str
    dest: str | None = None


@dataclass(frozen=True)
class BadSectorReport:
    bad_sectors: list[rawdisk.BadSector]
    total_sectors: int
    sector_size: int
    completed: bool


# ---------------------------------------------------------------- 校验

def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_sector_size(sector_size: object) -> None:
    if not _is_int(sector_size) or not 512 <= sector_size <= 65536 or sector_size & (sector_size - 1):
        raise ValueError(f"不支持的 sector_size: {sector_size!r}")


def _check_writer(writer: object) -> int:
    if not isinstance(writer, (partition_edit.MemoryWriter, partition_edit.FileImageWriter)):
        raise TypeError(f"拒绝未认证的写入器 {type(writer).__name__}：只接受 MemoryWriter / FileImageWriter")
    for attr in ("name", "path"):
        if partition_edit._looks_like_device(getattr(writer, attr, None)):
            raise ValueError(f"拒绝设备路径写入器: {getattr(writer, attr)!r}")
    if isinstance(writer, partition_edit.FileImageWriter):
        writer._verify_handle()
    if not _is_int(writer.size) or writer.size < 0:
        raise ValueError(f"写入器容量非法: {writer.size!r}")
    return writer.size


def _chain(reader: object) -> list[object]:
    """读取器及其实例属性里直接持有的读取器（递归）。"""
    nodes, seen = [reader], {id(reader)}
    for node in nodes:
        for value in list(getattr(node, "__dict__", {}).values()):
            for item in value if isinstance(value, (list, tuple)) else (value,):
                if id(item) not in seen and (
                        isinstance(item, Reader) or callable(getattr(item, "read", None))
                        and rawdisk._is_device_source(item)):
                    seen.add(id(item))
                    nodes.append(item)
    return nodes


def _check_reader(reader: object) -> int:
    if not isinstance(reader, Reader):
        raise TypeError(f"拒绝未认证的读取器 {type(reader).__name__}")
    if any(rawdisk._is_device_source(node) for node in _chain(reader)):
        raise ValueError("拒绝设备数据源；请先用 rawdisk.make_image 制成镜像")
    if getattr(reader, "closed", False):
        raise ValueError("读取器已关闭")
    size = reader.size
    if not _is_int(size) or size < 0:
        raise ValueError(f"数据源容量非法: {size!r}")
    return size


def _file_stats(node: object) -> list[os.stat_result]:
    stats = list(getattr(node, "_extra_stats", ()))
    for attr in ("_file", "_handle"):
        handle = getattr(node, attr, None)
        if handle is not None and not handle.closed:
            stats.append(os.fstat(handle.fileno()))
    return stats


def _check_distinct(reader: object, writer: object) -> None:
    targets = _file_stats(writer)
    for node in _chain(reader):
        if node is writer or any(os.path.samestat(a, b) for a in _file_stats(node) for b in targets):
            raise ValueError("源与目标是同一镜像")


def _read_exact(reader: object, offset: int, length: int) -> bytes:
    data = reader.read(offset, length)
    if not isinstance(data, (bytes, bytearray)) or len(data) != length:
        raise OSError(f"读取不完整 offset={offset} 需要 {length}")
    # 有些读取器用零填充坏扇区并只做记录：不能当作成功复制
    if any(b.offset < offset + length and offset < b.offset + b.length
           for b in getattr(reader, "bad_sectors", ())):
        raise OSError(f"源含坏扇区 offset={offset} length={length}")
    return bytes(data)


def _write_verified(writer: DiskWriter, base: int, total: int, chunk: int,
                    produce, operation: str) -> ImagingResult:
    """produce(offset, length) 提供数据；写入、刷新后回读逐块比对。"""
    digests = []
    written = 0
    whole = hashlib.sha256()
    try:
        while written < total:
            data = produce(written, min(chunk, total - written))
            writer.write(base + written, data)
            whole.update(data)
            digests.append((written, len(data), hashlib.sha256(data).digest()))
            written += len(data)
        writer.flush()
        for offset, length, digest in digests:
            if hashlib.sha256(writer.read(base + offset, length)).digest() != digest:
                raise OSError(f"写后校验失败 offset={base + offset}")
    except (OSError, ValueError, rawdisk.RawDiskError, vdisk.VDiskError) as exc:
        raise ImagingError(f"{operation} 未完成（已写 {written}/{total} 字节，目标不可用）: {exc}",
                           written) from exc
    return ImagingResult(operation, written, total, True, whole.hexdigest())


# ---------------------------------------------------------------- API

def backup_partition(reader: Reader, start_lba: int, sector_count: int,
                     dest: os.PathLike[str] | str, *, sector_size: int = 512) -> ImagingResult:
    """先写 dest+'.partial'，校验通过后改名为 dest；失败时保留 .partial，dest 不出现。"""
    _check_sector_size(sector_size)
    size = _check_reader(reader)
    if not _is_int(start_lba) or not _is_int(sector_count) or start_lba < 0 or sector_count <= 0:
        raise ValueError(f"分区范围非法: start_lba={start_lba!r} sector_count={sector_count!r}")
    base, total = start_lba * sector_size, sector_count * sector_size
    if base + total > size:
        raise ValueError(f"分区范围超出数据源: {base + total} > {size}")
    raw, target = rawdisk._resolve_target(dest, None)
    partial = target.with_name(target.name + PARTIAL_SUFFIX)
    for path in (raw, target, partial):
        if os.path.lexists(path):
            raise FileExistsError(f"目标已存在，拒绝覆盖: {path}")

    done = 0
    whole = hashlib.sha256()
    try:
        with open(partial, "x+b") as output:
            while done < total:
                data = _read_exact(reader, base + done, min(CHUNK, total - done))
                output.write(data)
                whole.update(data)
                done += len(data)
            output.flush()
            os.fsync(output.fileno())
            output.seek(0)
            if hashlib.file_digest(output, "sha256").digest() != whole.digest():
                raise OSError("备份回读校验失败")
        if os.name == "nt":
            os.rename(partial, target)  # Windows 上目标存在时会失败
        else:
            os.link(partial, target)  # 不覆盖已有目标
            os.unlink(partial)
    except FileExistsError:
        raise
    except (OSError, ValueError, rawdisk.RawDiskError, vdisk.VDiskError) as exc:
        raise ImagingError(f"备份未完成（残留 {partial}）: {exc}", done) from exc
    return ImagingResult("backup", done, total, True, whole.hexdigest(), str(target))


def restore_partition(reader: Reader, src: os.PathLike[str] | str, writer: DiskWriter,
                      start_lba: int, *, sector_size: int = 512) -> ImagingResult:
    """把备份文件 src 写到 writer 的 start_lba 处。

    数据只来自 src；reader 是规格签名要求的认证读取器，仅做认证校验。
    """
    _check_sector_size(sector_size)
    _check_reader(reader)
    capacity = _check_writer(writer)
    if not _is_int(start_lba) or start_lba < 0:
        raise ValueError(f"start_lba 非法: {start_lba!r}")
    with rawdisk.FileReader(src) as source:
        total = source.size
        if not total or total % sector_size:
            raise ValueError(f"备份长度 {total} 不是扇区大小的正整数倍")
        base = start_lba * sector_size
        if base + total > capacity:
            raise ValueError(f"目标容量不足: {base + total} > {capacity}")
        _check_distinct(source, writer)
        return _write_verified(writer, base, total, CHUNK,
                               lambda off, n: _read_exact(source, off, n), "restore")


def clone_image(reader: Reader, writer: DiskWriter, *, chunk_size: int = CHUNK) -> ImagingResult:
    """从偏移 0 整盘复制；目标大于源时，超出部分保持原样。"""
    if not _is_int(chunk_size) or not 0 < chunk_size <= MAX_CHUNK:
        raise ValueError(f"chunk_size 必须在 1..{MAX_CHUNK}: {chunk_size!r}")
    total = _check_reader(reader)
    capacity = _check_writer(writer)
    if total > capacity:
        raise ValueError(f"目标容量不足: {total} > {capacity}")
    _check_distinct(reader, writer)
    return _write_verified(writer, 0, total, chunk_size,
                           lambda off, n: _read_exact(reader, off, n), "clone")


def erase_image(writer: DiskWriter, *, confirm: str, fill_byte: int = 0) -> ImagingResult:
    """单遍覆盖整个镜像。"""
    capacity = _check_writer(writer)
    if type(confirm) is not str or confirm != ERASE_PHRASE:
        raise ValueError(f"擦除需要确认短语 {ERASE_PHRASE!r}")
    if not _is_int(fill_byte) or not 0 <= fill_byte <= 255:
        raise ValueError(f"fill_byte 必须是 0..255: {fill_byte!r}")
    block = bytes([fill_byte]) * min(CHUNK, capacity)
    return _write_verified(writer, 0, capacity, CHUNK, lambda off, n: block[:n], "erase")


def scan_bad_sectors(reader: Reader, *, sector_size: int = 512, retries: int = 0) -> BadSectorReport:
    """逐扇区读取；异常或短读记为坏扇区。末尾不足一扇区按实际长度检查。"""
    _check_sector_size(sector_size)
    if not _is_int(retries) or not 0 <= retries <= 100:
        raise ValueError(f"retries 必须在 0..100: {retries!r}")
    size = _check_reader(reader)
    total = (size + sector_size - 1) // sector_size
    bad = []
    for sector in range(total):
        offset = sector * sector_size
        length = min(sector_size, size - offset)
        for _ in range(retries + 1):
            try:
                _read_exact(reader, offset, length)
                break
            except (OSError, rawdisk.RawDiskError, vdisk.FormatError) as exc:
                error = str(exc)
        else:
            bad.append(rawdisk.BadSector(offset, length, sector, error))
    return BadSectorReport(bad, total, sector_size, True)
