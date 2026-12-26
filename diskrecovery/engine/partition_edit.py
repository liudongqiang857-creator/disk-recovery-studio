"""MBR / GPT 分区表编辑，仅用于磁盘镜像文件。

本模块不按路径打开镜像或磁盘，也没有真实磁盘写入器：对镜像的修改只经由
认证写入器（MemoryWriter、FileImageWriter 及其子类）的 write() / flush() 完成，
其他写入器和设备路径一律拒绝。认证只能防误传；子类重写了读写方法时，
本模块无法约束它。唯一按路径打开的是分区表备份文件（save/load）。

重要：resize_partition() 只修改分区表边界，**不移动也不调整任何文件系统数据**。
改起始位置通常会使原文件系统无法识别。

约定：
- 分区范围为半开区间 [start_lba, end_lba)。
- 分区号 = 分区表项下标 + 1（MBR 1–4；GPT 删除分区后其余编号不变）。
- MBR 没有分区名字段，create_partition 的 name 在 MBR 上不保存。
- 修改前的自动备份只在内存中（last_backup(writer)）；需要持久化请用
  save_partition_table_backup()。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import struct
import uuid
import weakref
import zlib
from dataclasses import dataclass, replace
from typing import Literal


class PartitionEditError(Exception):
    """本模块异常基类。"""


class ValidationError(PartitionEditError, ValueError):
    """参数或布局校验失败（未写入）。"""


class PartitionTableError(ValidationError):
    """分区表缺失、损坏或不一致。"""


class UnsupportedOperationError(ValidationError):
    """该分区表类型或布局不支持此操作。"""


class WriteError(PartitionEditError, OSError):
    """写入、刷新或写后校验失败。backup 为写入前备份。"""

    def __init__(self, message: str, backup=None, original_error=None):
        super().__init__(message)
        self.backup = backup
        self.original_error = original_error


class RollbackError(WriteError):
    """写入失败且回滚也失败：镜像状态不可恢复（可能半写），需用备份人工处理。"""

    def __init__(self, message: str, backup, original_error, rollback_error):
        super().__init__(message, backup, original_error)
        self.rollback_error = rollback_error


@dataclass(frozen=True)
class Partition:
    id: int
    start_lba: int
    end_lba: int
    type_code: int | None = None
    type_guid: str | None = None
    active: bool = False
    name: str = ""
    unique_guid: str | None = None
    attributes: int = 0


@dataclass(frozen=True)
class PartitionTableBackup:
    scheme: str | None
    sector_size: int
    size: int
    regions: tuple[tuple[int, bytes], ...]
    digest: str


@dataclass(frozen=True)
class PartitionTable:
    scheme: str
    sector_size: int
    total_sectors: int
    partitions: tuple[Partition, ...]
    max_partitions: int
    first_usable_lba: int
    end_usable_lba: int  # 半开区间上界
    disk_guid: str | None = None
    primary_crc_valid: bool | None = None
    backup_crc_valid: bool | None = None
    primary_backup_consistent: bool | None = None
    fingerprint: str = ""
    backup: PartitionTableBackup | None = None  # create_partition_table 的写前备份


GPT_ENTRIES = 128
GPT_ENTRY_SIZE = 128
MAX_ARRAY_BYTES = 1 << 20
MAX_BACKUP_FILE = 8 << 20
BACKUP_MAGIC = b"PTBK1\n"
EXTENDED_TYPES = (0x05, 0x0F, 0x85)
RESIZE_NOTE = "仅修改分区表边界，不移动文件系统数据"

_last_backups: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


# ---------------------------------------------------------------- 写入器

def _looks_like_device(name) -> bool:
    if isinstance(name, bytes):
        name = name.decode("utf-8", "replace")
    if not isinstance(name, (str, os.PathLike)):
        return False
    text = str(os.fspath(name)).replace("/", "\\").lower()
    return text.startswith(("\\\\.\\", "\\\\?\\", "\\??\\", "\\device\\", "\\dev\\"))


class FileImageWriter:
    """包装调用方已用 'r+b' 打开的普通镜像文件（标准库 io 文件对象）。"""

    def __init__(self, handle) -> None:
        if isinstance(handle, (str, bytes, os.PathLike, int)):
            raise TypeError("FileImageWriter 只接受已打开的文件对象，不接受路径或描述符")
        self._handle = handle
        self._verify_handle()
        self.size = handle.seek(0, os.SEEK_END)

    def _verify_handle(self) -> None:
        handle = getattr(self, "_handle", None)
        if type(handle) not in (io.BufferedRandom, io.FileIO) or (
                type(handle) is io.BufferedRandom and type(handle.raw) is not io.FileIO):
            raise ValidationError(
                f"FileImageWriter: 需要以 'r+b' 打开的文件对象，实际 {type(handle).__name__}")
        if _looks_like_device(handle.name):
            raise ValidationError(f"FileImageWriter: 拒绝设备路径 {handle.name!r}")
        if "+" not in handle.mode or "a" in handle.mode:
            raise ValidationError(f"FileImageWriter: 需要 'r+b' 类模式，实际 {handle.mode!r}")
        try:
            _require_regular(handle.fileno())
        except OSError as exc:
            raise ValidationError(f"FileImageWriter: 无法确认是普通文件: {exc}") from exc

    def _check(self, offset: int, length: int) -> None:
        if offset < 0 or length < 0 or offset + length > self.size:
            raise ValueError(f"越界访问 offset={offset} length={length} size={self.size}")

    def read(self, offset: int, length: int) -> bytes:
        self._check(offset, length)
        self._handle.seek(offset)
        chunks = []
        while length:
            chunk = self._handle.read(length)
            if not chunk:
                break
            chunks.append(chunk)
            length -= len(chunk)
        return b"".join(chunks)

    def write(self, offset: int, data: bytes) -> None:
        self._check(offset, len(data))
        self._handle.seek(offset)
        view = memoryview(data)
        while view:
            written = self._handle.write(view)
            if not written:
                raise OSError("镜像文件短写")
            view = view[written:]

    def flush(self) -> None:
        self._handle.flush()
        os.fsync(self._handle.fileno())


def _require_regular(fileno: int) -> None:
    if not stat.S_ISREG(os.fstat(fileno).st_mode):
        raise ValidationError("目标不是普通文件")


class MemoryWriter:
    """内存镜像写入器。"""

    def __init__(self, size: int) -> None:
        if not _is_int(size) or size < 0:
            raise ValidationError(f"MemoryWriter: size 必须是非负整数: {size!r}")
        self.size = size
        self._data = bytearray(size)

    def read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > self.size:
            raise ValueError(f"越界读 offset={offset} length={length} size={self.size}")
        return bytes(self._data[offset : offset + length])

    def write(self, offset: int, data: bytes) -> None:
        if offset < 0 or offset + len(data) > self.size:
            raise ValueError(f"越界写 offset={offset} length={len(data)} size={self.size}")
        self._data[offset : offset + len(data)] = data

    def flush(self) -> None:
        return None


DiskWriter = MemoryWriter | FileImageWriter


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_writer(writer, sector_size) -> int:
    """校验写入器与扇区大小，返回总扇区数。"""
    if isinstance(writer, (str, bytes, os.PathLike)):
        raise TypeError(f"需要写入器对象，不接受路径: {writer!r}")
    if not isinstance(writer, (MemoryWriter, FileImageWriter)):
        raise TypeError(
            f"拒绝未认证的写入器 {type(writer).__name__}：只接受 MemoryWriter / FileImageWriter")
    for method in ("read", "write", "flush"):
        if not callable(getattr(writer, method, None)):
            raise TypeError(f"写入器缺少方法 {method}()")
    for attr in ("name", "path"):
        if _looks_like_device(getattr(writer, attr, None)):
            raise ValidationError(f"拒绝设备路径写入器: {getattr(writer, attr)!r}")
    if isinstance(writer, FileImageWriter):
        writer._verify_handle()
    size = getattr(writer, "size", None)
    if not _is_int(size):
        raise TypeError("写入器缺少整数属性 size")
    if not _is_int(sector_size):
        raise TypeError(f"sector_size 必须是整数: {sector_size!r}")
    if sector_size < 512 or sector_size > 65536 or sector_size & (sector_size - 1):
        raise ValidationError(f"不支持的 sector_size={sector_size}")
    if size <= 0 or size % sector_size:
        raise ValidationError(f"镜像长度 {size} 不是扇区大小 {sector_size} 的整数倍")
    if size // sector_size < 2:
        raise ValidationError(f"镜像过小: {size} 字节")
    return size // sector_size


def _read(writer, offset: int, length: int) -> bytes:
    data = writer.read(offset, length)
    if len(data) != length:
        raise PartitionTableError(f"读取不完整 offset={offset} 需要 {length} 实得 {len(data)}")
    return bytes(data)


def _digest(regions) -> str:
    h = hashlib.sha256()
    for offset, data in regions:
        h.update(struct.pack("<QQ", offset, len(data)))
        h.update(data)
    return h.hexdigest()


def _snapshot(writer, spans, sector_size) -> list[tuple[int, bytes]]:
    """spans 为 (lba, 扇区数)；合并重叠后读取原字节。"""
    merged: list[list[int]] = []
    for lba, count in sorted(spans):
        if merged and lba <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], lba + count)
        else:
            merged.append([lba, lba + count])
    return [(a * sector_size, _read(writer, a * sector_size, (b - a) * sector_size))
            for a, b in merged]


def _make_backup(writer, scheme, sector_size, spans) -> PartitionTableBackup:
    regions = tuple(_snapshot(writer, spans, sector_size))
    return PartitionTableBackup(scheme, sector_size, writer.size, regions, _digest(regions))


# ---------------------------------------------------------------- 解析

def _mbr_entries(sector: bytes):
    """返回 (下标, status, type, start, count)。"""
    for i in range(4):
        status, _, kind, _, start, count = struct.unpack_from("<B3sB3sII", sector, 446 + 16 * i)
        yield i, status, kind, start, count


def _check_overlap(partitions) -> None:
    ordered = sorted(partitions, key=lambda p: p.start_lba)
    for a, b in zip(ordered, ordered[1:]):
        if b.start_lba < a.end_lba:
            raise PartitionTableError(f"分区表中分区 {a.id} 与 {b.id} 重叠")


def _parse_mbr(writer, sector_size, total) -> PartitionTable:
    sector = _read(writer, 0, sector_size)
    if _read(writer, sector_size, 8) == b"EFI PART":
        raise PartitionTableError("MBR 不是保护 MBR，但 LBA1 有 GPT 签名，布局有歧义")
    partitions = []
    for i, status, kind, start, count in _mbr_entries(sector):
        if status not in (0, 0x80):
            raise PartitionTableError(f"MBR 表项 {i + 1} 状态字节非法 0x{status:02X}")
        if kind == 0:
            if status or start or count:
                raise PartitionTableError(f"MBR 表项 {i + 1} 类型为 0 但非空")
            continue
        if start < 1 or count < 1 or start + count > total:
            raise PartitionTableError(f"MBR 表项 {i + 1} 越界 start={start} count={count}")
        partitions.append(Partition(i + 1, start, start + count, type_code=kind,
                                    active=status == 0x80))
    if sum(p.active for p in partitions) > 1:
        raise PartitionTableError("MBR 有多个活动分区标记")
    _check_overlap(partitions)
    return PartitionTable("mbr", sector_size, total, tuple(partitions), 4, 1, total,
                          fingerprint=_digest([(0, sector)]))


def _load_gpt_copy(writer, sector_size, total, lba) -> dict | None:
    """读取并校验一份 GPT；无效返回 None。"""
    if total < 3:
        return None
    header = _read(writer, lba * sector_size, sector_size)
    signature, revision, header_size, crc = struct.unpack_from("<8sIII", header)
    if signature != b"EFI PART" or revision != 0x00010000 or not 92 <= header_size <= sector_size:
        return None
    if zlib.crc32(header[:16] + b"\0\0\0\0" + header[20:header_size]) != crc:
        return None
    my_lba, alternate, first, last = struct.unpack_from("<QQQQ", header, 24)
    entries_lba, count, entry_size, array_crc = struct.unpack_from("<QIII", header, 72)
    if (my_lba != lba or alternate != (total - 1 if lba == 1 else 1)
            or entry_size < 128 or entry_size & (entry_size - 1)
            or not 1 <= count <= MAX_ARRAY_BYTES // entry_size
            or not 2 <= first <= last < total - 1):
        return None
    sectors = (count * entry_size + sector_size - 1) // sector_size
    if lba == 1:
        if not (2 <= entries_lba and entries_lba + sectors <= first):
            return None
    elif not (last < entries_lba and entries_lba + sectors <= total - 1):
        return None
    raw = _read(writer, entries_lba * sector_size, sectors * sector_size)
    if zlib.crc32(raw[: count * entry_size]) != array_crc:
        return None
    return dict(header=header, header_size=header_size, first=first, last=last,
                entries_lba=entries_lba, count=count, entry_size=entry_size,
                sectors=sectors, raw=raw, disk_guid=header[56:72])


def _gpt_parts(copy, total) -> tuple[Partition, ...]:
    partitions = []
    for i in range(copy["count"]):
        entry = copy["raw"][i * copy["entry_size"] : (i + 1) * copy["entry_size"]]
        if entry[:16] == bytes(16):
            continue
        first, last, attributes = struct.unpack_from("<QQQ", entry, 32)
        if not copy["first"] <= first <= last <= copy["last"]:
            raise PartitionTableError(f"GPT 表项 {i + 1} 超出可用区 first={first} last={last}")
        name = entry[56:128].decode("utf-16-le", "replace").split("\0")[0]
        partitions.append(Partition(
            i + 1, first, last + 1, type_guid=str(uuid.UUID(bytes_le=entry[:16])),
            name=name, unique_guid=str(uuid.UUID(bytes_le=entry[16:32])),
            attributes=attributes))
    _check_overlap(partitions)
    return tuple(partitions)


def _parse(writer, sector_size) -> tuple[PartitionTable, dict | None, dict | None, list]:
    """返回 (表, GPT 主副本, GPT 备副本, 表占用扇区)。"""
    total = _check_writer(writer, sector_size)
    mbr = _read(writer, 0, sector_size)
    if mbr[510:512] != b"\x55\xaa":
        raise PartitionTableError("未找到分区表（缺少 55AA 签名）")
    kinds = [e[2] for e in _mbr_entries(mbr)]
    if 0xEE not in kinds:
        return _parse_mbr(writer, sector_size, total), None, None, [(0, 1)]
    if sum(k != 0 for k in kinds) != 1:
        raise UnsupportedOperationError("不支持混合 MBR（0xEE 与其他分区并存）")

    primary = _load_gpt_copy(writer, sector_size, total, 1)
    secondary = _load_gpt_copy(writer, sector_size, total, total - 1)
    source = primary or secondary
    if source is None:
        raise PartitionTableError("GPT 主表和备份表均无效（CRC/结构错误或扇区大小不符）")
    consistent = bool(primary and secondary) and all(
        primary[k] == secondary[k] for k in ("disk_guid", "first", "last", "count", "entry_size")
    ) and (primary["raw"][: primary["count"] * primary["entry_size"]]
           == secondary["raw"][: secondary["count"] * secondary["entry_size"]])

    array = (GPT_ENTRIES * GPT_ENTRY_SIZE + sector_size - 1) // sector_size
    spans = [(0, 1), (1, 1), (total - 1, 1)]
    spans.append((primary["entries_lba"], primary["sectors"]) if primary
                 else (2, min(array, total - 2)))
    spans.append((secondary["entries_lba"], secondary["sectors"]) if secondary
                 else (max(2, total - 1 - array), min(array, total - 2)))
    table = PartitionTable(
        "gpt", sector_size, total, _gpt_parts(source, total), source["count"],
        source["first"], source["last"] + 1,
        disk_guid=str(uuid.UUID(bytes_le=source["disk_guid"])),
        primary_crc_valid=primary is not None, backup_crc_valid=secondary is not None,
        primary_backup_consistent=consistent,
        fingerprint=_digest(_snapshot(writer, spans, sector_size)))
    return table, primary, secondary, spans


def read_partition_table(writer: DiskWriter, *, sector_size: int = 512) -> PartitionTable:
    """读取分区表。GPT 单份损坏时返回另一份内容并用标志位指明（此时禁止修改）。"""
    return _parse(writer, sector_size)[0]


# ---------------------------------------------------------------- 写入事务

def _rollback(writer, regions) -> None:
    """尽力写回全部区域（单个失败不中断），刷新并回读比对。"""
    errors: list[BaseException] = []
    for offset, data in reversed(list(regions)):
        try:
            if _read(writer, offset, len(data)) != data:
                writer.write(offset, data)
        except BaseException as exc:
            errors.append(exc)
    try:
        writer.flush()
    except BaseException as exc:
        errors.append(exc)
    for offset, data in regions:
        try:
            if _read(writer, offset, len(data)) != data:
                errors.append(OSError(f"回滚后字节仍不一致 offset={offset}"))
        except BaseException as exc:
            errors.append(exc)
    if errors:
        raise errors[0]


def _commit(writer, operation, writes, backup, undo, verify) -> None:
    """writes: (offset, data) 列表，None 表示在此处 flush；undo: 写入区原字节。"""
    try:
        _last_backups[writer] = backup
    except TypeError:
        pass  # 写入器不可弱引用/哈希
    try:
        for item in writes:
            if item is None:
                writer.flush()
            else:
                writer.write(*item)
        writer.flush()
        for item in writes:
            if item is not None and _read(writer, item[0], len(item[1])) != item[1]:
                raise OSError(f"写后回读不一致 offset={item[0]}")
        verify()
    except BaseException as error:
        try:
            _rollback(writer, undo)
        except BaseException as rollback_error:
            raise RollbackError(
                f"{operation}: 状态不可恢复——写入失败（{error!r}）且回滚失败（{rollback_error!r}）",
                backup, error, rollback_error) from error
        if not isinstance(error, Exception):
            raise
        raise WriteError(f"{operation}: 写入失败，已恢复原字节: {error!r}",
                         backup, error) from error


def last_backup(writer: DiskWriter) -> PartitionTableBackup | None:
    """本进程内对该写入器最近一次修改前的自动备份。"""
    try:
        return _last_backups.get(writer)
    except TypeError:
        return None


def _stale_gpt_headers(writer, sector_size, total, partitions=()) -> list[int]:
    """写 MBR 时需要清掉的残留 GPT 表头扇区（不碰任何分区内的扇区）。"""
    result = []
    for lba in sorted({1, total - 1}):
        if any(p.start_lba <= lba < p.end_lba for p in partitions):
            continue
        header = _read(writer, lba * sector_size, sector_size)
        if header[:8] != b"EFI PART":
            continue
        size = struct.unpack_from("<I", header, 12)[0]
        if lba == 1 or (92 <= size <= sector_size and zlib.crc32(
                header[:16] + bytes(4) + header[20:size]) == struct.unpack_from("<I", header, 16)[0]):
            result.append(lba)
    return result


def _chs(lba: int) -> bytes:
    cylinder, rest = divmod(lba, 255 * 63)
    if cylinder > 1023:
        return b"\xfe\xff\xff"
    head, sector = divmod(rest, 63)
    return bytes((head, (sector + 1) | ((cylinder >> 2) & 0xC0), cylinder & 0xFF))


def _mbr_entry(start: int, count: int, kind: int, status: int = 0) -> bytes:
    return struct.pack("<B3sB3sII", status, _chs(start), kind,
                       _chs(start + count - 1), start, count)


def _gpt_header(template: bytes, header_size: int, my, alternate, entries_lba, array) -> bytes:
    header = bytearray(template)
    struct.pack_into("<QQ", header, 24, my, alternate)
    struct.pack_into("<Q", header, 72, entries_lba)
    struct.pack_into("<I", header, 88, zlib.crc32(array))
    struct.pack_into("<I", header, 16, 0)
    struct.pack_into("<I", header, 16, zlib.crc32(header[:header_size]))
    return bytes(header)


def create_partition_table(
    writer: DiskWriter, scheme: Literal["mbr", "gpt"], *, sector_size: int = 512,
) -> PartitionTable:
    """新建空分区表（覆盖现有表）；保留 LBA0 偏移 0–445。返回值的 backup 为写前备份。"""
    total = _check_writer(writer, sector_size)
    if scheme not in ("mbr", "gpt"):
        raise ValidationError(f"create_partition_table: 未知 scheme={scheme!r}")
    array_sectors = (GPT_ENTRIES * GPT_ENTRY_SIZE + sector_size - 1) // sector_size
    first, last = 2 + array_sectors, total - array_sectors - 2
    if scheme == "gpt" and first > last:
        raise ValidationError(f"create_partition_table: 镜像过小，无法建立 GPT（{total} 扇区）")

    try:
        old, _, _, old_spans = _parse(writer, sector_size)
        old_scheme = old.scheme
    except PartitionTableError:
        old_scheme, old_spans = None, []

    mbr = bytearray(_read(writer, 0, sector_size))
    mbr[446:510] = bytes(64)
    mbr[510:512] = b"\x55\xaa"
    writes: list = []
    if scheme == "mbr":
        for lba in _stale_gpt_headers(writer, sector_size, total):
            writes.append((lba * sector_size, bytes(sector_size)))
        writes.append((0, bytes(mbr)))
    else:
        mbr[446:462] = struct.pack("<B3sB3sII", 0, b"\x00\x02\x00", 0xEE, b"\xff\xff\xff",
                                   1, min(total - 1, 0xFFFFFFFF))
        array = bytes(GPT_ENTRIES * GPT_ENTRY_SIZE)
        padded = array.ljust(array_sectors * sector_size, b"\0")
        template = bytearray(sector_size)
        struct.pack_into("<8sIIII", template, 0, b"EFI PART", 0x00010000, 92, 0, 0)
        struct.pack_into("<QQ", template, 40, first, last)
        template[56:72] = uuid.uuid4().bytes_le
        struct.pack_into("<II", template, 80, GPT_ENTRIES, GPT_ENTRY_SIZE)
        backup_array = total - 1 - array_sectors
        writes = [
            (backup_array * sector_size, padded),
            ((total - 1) * sector_size,
             _gpt_header(template, 92, total - 1, 1, backup_array, array)),
            None,
            (2 * sector_size, padded),
            (sector_size, _gpt_header(template, 92, 1, total - 1, 2, array)),
            (0, bytes(mbr)),
        ]

    write_spans = [(w[0] // sector_size, len(w[1]) // sector_size) for w in writes if w]
    backup = _make_backup(writer, old_scheme, sector_size, old_spans + write_spans)
    result = []

    def verify():
        table = read_partition_table(writer, sector_size=sector_size)
        if table.scheme != scheme or table.partitions or (
                scheme == "gpt" and not table.primary_backup_consistent):
            raise PartitionTableError("新分区表写后校验失败")
        result.append(table)

    _commit(writer, f"create_partition_table(scheme={scheme})", writes, backup,
            _snapshot(writer, write_spans, sector_size), verify)
    return replace(result[0], backup=backup)


# ---------------------------------------------------------------- 编辑

def _editable(writer, operation, table):
    """载入当前表供修改；检查过期的 table 与 GPT 一致性。"""
    if table is not None and not isinstance(table, PartitionTable):
        raise TypeError(f"{operation}: table 必须是 PartitionTable")
    sector_size = table.sector_size if table is not None else 512
    current, primary, secondary, spans = _parse(writer, sector_size)
    if table is not None and table.fingerprint != current.fingerprint:
        raise ValidationError(f"{operation}: 传入的 table 已过期，请重新读取")
    if current.scheme == "gpt" and not current.primary_backup_consistent:
        raise PartitionTableError(f"{operation}: GPT 主/备表损坏或不一致，拒绝修改")
    return current, primary, secondary, spans


def _find(table, partition_id, operation) -> Partition:
    if not _is_int(partition_id):
        raise TypeError(f"{operation}: partition_id 必须是整数: {partition_id!r}")
    for partition in table.partitions:
        if partition.id == partition_id:
            return partition
    raise ValidationError(f"{operation}: 未知分区号 {partition_id}")


def _check_type(scheme, type_code, type_guid, operation):
    if scheme == "mbr":
        if type_guid is not None:
            raise ValidationError(f"{operation}: MBR 不接受 type_guid")
        if not _is_int(type_code):
            raise TypeError(f"{operation}: MBR 需要整数 type_code，实际 {type_code!r}")
        if not 0 <= type_code <= 255:
            raise ValidationError(f"{operation}: type_code={type_code} 超出 0–255")
        if type_code in (0, 0xEE, *EXTENDED_TYPES):
            raise UnsupportedOperationError(
                f"{operation}: 不支持 type_code=0x{type_code:02X}（空项/GPT 保护/扩展分区）")
        return type_code
    if type_code is not None:
        raise ValidationError(f"{operation}: GPT 不接受 type_code")
    if not isinstance(type_guid, str):
        raise TypeError(f"{operation}: GPT 需要字符串 type_guid，实际 {type_guid!r}")
    try:
        guid = uuid.UUID(type_guid)
    except ValueError as exc:
        raise ValidationError(f"{operation}: 非法 GUID {type_guid!r}") from exc
    if not guid.int:
        raise ValidationError(f"{operation}: 全零 GUID 表示空表项，不可用作类型")
    return guid


def _check_range(table, start_lba, end_lba, operation, skip_id=None) -> None:
    detail = f"{operation}(start_lba={start_lba!r}, end_lba={end_lba!r})"
    if not _is_int(start_lba) or not _is_int(end_lba):
        raise TypeError(f"{detail}: LBA 必须是整数")
    if start_lba < 0 or end_lba <= start_lba or end_lba > table.total_sectors:
        raise ValidationError(f"{detail}: 边界非法或超出镜像（共 {table.total_sectors} 扇区）")
    if start_lba < table.first_usable_lba or end_lba > table.end_usable_lba:
        raise ValidationError(
            f"{detail}: 覆盖分区表保留区，可用范围 [{table.first_usable_lba}, {table.end_usable_lba})")
    if table.scheme == "mbr" and (start_lba > 0xFFFFFFFF or end_lba - start_lba > 0xFFFFFFFF):
        raise ValidationError(f"{detail}: 超出 MBR 32 位范围")
    for p in table.partitions:
        if p.id != skip_id and start_lba < p.end_lba and p.start_lba < end_lba:
            raise ValidationError(f"{detail}: 与分区 {p.id} [{p.start_lba}, {p.end_lba}) 重叠")


def _apply(writer, operation, current, primary, secondary, spans, changes, expected) -> None:
    """changes: {表项下标: 新表项字节}；expected: 修改后应解析出的 (编号, 起, 止, 类型, 活动)。"""
    ss, total = current.sector_size, current.total_sectors
    writes: list = []
    if current.scheme == "mbr":
        sector = bytearray(_read(writer, 0, ss))
        for index, entry in changes.items():
            sector[446 + 16 * index : 462 + 16 * index] = entry
        writes.append((0, bytes(sector)))
    else:
        # 先写备份表并刷新，再写主表：中途断电时至少有一份完整。
        for copy, my, alternate in ((secondary, total - 1, 1), (primary, 1, total - 1)):
            raw = bytearray(copy["raw"])
            size = copy["entry_size"]
            for index, entry in changes.items():
                raw[index * size : (index + 1) * size] = entry
            header = _gpt_header(copy["header"], copy["header_size"], my, alternate,
                                 copy["entries_lba"], raw[: copy["count"] * size])
            writes += [(copy["entries_lba"] * ss, bytes(raw)), (my * ss, header), None]
        writes.pop()

    write_spans = [(w[0] // ss, len(w[1]) // ss) for w in writes if w]
    backup = _make_backup(writer, current.scheme, ss, spans + write_spans)

    def verify():
        table = read_partition_table(writer, sector_size=ss)
        if _summary(table.partitions) != expected or (
                table.scheme == "gpt" and not table.primary_backup_consistent):
            raise PartitionTableError("写后重新解析与预期不符")

    _commit(writer, operation, writes, backup, _snapshot(writer, write_spans, ss), verify)


def _summary(partitions) -> list:
    return sorted((p.id, p.start_lba, p.end_lba, p.type_code, p.type_guid, p.active)
                  for p in partitions)


def _raw_entry(writer, current, primary, index) -> bytearray:
    if current.scheme == "mbr":
        return bytearray(_read(writer, 0, current.sector_size)[446 + 16 * index : 462 + 16 * index])
    size = primary["entry_size"]
    return bytearray(primary["raw"][index * size : (index + 1) * size])


def create_partition(
    writer: DiskWriter, start_lba: int, end_lba: int, *, type_code: int | None = None,
    type_guid: str | None = None, name: str = "", table: PartitionTable | None = None,
) -> Partition:
    """在空表项中新建分区 [start_lba, end_lba)。只写分区表，不格式化。"""
    op = "create_partition"
    current, primary, secondary, spans = _editable(writer, op, table)
    kind = _check_type(current.scheme, type_code, type_guid, op)
    if not isinstance(name, str):
        raise TypeError(f"{op}: name 必须是字符串")
    _check_range(current, start_lba, end_lba, op)
    used = {p.id for p in current.partitions}
    partition_id = next((i for i in range(1, current.max_partitions + 1) if i not in used), None)
    if partition_id is None:
        raise ValidationError(f"{op}: 分区表已满（{current.max_partitions} 项）")
    if current.scheme == "mbr":
        entry = _mbr_entry(start_lba, end_lba - start_lba, kind)
        result = Partition(partition_id, start_lba, end_lba, type_code=kind)
    else:
        encoded = name.encode("utf-16-le")
        if len(encoded) > 72 or "\0" in name:
            raise ValidationError(f"{op}: name 超过 36 个 UTF-16 单元或含 NUL")
        unique = uuid.uuid4()
        entry = (kind.bytes_le + unique.bytes_le
                 + struct.pack("<QQQ", start_lba, end_lba - 1, 0)
                 + encoded.ljust(72, b"\0")).ljust(primary["entry_size"], b"\0")
        result = Partition(partition_id, start_lba, end_lba, type_guid=str(kind),
                           name=name, unique_guid=str(unique))
    _apply(writer, f"{op}(start_lba={start_lba}, end_lba={end_lba})", current, primary,
           secondary, spans, {partition_id - 1: entry},
           _summary(current.partitions + (result,)))
    return result


def delete_partition(
    writer: DiskWriter, partition_id: int, *, table: PartitionTable | None = None,
) -> None:
    """删除分区表项；不擦除分区内数据。"""
    op = "delete_partition"
    current, primary, secondary, spans = _editable(writer, op, table)
    target = _find(current, partition_id, op)
    if target.type_code in EXTENDED_TYPES:
        raise UnsupportedOperationError(f"{op}: 不支持删除扩展分区 {partition_id}")
    size = 16 if current.scheme == "mbr" else primary["entry_size"]
    _apply(writer, f"{op}(partition_id={partition_id})", current, primary, secondary, spans,
           {partition_id - 1: bytes(size)},
           _summary(p for p in current.partitions if p.id != partition_id))


def change_partition_type(
    writer: DiskWriter, partition_id: int, *, type_code: int | None = None,
    type_guid: str | None = None, table: PartitionTable | None = None,
) -> None:
    """只修改类型标识，不转换文件系统。"""
    op = "change_partition_type"
    current, primary, secondary, spans = _editable(writer, op, table)
    target = _find(current, partition_id, op)
    if target.type_code in EXTENDED_TYPES:
        raise UnsupportedOperationError(f"{op}: 不支持修改扩展分区 {partition_id}")
    kind = _check_type(current.scheme, type_code, type_guid, op)
    entry = _raw_entry(writer, current, primary, partition_id - 1)
    if current.scheme == "mbr":
        entry[4] = kind
        updated = replace(target, type_code=kind)
    else:
        entry[:16] = kind.bytes_le
        updated = replace(target, type_guid=str(kind))
    _apply(writer, f"{op}(partition_id={partition_id})", current, primary, secondary, spans,
           {partition_id - 1: bytes(entry)},
           _summary(updated if p.id == partition_id else p for p in current.partitions))


def set_active_partition(
    writer: DiskWriter, partition_id: int, *, table: PartitionTable | None = None,
) -> None:
    """仅 MBR：将指定分区设为唯一活动分区。"""
    op = "set_active_partition"
    current, primary, secondary, spans = _editable(writer, op, table)
    if current.scheme != "mbr":
        raise UnsupportedOperationError(f"{op}(partition_id={partition_id}): GPT 没有活动分区标记")
    if _find(current, partition_id, op).type_code in EXTENDED_TYPES:
        raise UnsupportedOperationError(f"{op}: 扩展分区不能设为活动")
    changes = {}
    for p in current.partitions:
        entry = _raw_entry(writer, current, primary, p.id - 1)
        entry[0] = 0x80 if p.id == partition_id else 0
        changes[p.id - 1] = bytes(entry)
    _apply(writer, f"{op}(partition_id={partition_id})", current, primary, secondary, spans,
           changes, _summary(replace(p, active=p.id == partition_id) for p in current.partitions))


def resize_partition(
    writer: DiskWriter, partition_id: int, start_lba: int, end_lba: int,
    *, table: PartitionTable | None = None,
) -> Partition:
    """仅修改分区表边界，不移动文件系统数据，也不扩展/收缩文件系统。"""
    op = f"resize_partition（{RESIZE_NOTE}）"
    current, primary, secondary, spans = _editable(writer, op, table)
    target = _find(current, partition_id, op)
    if target.type_code in EXTENDED_TYPES:
        raise UnsupportedOperationError(f"{op}: 不支持调整扩展分区 {partition_id}")
    _check_range(current, start_lba, end_lba, op, skip_id=partition_id)
    entry = _raw_entry(writer, current, primary, partition_id - 1)
    if current.scheme == "mbr":
        entry[:] = _mbr_entry(start_lba, end_lba - start_lba, entry[4], entry[0])
    else:
        struct.pack_into("<QQ", entry, 32, start_lba, end_lba - 1)
    updated = replace(target, start_lba=start_lba, end_lba=end_lba)
    _apply(writer, f"{op}(partition_id={partition_id})", current, primary, secondary, spans,
           {partition_id - 1: bytes(entry)},
           _summary(updated if p.id == partition_id else p for p in current.partitions))
    return updated


# ---------------------------------------------------------------- 备份与恢复

def backup_partition_table(
    writer: DiskWriter, *, sector_size: int = 512,
) -> PartitionTableBackup:
    """保存分区表所在扇区的原始字节（MBR 仅 LBA0；GPT 含保护 MBR 与主/备表）。"""
    table, _, _, spans = _parse(writer, sector_size)
    return _make_backup(writer, table.scheme, sector_size, spans)


def restore_partition_table(writer: DiskWriter, backup: PartitionTableBackup) -> None:
    """按原字节写回备份（含 LBA0 引导代码），刷新并强制校验；不通过则回滚并报错。

    校验：回读字节与备份摘要一致、分区表类型与备份一致；GPT 还要求主/备 CRC 有效
    且两份一致。因此备份时已损坏的 GPT 不能恢复成损坏状态。
    """
    op = "restore_partition_table"
    if not isinstance(backup, PartitionTableBackup):
        raise TypeError(f"{op}: backup 必须是 PartitionTableBackup")
    ss = backup.sector_size
    total = _check_writer(writer, ss)
    if backup.size != writer.size:
        raise ValidationError(f"{op}: 备份镜像大小 {backup.size} 与当前 {writer.size} 不符")
    if _digest(backup.regions) != backup.digest or not backup.regions:
        raise ValidationError(f"{op}: 备份内容校验失败")
    for offset, data in backup.regions:
        if offset < 0 or offset % ss or not data or len(data) % ss or offset + len(data) > writer.size:
            raise ValidationError(f"{op}: 备份区域非法 offset={offset}")

    spans = [(o // ss, len(d) // ss) for o, d in backup.regions]
    writes: list = []
    if backup.scheme == "mbr":
        # 备份之后若转成过 GPT，清掉备份未覆盖的残留 GPT 表头。
        saved = dict(backup.regions).get(0, b"")
        parts = [Partition(i + 1, s, s + c) for i, _, k, s, c in _mbr_entries(saved) if k]
        for lba in _stale_gpt_headers(writer, ss, total, parts):
            if not any(a <= lba < a + n for a, n in spans):
                writes.append((lba * ss, bytes(ss)))
    # 从后向前写，LBA0 最后落盘。
    writes += sorted(backup.regions, reverse=True)
    write_spans = [(o // ss, len(d) // ss) for o, d in writes]

    try:
        current, _, _, current_spans = _parse(writer, ss)
        current_scheme = current.scheme
    except PartitionTableError:
        current_scheme, current_spans = None, []
    before = _make_backup(writer, current_scheme, ss, current_spans + write_spans)

    def verify():
        restored = [(o, _read(writer, o, len(d))) for o, d in backup.regions]
        if _digest(restored) != backup.digest:
            raise PartitionTableError("恢复后内容与备份摘要不一致")
        try:
            table = read_partition_table(writer, sector_size=ss)
        except PartitionTableError:
            if backup.scheme is None:
                return
            raise
        if table.scheme != backup.scheme:
            raise PartitionTableError("恢复后分区表类型与备份不符")
        if table.scheme == "gpt" and not (
                table.primary_crc_valid and table.backup_crc_valid
                and table.primary_backup_consistent):
            raise PartitionTableError("恢复后 GPT 主/备表 CRC 无效或不一致")

    _commit(writer, op, writes, before, _snapshot(writer, write_spans, ss), verify)


# ---------------------------------------------------------------- 备份文件

def _backup_path(path, operation: str) -> str:
    if not isinstance(path, (str, os.PathLike)):
        raise TypeError(f"{operation}: path 必须是字符串或 PathLike: {path!r}")
    text = os.fspath(path)
    if not isinstance(text, str):
        raise TypeError(f"{operation}: path 必须是文本路径")
    if _looks_like_device(text):
        raise ValidationError(f"{operation}: 拒绝设备路径 {text!r}")
    return text


def save_partition_table_backup(backup: PartitionTableBackup, path) -> None:
    """写入新文件（已存在则抛 FileExistsError），带 SHA-256 校验和并 fsync。"""
    op = "save_partition_table_backup"
    if not isinstance(backup, PartitionTableBackup):
        raise TypeError(f"{op}: backup 必须是 PartitionTableBackup")
    path = _backup_path(path, op)
    meta = json.dumps({
        "scheme": backup.scheme, "sector_size": backup.sector_size, "size": backup.size,
        "regions": [[o, len(d)] for o, d in backup.regions], "digest": backup.digest,
    }).encode("ascii")
    payload = struct.pack("<I", len(meta)) + meta + b"".join(d for _, d in backup.regions)
    blob = BACKUP_MAGIC + hashlib.sha256(payload).digest() + payload
    if len(blob) > MAX_BACKUP_FILE:
        raise ValidationError(f"{op}: 备份过大 {len(blob)} 字节")
    with open(path, "xb") as handle:
        _require_regular(handle.fileno())
        handle.write(blob)
        handle.flush()
        os.fsync(handle.fileno())


def load_partition_table_backup(path) -> PartitionTableBackup:
    """读取并校验备份文件；任何损坏或篡改（与校验和不符）抛 ValidationError。"""
    op = "load_partition_table_backup"
    path = _backup_path(path, op)
    with open(path, "rb") as handle:
        _require_regular(handle.fileno())
        blob = handle.read(MAX_BACKUP_FILE + 1)
    head = len(BACKUP_MAGIC) + 32
    payload = blob[head:]
    if (len(blob) > MAX_BACKUP_FILE or len(payload) < 4 or not blob.startswith(BACKUP_MAGIC)
            or hashlib.sha256(payload).digest() != blob[len(BACKUP_MAGIC) : head]):
        raise ValidationError(f"{op}: 不是备份文件或校验和不符: {path}")
    try:
        length = struct.unpack_from("<I", payload)[0]
        meta = json.loads(payload[4 : 4 + length].decode("ascii"))
        position, regions = 4 + length, []
        for offset, size in meta["regions"]:
            if not (_is_int(offset) and _is_int(size) and offset >= 0 and size > 0):
                raise ValueError("区域非法")
            regions.append((offset, payload[position : position + size]))
            if len(regions[-1][1]) != size:
                raise ValueError("区域数据不足")
            position += size
        backup = PartitionTableBackup(meta["scheme"], meta["sector_size"], meta["size"],
                                      tuple(regions), meta["digest"])
        ss = backup.sector_size
        if (position != len(payload) or backup.scheme not in (None, "mbr", "gpt")
                or not _is_int(ss) or ss < 512 or ss > 65536 or ss & (ss - 1)
                or not _is_int(backup.size) or _digest(backup.regions) != backup.digest):
            raise ValueError("元数据不一致")
    except (ValueError, TypeError, KeyError, struct.error, RecursionError) as exc:
        raise ValidationError(f"{op}: 备份文件内容非法: {exc}") from exc
    return backup
