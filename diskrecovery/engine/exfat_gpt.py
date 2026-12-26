"""GPT/MBR 分区表与 exFAT 只读解析及恢复模块。

仅使用标准库；任何情况下都不写数据源，也不打开 Windows 设备路径。
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import struct
import sys
import uuid
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterator, Protocol

__all__ = [
    "ExFatGptError", "PartitionTableError", "ExFatFormatError", "RecoveryError",
    "Reader", "BytesReader", "FileReader", "SliceReader",
    "PartitionInfo", "PartitionTable", "parse_partition_table", "open_partition",
    "ExFatBootSector", "ExFatEntry", "ExFatVolume", "main",
]


class ExFatGptError(Exception):
    """模块所有领域异常的基类。"""


class PartitionTableError(ExFatGptError):
    """MBR / GPT 分区表缺失、损坏或校验失败。"""


class ExFatFormatError(ExFatGptError):
    """exFAT 引导扇区或卷结构非法/损坏。"""


class RecoveryError(ExFatGptError):
    """文件读取或恢复失败。"""


# ---------------------------------------------------------------- 读取器

class Reader(Protocol):
    @property
    def size(self) -> int: ...
    def read(self, offset: int, length: int) -> bytes: ...


def _check_range(offset: int, length: int) -> None:
    if offset < 0 or length < 0:
        raise ValueError(f"offset/length 不能为负数: offset={offset}, length={length}")


class BytesReader:
    def __init__(self, data: bytes | bytearray | memoryview) -> None:
        self._data = memoryview(data).cast("B")

    @property
    def size(self) -> int:
        return len(self._data)

    def read(self, offset: int, length: int) -> bytes:
        _check_range(offset, length)
        return bytes(self._data[offset:offset + length])


class FileReader:
    def __init__(self, path: str | os.PathLike[str]) -> None:
        text = os.fsdecode(os.fspath(path))
        if text.replace("/", "\\").startswith(("\\\\.\\", "\\\\?\\")):
            raise ValueError(f"拒绝打开设备路径: {text}")
        self._file = open(path, "rb")
        info = os.fstat(self._file.fileno())
        if not stat.S_ISREG(info.st_mode):
            self._file.close()
            raise ValueError(f"只支持常规文件: {text}")
        self._size = info.st_size

    @property
    def size(self) -> int:
        return self._size

    def read(self, offset: int, length: int) -> bytes:
        _check_range(offset, length)
        length = min(length, max(0, self._size - offset))
        if not length:
            return b""
        self._file.seek(offset)
        return self._file.read(length)

    def close(self) -> None:
        self._file.close()

    def __enter__(self) -> "FileReader":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


class SliceReader:
    def __init__(self, reader: Reader, offset: int, length: int) -> None:
        _check_range(offset, length)
        self._reader = reader
        self._offset = offset
        self._size = max(0, min(length, reader.size - offset))

    @property
    def size(self) -> int:
        return self._size

    def read(self, offset: int, length: int) -> bytes:
        _check_range(offset, length)
        length = min(length, max(0, self._size - offset))
        if not length:
            return b""
        return self._reader.read(self._offset + offset, length)


# ---------------------------------------------------------------- 分区表

_EXTENDED_TYPES = {0x05, 0x0F, 0x85}
_MAX_EBR_STEPS = 1024
_MAX_GPT_ARRAY = 4 * 1024 * 1024


@dataclass(frozen=True)
class PartitionInfo:
    index: int
    scheme: str
    kind: str
    start_lba: int
    end_lba: int
    sector_count: int
    offset_bytes: int
    size_bytes: int
    type_guid: str | None
    unique_guid: str | None
    mbr_type: int | None
    bootable: bool
    attributes: int
    name: str


@dataclass(frozen=True)
class PartitionTable:
    scheme: str
    sector_size: int
    source: str
    disk_guid: str | None
    first_usable_lba: int | None
    last_usable_lba: int | None
    partitions: tuple[PartitionInfo, ...]
    warnings: tuple[str, ...]


def _mbr_entry(sector: bytes, slot: int) -> tuple[int, int, int, int]:
    """返回 (status, type, start_lba, sector_count)。"""
    base = 446 + slot * 16
    start, count = struct.unpack_from("<II", sector, base + 8)
    return sector[base], sector[base + 4], start, count


def _mbr_partition(index: int, kind: str, start: int, count: int,
                   part_type: int, status: int, sector_size: int) -> PartitionInfo:
    return PartitionInfo(
        index=index, scheme="MBR", kind=kind, start_lba=start,
        end_lba=start + count - 1, sector_count=count,
        offset_bytes=start * sector_size, size_bytes=count * sector_size,
        type_guid=None, unique_guid=None, mbr_type=part_type,
        bootable=status == 0x80, attributes=0, name="")


def _parse_mbr(reader: Reader, sector0: bytes, sector_size: int) -> PartitionTable:
    partitions: list[PartitionInfo] = []
    warnings: list[str] = []
    logical_index = 5
    for slot in range(4):
        status, part_type, start, count = _mbr_entry(sector0, slot)
        if part_type == 0 or count == 0:
            continue
        if start == 0:
            warnings.append(f"MBR 表项 {slot + 1} 起始 LBA 为 0，已跳过")
            continue
        extended = part_type in _EXTENDED_TYPES
        partitions.append(_mbr_partition(
            slot + 1, "extended" if extended else "primary",
            start, count, part_type, status, sector_size))
        if not extended:
            continue

        current = start
        visited: set[int] = set()
        while True:
            if current in visited:
                warnings.append(f"EBR 链成环 (LBA {current})")
                break
            if len(visited) >= _MAX_EBR_STEPS:
                warnings.append(f"EBR 链超过 {_MAX_EBR_STEPS} 步，已终止")
                break
            if current * sector_size + 512 > reader.size:
                warnings.append(f"EBR 超出数据源 (LBA {current})")
                break
            visited.add(current)
            ebr = reader.read(current * sector_size, 512)
            if len(ebr) < 512 or ebr[510:512] != b"\x55\xaa":
                warnings.append(f"EBR 签名无效 (LBA {current})")
                break
            status0, type0, start0, count0 = _mbr_entry(ebr, 0)
            if type0 and type0 not in _EXTENDED_TYPES and count0 > 0:
                partitions.append(_mbr_partition(
                    logical_index, "logical", current + start0, count0,
                    type0, status0, sector_size))
                logical_index += 1
            _, type1, start1, _ = _mbr_entry(ebr, 1)
            if type1 in _EXTENDED_TYPES and start1 > 0:
                current = start + start1
            else:
                break
    return PartitionTable("MBR", sector_size, "mbr", None, None, None,
                          tuple(partitions), tuple(warnings))


def _guid(raw: bytes) -> str:
    return str(uuid.UUID(bytes_le=bytes(raw)))


def _parse_gpt(reader: Reader, header_lba: int, sector_size: int,
               source: str, inherited: list[str]) -> PartitionTable:
    total = reader.size // sector_size
    header = reader.read(header_lba * sector_size, sector_size)
    if len(header) < 92 or header[:8] != b"EFI PART":
        raise PartitionTableError("GPT 签名无效")
    header_size, header_crc, reserved = struct.unpack_from("<III", header, 12)
    if not 92 <= header_size <= sector_size or header_size > len(header):
        raise PartitionTableError(f"GPT header_size 非法: {header_size}")
    if reserved:
        raise PartitionTableError("GPT 保留字段非 0")
    zeroed = header[:16] + b"\0\0\0\0" + header[20:header_size]
    if zlib.crc32(zeroed) & 0xFFFFFFFF != header_crc:
        raise PartitionTableError("GPT 头 CRC32 不匹配")
    my_lba, _, first_usable, last_usable = struct.unpack_from("<QQQQ", header, 24)
    if my_lba != header_lba:
        raise PartitionTableError(f"GPT my_lba={my_lba} 与位置 {header_lba} 不符")
    if not first_usable <= last_usable < total:
        raise PartitionTableError("GPT 可用 LBA 范围非法")
    entries_lba, count, entry_size, array_crc = struct.unpack_from("<QIII", header, 72)
    array_bytes = count * entry_size
    if (count < 1 or not 128 <= entry_size <= 4096 or entry_size % 8
            or array_bytes > _MAX_GPT_ARRAY):
        raise PartitionTableError(f"GPT 分区项数组参数非法: {count} x {entry_size}")
    if entries_lba * sector_size + array_bytes > reader.size:
        raise PartitionTableError("GPT 分区项数组超出数据源")
    raw = reader.read(entries_lba * sector_size, array_bytes)
    if len(raw) != array_bytes or zlib.crc32(raw) & 0xFFFFFFFF != array_crc:
        raise PartitionTableError("GPT 分区项数组 CRC32 不匹配")

    partitions: list[PartitionInfo] = []
    warnings = list(inherited)
    for i in range(count):
        entry = raw[i * entry_size:i * entry_size + 128]
        if entry[:16] == bytes(16):
            continue
        start, end, attributes = struct.unpack_from("<QQQ", entry, 32)
        if start == 0 or end < start:
            warnings.append(f"GPT 分区项 {i + 1} 的 LBA 范围非法，已跳过")
            continue
        if end >= total:
            warnings.append(f"GPT 分区项 {i + 1} 超出数据源末尾")
        name = entry[56:128].decode("utf-16-le", "replace").split("\0", 1)[0]
        sectors = end - start + 1
        partitions.append(PartitionInfo(
            index=i + 1, scheme="GPT", kind="gpt", start_lba=start, end_lba=end,
            sector_count=sectors, offset_bytes=start * sector_size,
            size_bytes=sectors * sector_size, type_guid=_guid(entry[:16]),
            unique_guid=_guid(entry[16:32]), mbr_type=None, bootable=False,
            attributes=attributes, name=name))
    return PartitionTable("GPT", sector_size, source, _guid(header[56:72]),
                          first_usable, last_usable,
                          tuple(partitions), tuple(warnings))


def parse_partition_table(reader: Reader, sector_size: int = 512) -> PartitionTable:
    if sector_size not in (512, 4096):
        raise ValueError(f"sector_size 只支持 512 或 4096: {sector_size}")
    if reader.size < sector_size:
        raise PartitionTableError("数据源不足一个扇区")
    sector0 = reader.read(0, sector_size)
    if len(sector0) < 512 or sector0[510:512] != b"\x55\xaa":
        raise PartitionTableError("缺少 MBR 签名 55 AA")
    entries = [_mbr_entry(sector0, slot) for slot in range(4)]
    if not any(e[1] == 0xEE and e[3] > 0 for e in entries):
        return _parse_mbr(reader, sector0, sector_size)
    try:
        return _parse_gpt(reader, 1, sector_size, "primary_gpt", [])
    except PartitionTableError as primary_error:
        last = reader.size // sector_size - 1
        if last <= 1:
            raise
        warning = f"主 GPT 无效（{primary_error}），尝试备份 GPT"
        try:
            return _parse_gpt(reader, last, sector_size, "backup_gpt", [warning])
        except PartitionTableError as backup_error:
            raise PartitionTableError(
                f"主 GPT 与备份 GPT 均无效: {primary_error}; {backup_error}"
            ) from backup_error


def open_partition(reader: Reader, partition: PartitionInfo) -> SliceReader:
    return SliceReader(reader, partition.offset_bytes, partition.size_bytes)


# ---------------------------------------------------------------- exFAT

_EOC = 0xFFFFFFFF
_IO_CHUNK = 65536
_MAX_DIR_BYTES = 256 * 1024 * 1024  # exFAT 规定的目录上限
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL",
                   *(f"COM{i}" for i in range(1, 10)),
                   *(f"LPT{i}" for i in range(1, 10))}


@dataclass(frozen=True)
class ExFatBootSector:
    partition_offset: int
    volume_length: int
    fat_offset: int
    fat_length: int
    cluster_heap_offset: int
    cluster_count: int
    root_dir_cluster: int
    volume_serial: int
    fs_revision: tuple[int, int]
    volume_flags: int
    bytes_per_sector: int
    sectors_per_cluster: int
    bytes_per_cluster: int
    number_of_fats: int


@dataclass(frozen=True)
class ExFatEntry:
    name: str
    path: str
    is_dir: bool
    deleted: bool
    size: int
    valid_data_length: int
    first_cluster: int
    no_fat_chain: bool
    attributes: int
    recovery_quality: str


def _parse_boot(reader: Reader) -> ExFatBootSector:
    if reader.size < 512:
        raise ExFatFormatError("数据源小于 512 字节")
    b = reader.read(0, 512)
    if len(b) < 512 or b[3:11] != b"EXFAT   ":
        raise ExFatFormatError("不是 exFAT 卷")
    if b[510:512] != b"\x55\xaa":
        raise ExFatFormatError("引导扇区签名无效")
    bps_shift, spc_shift, fats = b[108], b[109], b[110]
    if not 9 <= bps_shift <= 12:
        raise ExFatFormatError(f"BytesPerSectorShift 非法: {bps_shift}")
    if spc_shift > 25 - bps_shift:
        raise ExFatFormatError(f"SectorsPerClusterShift 非法: {spc_shift}")
    if fats not in (1, 2):
        raise ExFatFormatError(f"NumberOfFats 非法: {fats}")
    partition_offset, volume_length = struct.unpack_from("<QQ", b, 64)
    fat_offset, fat_length, heap, clusters, root, serial = struct.unpack_from("<6I", b, 80)
    minor, major, flags = b[104], b[105], struct.unpack_from("<H", b, 106)[0]
    bps, spc = 1 << bps_shift, 1 << spc_shift
    if not 1 <= clusters <= 0xFFFFFFF5:
        raise ExFatFormatError(f"ClusterCount 非法: {clusters}")
    if fat_offset < 24 or fat_length < 1 or heap < fat_offset + fat_length * fats:
        raise ExFatFormatError("FAT / 簇堆布局非法")
    if not 2 <= root < clusters + 2:
        raise ExFatFormatError(f"根目录簇号非法: {root}")
    if ((fat_offset + fat_length) * bps > reader.size or heap * bps >= reader.size
            or volume_length < heap + clusters * spc):
        raise ExFatFormatError("卷结构超出数据源或 VolumeLength 过小")
    return ExFatBootSector(partition_offset, volume_length, fat_offset, fat_length,
                           heap, clusters, root, serial, (major, minor), flags,
                           bps, spc, bps * spc, fats)


class ExFatVolume:
    def __init__(self, reader: Reader) -> None:
        self._reader = reader
        self._boot = _parse_boot(reader)
        b = self._boot
        # VolumeFlags.ActiveFat 只在存在两份 FAT 时有意义（同时决定活动位图）
        self._active = b.volume_flags & 1 if b.number_of_fats == 2 else 0
        self._fat_base = (b.fat_offset + self._active * b.fat_length) * b.bytes_per_sector
        self._label = ""
        self._bitmap_length = 0
        self._bitmap_clusters: list[int] = []
        self._bitmap_cache: tuple[int, bytes] = (-1, b"")
        self._has_bitmap = False
        self._scan_root_metadata()

    @property
    def boot(self) -> ExFatBootSector:
        return self._boot

    @property
    def volume_label(self) -> str:
        return self._label

    @property
    def has_bitmap(self) -> bool:
        return self._has_bitmap

    # ---- 簇、FAT、位图

    def _valid(self, cluster: int) -> bool:
        return 2 <= cluster < self._boot.cluster_count + 2

    def _require_cluster(self, cluster: int) -> None:
        if not self._valid(cluster):
            raise ValueError(f"簇号越界: {cluster}")

    def cluster_to_offset(self, cluster: int) -> int:
        self._require_cluster(cluster)
        b = self._boot
        return (b.cluster_heap_offset * b.bytes_per_sector
                + (cluster - 2) * b.bytes_per_cluster)

    def read_fat_entry(self, cluster: int) -> int:
        self._require_cluster(cluster)
        b = self._boot
        if cluster * 4 + 4 > b.fat_length * b.bytes_per_sector:
            return _EOC  # FAT 过短：不能把簇堆数据当成 FAT
        raw = self._reader.read(self._fat_base + cluster * 4, 4)
        return struct.unpack("<I", raw)[0] if len(raw) == 4 else _EOC

    def _bitmap_byte(self, index: int) -> int | None:
        if not 0 <= index < self._bitmap_length:
            return None
        bpc = self._boot.bytes_per_cluster
        number, inside = divmod(index, bpc)
        if number >= len(self._bitmap_clusters):
            return None
        unit = min(4096, bpc)  # 缓存一页；簇大小是页大小的整数倍，页不跨簇
        page, pos = divmod(index, unit)
        if page != self._bitmap_cache[0]:
            offset = self.cluster_to_offset(self._bitmap_clusters[number]) + inside - pos
            self._bitmap_cache = (page, self._reader.read(offset, unit))
        data = self._bitmap_cache[1]
        return data[pos] if pos < len(data) else None

    def is_cluster_allocated(self, cluster: int) -> bool | None:
        self._require_cluster(cluster)
        if not self._has_bitmap:
            return None
        byte = self._bitmap_byte((cluster - 2) // 8)
        if byte is None:
            return None
        return bool(byte & (1 << ((cluster - 2) % 8)))

    def _fat_chain(self, first: int, limit: int, zero_fallback: bool = False) -> Iterator[int]:
        """沿 FAT 链惰性产出至多 limit 个簇；zero_fallback 时遇 0 项按连续簇推断。"""
        current, produced, contiguous = first, 0, False
        visited: set[int] = set()
        while produced < limit and self._valid(current) and current not in visited:
            yield current
            visited.add(current)
            produced += 1
            if produced >= limit:
                return
            if not contiguous:
                following = self.read_fat_entry(current)
                if following == 0 and zero_fallback:
                    contiguous = True
                else:
                    current = following  # EOC/坏簇/非法值由循环条件终止
                    continue
            current += 1

    def iter_entry_clusters(self, entry: ExFatEntry) -> Iterator[int]:
        if entry.size <= 0 or not self._valid(entry.first_cluster):
            return
        bpc = self._boot.bytes_per_cluster
        needed = (entry.size + bpc - 1) // bpc
        first = entry.first_cluster
        if entry.no_fat_chain:
            yield from range(first, min(first + needed, self._boot.cluster_count + 2))
        else:
            yield from self._fat_chain(first, needed, entry.deleted)

    def _quality(self, entry: ExFatEntry) -> str:
        if not entry.deleted:
            return "normal"
        if entry.size == 0:
            return "good"
        if not self._valid(entry.first_cluster):
            return "unrecoverable"
        if not self._has_bitmap:
            return "unknown"
        bpc = self._boot.bytes_per_cluster
        needed = (entry.size + bpc - 1) // bpc
        total = free = used = 0
        unknown_at = -2
        for cluster in self.iter_entry_clusters(entry):
            total += 1
            state = self.is_cluster_allocated(cluster)
            if state is False:
                free += 1
            elif state is True:
                used += 1
            elif cluster == unknown_at + 1:
                break  # 连续簇已越出位图可读范围，结论已定；避免按伪造的超大长度逐簇扫描
            else:
                unknown_at = cluster
        if total == 0:
            return "unrecoverable"
        if free == needed:
            return "good"
        if free == 0 and used == total:
            return "overwritten"
        if 0 < free < needed:
            return "partial"
        return "unknown"

    # ---- 目录

    def _records(self, clusters: Iterator[int]) -> Iterator[bytes]:
        """把目录簇序列拆成 32 字节项，遇结束标记或读取不足即停。"""
        bpc = self._boot.bytes_per_cluster
        budget = _MAX_DIR_BYTES
        for cluster in clusters:
            base = self.cluster_to_offset(cluster)
            for start in range(0, bpc, _IO_CHUNK):
                want = min(_IO_CHUNK, bpc - start, budget)
                if want <= 0:
                    return
                data = self._reader.read(base + start, want)
                budget -= want
                for pos in range(0, len(data) - 31, 32):
                    record = data[pos:pos + 32]
                    if record[0] == 0:
                        return
                    yield record
                if len(data) < want:
                    return

    def _root_clusters(self) -> Iterator[int]:
        return self._fat_chain(self._boot.root_dir_cluster, self._boot.cluster_count)

    def _scan_root_metadata(self) -> None:
        bitmaps: list[tuple[int, int, int]] = []
        for record in self._records(self._root_clusters()):
            if record[0] == 0x83:
                count = min(record[1], 11)
                self._label = record[2:2 + count * 2].decode("utf-16-le", "replace")
            elif record[0] == 0x81:
                first, length = struct.unpack_from("<IQ", record, 20)
                bitmaps.append((record[1] & 1, first, length))
        if not bitmaps:
            return
        _, first, length = next(
            (item for item in bitmaps if item[0] == self._active), bitmaps[0])
        if not self._valid(first):
            return
        bpc = self._boot.bytes_per_cluster
        useful = min(length, (self._boot.cluster_count + 7) // 8)
        self._bitmap_clusters = list(self._fat_chain(first, (useful + bpc - 1) // bpc))
        self._bitmap_length = length
        self._has_bitmap = True

    def _entry_sets(self, records: Iterator[bytes]) -> Iterator[list[bytes]]:
        window: list[bytes] = []

        def fill(count: int) -> bool:
            while len(window) < count:
                record = next(records, None)
                if record is None:
                    return False
                window.append(record)
            return True

        while fill(1):
            kind = window[0][0]
            if kind in (0x85, 0x05):
                secondary = window[0][1]
                if 2 <= secondary <= 18 and fill(secondary + 1):
                    in_use = kind & 0x80
                    stream = window[1]
                    if (stream[0] == (0x40 | in_use)
                            and all(window[i][0] == (0x41 | in_use)
                                    for i in range(2, secondary + 1))
                            and 1 <= stream[3] <= (secondary - 1) * 15):
                        yield window[:secondary + 1]
                        del window[:secondary + 1]
                        continue
            del window[0]

    def _children(self, records: Iterator[bytes], parent_path: str,
                  parent_deleted: bool) -> Iterator[ExFatEntry]:
        for items in self._entry_sets(records):
            primary, stream = items[0], items[1]
            attributes = struct.unpack_from("<H", primary, 4)[0]
            valid_length = struct.unpack_from("<Q", stream, 8)[0]
            first, size = struct.unpack_from("<IQ", stream, 20)
            raw_name = b"".join(item[2:32] for item in items[2:])[:stream[3] * 2]
            name = raw_name.decode("utf-16-le", "replace")
            values = dict(
                name=name, path=f"{parent_path}/{name}",
                is_dir=bool(attributes & 0x10),
                deleted=parent_deleted or not primary[0] & 0x80,
                size=size, valid_data_length=valid_length, first_cluster=first,
                no_fat_chain=bool(stream[1] & 0x02), attributes=attributes)
            entry = ExFatEntry(recovery_quality="", **values)
            yield ExFatEntry(recovery_quality=self._quality(entry), **values)

    def _dir_clusters(self, entry: ExFatEntry, claimed: set[int]) -> Iterator[int]:
        if entry.size > 0:
            clusters = self.iter_entry_clusters(entry)
        else:  # DataLength 异常为 0：放宽为读 FAT 链（NoFatChain 时仅首簇）
            limit = 1 if entry.no_fat_chain else self._boot.cluster_count
            clusters = self._fat_chain(entry.first_cluster, limit)
        for cluster in clusters:
            # claimed 防止交叉链接的目录被反复扫描；已删除目录不读已被重新分配的簇
            if cluster in claimed or (
                    entry.deleted and self.is_cluster_allocated(cluster) is not False):
                return
            claimed.add(cluster)
            yield cluster

    def list_entries(self, *, include_deleted: bool = True, recursive: bool = True,
                     max_depth: int = 64) -> list[ExFatEntry]:
        result: list[ExFatEntry] = []
        claimed: set[int] = set()

        def root() -> Iterator[int]:
            for cluster in self._root_clusters():
                claimed.add(cluster)
                yield cluster

        visited = {self._boot.root_dir_cluster}
        # 显式栈做先序遍历，避免递归深度限制；根目录深度为 0
        stack = [self._children(self._records(root()), "", False)]
        while stack:
            entry = next(stack[-1], None)
            if entry is None:
                stack.pop()
                continue
            if entry.deleted and not include_deleted:
                continue
            result.append(entry)
            if not (recursive and entry.is_dir and self._valid(entry.first_cluster)
                    and len(stack) - 1 < max_depth
                    and entry.first_cluster not in visited):
                continue
            if entry.deleted and self.is_cluster_allocated(entry.first_cluster) is not False:
                continue
            visited.add(entry.first_cluster)
            stack.append(self._children(
                self._records(self._dir_clusters(entry, claimed)),
                entry.path, entry.deleted))
        return result

    def find_entry(self, path: str, *, include_deleted: bool = True) -> ExFatEntry | None:
        wanted = ("/" + path.strip().strip("/")).casefold()
        found = None
        for entry in self.list_entries(include_deleted=include_deleted):
            if entry.path.casefold() == wanted:
                if not entry.deleted:
                    return entry
                found = found or entry
        return found

    # ---- 读取与恢复

    def _check_readable(self, entry: ExFatEntry, chunk_size: int) -> None:
        if chunk_size <= 0:
            raise ValueError(f"chunk_size 必须大于 0: {chunk_size}")
        if entry.is_dir:
            raise RecoveryError(f"目录不能按文件读取: {entry.path}")

    def _check_locatable(self, entry: ExFatEntry) -> None:
        if entry.size > 0 and not self._valid(entry.first_cluster):
            raise RecoveryError(f"无法定位起始簇 {entry.first_cluster}: {entry.path}")

    def iter_file_chunks(self, entry: ExFatEntry, chunk_size: int = 65536) -> Iterator[bytes]:
        self._check_readable(entry, chunk_size)
        self._check_locatable(entry)
        return self._chunks(entry, chunk_size)

    def _chunks(self, entry: ExFatEntry, chunk_size: int) -> Iterator[bytes]:
        position = 0
        # ValidDataLength 之后的内容按 exFAT 语义读作 0，而不是磁盘残留数据
        valid = min(entry.valid_data_length, entry.size)
        for cluster in self.iter_entry_clusters(entry):
            base = self.cluster_to_offset(cluster)
            if base >= self._reader.size:
                return  # 簇不在数据源内即 EOF，ValidDataLength 之后的补零也到此为止
            inside = 0
            while inside < self._boot.bytes_per_cluster and position < entry.size:
                want = min(chunk_size, self._boot.bytes_per_cluster - inside,
                           (valid if position < valid else entry.size) - position)
                if position < valid:
                    data = self._reader.read(base + inside, want)[:want]
                else:
                    data = bytes(want)
                if data:
                    yield data
                if len(data) < want:
                    return
                inside += want
                position += want
            if position >= entry.size:
                return

    def read_file(self, entry: ExFatEntry, max_bytes: int | None = None) -> bytes:
        if max_bytes is not None:
            if max_bytes < 0:
                raise ValueError("max_bytes 不能为负数")
            if entry.size > max_bytes:
                raise RecoveryError(f"文件大小 {entry.size} 超过上限 {max_bytes}")
        return b"".join(self.iter_file_chunks(entry))

    def recover_file(self, entry: ExFatEntry, output_dir: str | os.PathLike[str], *,
                     preserve_tree: bool = True, chunk_size: int = 65536) -> Path:
        self._check_readable(entry, chunk_size)
        parts = entry.path.lstrip("/").split("/") if preserve_tree else [entry.name]
        # 文件名自身含分隔符时也拒绝，避免被 path 拆成多级目录
        if not parts or any(c in entry.name for c in "/\\"):
            raise RecoveryError(f"非法文件名: {entry.name!r}")
        for part in parts:
            if (not part.rstrip(" .") or any(c in part for c in "/\\\0:")
                    or part.split(".")[0].rstrip(" ").upper() in _RESERVED_NAMES):
                raise RecoveryError(f"非法路径段: {part!r}")
        self._check_locatable(entry)
        try:
            base = Path(output_dir).resolve()
            plain = base / Path(*parts)
            target = plain.resolve()
            if target == base or not target.is_relative_to(base):
                raise RecoveryError(f"路径越出输出目录: {entry.path!r}")
            if plain.is_symlink() or target.exists() or target.is_symlink():
                raise RecoveryError(f"目标已存在，拒绝覆盖: {target}")
            target.parent.mkdir(parents=True, exist_ok=True)
            output = open(target, "xb")
        except (OSError, ValueError) as error:
            raise RecoveryError(f"无法创建目标文件 {entry.path!r}: {error}") from error
        try:
            with output:
                for chunk in self.iter_file_chunks(entry, chunk_size):
                    output.write(chunk)
        except BaseException:
            target.unlink(missing_ok=True)  # 只删除本次独占创建的半成品
            raise
        return target


# ---------------------------------------------------------------- 命令行

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="exfat_gpt.py",
                                     description="GPT/MBR 与 exFAT 只读解析及恢复")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help_text: str, volume: bool) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("image")
        sub.add_argument("--sector-size", type=int, choices=(512, 4096), default=512)
        if volume:
            group = sub.add_mutually_exclusive_group()
            group.add_argument("--partition", type=int, metavar="INDEX")
            group.add_argument("--offset", type=int, metavar="BYTES")
            sub.add_argument("--size", type=int, metavar="BYTES")
        return sub

    add("partitions", "查看分区表", False).add_argument("--json", action="store_true")
    listing = add("list", "列出 exFAT 文件与目录", True)
    for flag in ("--no-deleted", "--no-recursive", "--json"):
        listing.add_argument(flag, action="store_true")
    recover = add("recover", "恢复单个文件", True)
    recover.add_argument("--path", required=True)
    recover.add_argument("--output", required=True)
    recover.add_argument("--deleted-only", action="store_true")
    recover.add_argument("--flat", action="store_true")
    recover.add_argument("--chunk-size", type=int, default=65536)
    return parser


def _run(args: argparse.Namespace, source: Reader) -> int:
    if args.command == "partitions":
        table = parse_partition_table(source, args.sector_size)
        if args.json:
            print(json.dumps(asdict(table)))
        else:
            print(f"{table.scheme} ({table.source}), 扇区 {table.sector_size} 字节")
            for p in table.partitions:
                kind = p.type_guid if p.mbr_type is None else f"0x{p.mbr_type:02X}"
                print(f"{p.index:>3}  {p.kind:<8}  起始 {p.start_lba}  "
                      f"扇区数 {p.sector_count}  {kind}  {p.name}")
            for warning in table.warnings:
                print(f"警告: {warning}", file=sys.stderr)
        return 0

    reader = source
    if args.partition is not None:
        table = parse_partition_table(source, args.sector_size)
        match = next((p for p in table.partitions if p.index == args.partition), None)
        if match is None:
            raise PartitionTableError(f"没有编号为 {args.partition} 的分区")
        reader = open_partition(source, match)
    elif args.offset is not None:
        size = args.size if args.size is not None else max(0, source.size - args.offset)
        reader = SliceReader(source, args.offset, size)
    volume = ExFatVolume(reader)

    if args.command == "list":
        entries = volume.list_entries(include_deleted=not args.no_deleted,
                                      recursive=not args.no_recursive)
        if args.json:
            print(json.dumps([asdict(e) for e in entries]))
        else:
            for e in entries:
                print(f"{'删' if e.deleted else ' '} {'D' if e.is_dir else 'F'} "
                      f"{e.size:>12}  {e.recovery_quality:<13}  {e.path}")
        return 0

    if args.deleted_only:
        wanted = ("/" + args.path.strip().strip("/")).casefold()
        entry = next((e for e in volume.list_entries()
                      if e.deleted and e.path.casefold() == wanted), None)
    else:
        entry = volume.find_entry(args.path)
    if entry is None:
        print(f"错误: 找不到 {args.path}", file=sys.stderr)
        return 1
    print(volume.recover_file(entry, args.output, preserve_tree=not args.flat,
                              chunk_size=args.chunk_size))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "size", None) is not None and args.offset is None:
        parser.error("--size 只能与 --offset 一起使用")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    try:
        with FileReader(args.image) as source:
            return _run(args, source)
    except (ExFatGptError, ValueError, OSError) as error:
        print(f"错误: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
