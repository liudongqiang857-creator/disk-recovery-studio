"""NTFS 只读解析与误删文件恢复。仅使用标准库，绝不写数据源。"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import struct
import sys
from bisect import bisect_right
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Literal, Protocol


class NtfsError(Exception):
    """NTFS 模块所有自定义异常的基类。"""


class NtfsFormatError(NtfsError):
    """引导扇区、MFT 记录、属性结构或数据运行格式损坏/非法。"""


class NtfsUnsupportedError(NtfsError):
    """不支持的操作或数据类型（如读取/恢复压缩文件、加密文件或目录）。"""


class NtfsNotFoundError(NtfsError):
    """指定的 MFT 记录号不存在或无对应有效条目。"""


class NtfsPathError(NtfsError):
    """恢复输出路径不安全。"""


class RecoveryQuality(StrEnum):
    GOOD = "良好"
    PARTIAL = "部分覆盖"
    OVERWRITTEN = "已覆盖"
    UNSUPPORTED = "不支持"
    UNKNOWN = "未知"


LOST_DIR_NAME: str = "丢失目录"
MFT_RECORD_NUMBER: int = 0
ROOT_RECORD_NUMBER: int = 5
BITMAP_RECORD_NUMBER: int = 6
SYSTEM_RECORD_LIMIT: int = 16

_FIXUP_STRIDE = 512  # NTFS 的更新序列固定按 512 字节分段，与物理扇区大小无关
_MAX_DEPTH = 256
_SCAN_WINDOW = 256 * 1024
_MAX_BITMAP = 512 * 1024 * 1024
_READ_FILE_LIMIT = 1 << 30  # read_file 整体载入内存的硬上限，与数据源大小无关


@dataclass(frozen=True)
class BootSector:
    oem_id: bytes
    bytes_per_sector: int
    sectors_per_cluster: int
    cluster_size: int
    total_sectors: int
    total_clusters: int
    mft_lcn: int
    mft_mirror_lcn: int
    mft_record_size: int
    index_block_size: int
    volume_serial: int


@dataclass(frozen=True)
class DataRun:
    lcn: int | None  # None 表示稀疏段
    length: int


@dataclass(frozen=True)
class StandardInfo:
    created_time: datetime | None
    modified_time: datetime | None
    mft_modified_time: datetime | None
    accessed_time: datetime | None
    file_attributes: int


@dataclass(frozen=True)
class FileNameInfo:
    parent_record_number: int
    parent_sequence_number: int
    created_time: datetime | None
    modified_time: datetime | None
    mft_modified_time: datetime | None
    accessed_time: datetime | None
    allocated_size: int
    real_size: int
    flags: int
    namespace: int
    name: str


@dataclass(frozen=True)
class DataAttribute:
    name: str
    non_resident: bool
    flags: int
    compression_unit: int
    real_size: int
    allocated_size: int
    initialized_size: int
    resident_data: bytes | None
    data_runs: tuple[DataRun, ...]


@dataclass(frozen=True)
class FileEntry:
    record_number: int
    sequence_number: int
    parent_record_number: int
    parent_sequence_number: int
    name: str
    path: str
    is_deleted: bool
    is_directory: bool
    size: int
    is_resident: bool
    is_compressed: bool
    is_encrypted: bool
    is_sparse: bool
    quality: RecoveryQuality | None
    standard_info: StandardInfo | None
    file_name_info: FileNameInfo
    data_runs: tuple[DataRun, ...]


@dataclass(frozen=True)
class _Record:
    number: int
    sequence: int
    flags: int
    base_ref: int
    standard_info: StandardInfo | None
    file_name: FileNameInfo | None
    data: DataAttribute | None
    has_attribute_list: bool

    @property
    def is_deleted(self) -> bool:
        return not self.flags & 0x0001

    @property
    def is_directory(self) -> bool:
        return bool(self.flags & 0x0002)


# ---------------------------------------------------------------- 读取器

class ReadOnlyReader(Protocol):
    @property
    def size(self) -> int: ...

    def read(self, offset: int, length: int) -> bytes: ...


def _check_range(offset: int, length: int) -> None:
    if offset < 0 or length < 0:
        raise ValueError("offset 和 length 不能为负数")


class BytesReader:
    def __init__(self, data: bytes | bytearray | memoryview) -> None:
        self._data = bytes(data)

    @property
    def size(self) -> int:
        return len(self._data)

    def read(self, offset: int, length: int) -> bytes:
        _check_range(offset, length)
        if offset >= len(self._data):
            return b""
        return self._data[offset:offset + length]


def _is_device_path(path: str) -> bool:
    return path.replace("/", "\\").startswith(("\\\\.\\", "\\\\?\\", "\\??\\"))


class FileReader:
    def __init__(self, path: str | os.PathLike[str]) -> None:
        text = os.fsdecode(os.fspath(path))
        # abspath 会把 CON/NUL 等设备名变成 \\.\ 形式，打开之前就能拦下
        if _is_device_path(text) or _is_device_path(os.path.abspath(text)):
            raise ValueError(f"拒绝打开设备路径: {text}")
        if not stat.S_ISREG(os.stat(text).st_mode):
            raise ValueError(f"不是普通文件: {text}")
        self._file = open(text, "rb")
        info = os.fstat(self._file.fileno())
        if not stat.S_ISREG(info.st_mode):
            self._file.close()
            raise ValueError(f"不是普通文件: {text}")
        self._size = info.st_size

    @property
    def size(self) -> int:
        return self._size

    def read(self, offset: int, length: int) -> bytes:
        _check_range(offset, length)
        if offset >= self._size or length == 0:
            return b""
        self._file.seek(offset)
        return self._file.read(min(length, self._size - offset))

    def close(self) -> None:
        self._file.close()

    def __enter__(self) -> "FileReader":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


# ---------------------------------------------------------------- 解析工具

def _record_size_from(raw: int, cluster_size: int, what: str) -> int:
    if raw > 0:
        size = raw * cluster_size
    elif raw < 0 and -raw <= 16:
        size = 1 << -raw
    else:
        size = 0
    if not 512 <= size <= 65536 or size % 512:
        raise NtfsFormatError(f"非法的{what}大小编码: {raw}")
    return size


def parse_boot_sector(data: bytes) -> BootSector:
    if len(data) < 512:
        raise NtfsFormatError("引导扇区不足 512 字节")
    oem = bytes(data[3:11])
    if oem != b"NTFS    ":
        raise NtfsFormatError("不是 NTFS 卷（OEM ID 不符）")
    if bytes(data[0x1FE:0x200]) != b"\x55\xaa":
        raise NtfsFormatError("引导扇区缺少 55AA 结束标志")
    bps = struct.unpack_from("<H", data, 0x0B)[0]
    if not 512 <= bps <= 4096 or bps & (bps - 1):
        raise NtfsFormatError(f"非法的每扇区字节数: {bps}")
    spc = data[0x0D]
    if spc not in (1, 2, 4, 8, 16, 32, 64, 128):
        raise NtfsFormatError(f"非法的每簇扇区数: {spc}")
    cluster_size = bps * spc
    total_sectors, mft_lcn, mirror = struct.unpack_from("<QQQ", data, 0x28)
    if total_sectors < spc:
        raise NtfsFormatError("总扇区数非法")
    total_clusters = total_sectors // spc
    if mft_lcn >= total_clusters:
        raise NtfsFormatError("$MFT 起始簇超出卷范围")
    record_size = _record_size_from(struct.unpack_from("<b", data, 0x40)[0], cluster_size, "MFT 记录")
    index_size = _record_size_from(struct.unpack_from("<b", data, 0x44)[0], cluster_size, "索引块")
    serial = struct.unpack_from("<Q", data, 0x48)[0]
    return BootSector(oem, bps, spc, cluster_size, total_sectors, total_clusters,
                      mft_lcn, mirror, record_size, index_size, serial)


def apply_fixup(record: bytes | bytearray, sector_size: int = 512) -> bytes:
    if sector_size < 2:
        raise ValueError("sector_size 必须 >= 2")
    if len(record) < 48 or bytes(record[0:4]) != b"FILE":
        raise NtfsFormatError("不是有效的 FILE 记录")
    usa_offset, usa_count = struct.unpack_from("<HH", record, 4)
    if (usa_count < 1 or usa_offset < 42 or usa_offset + usa_count * 2 > len(record)
            or (usa_count - 1) * sector_size > len(record)):
        raise NtfsFormatError("更新序列数组越界")
    result = bytearray(record)
    usn = bytes(record[usa_offset:usa_offset + 2])
    for i in range(1, usa_count):
        pos = i * sector_size - 2
        if bytes(record[pos:pos + 2]) != usn:
            raise NtfsFormatError(f"第 {i} 个扇区的更新序列号不匹配")
        result[pos:pos + 2] = record[usa_offset + i * 2:usa_offset + i * 2 + 2]
    return bytes(result)


def parse_data_runs(data: bytes) -> list[DataRun]:
    runs: list[DataRun] = []
    pos = 0
    current = 0
    while pos < len(data):
        header = data[pos]
        if header == 0:
            break
        pos += 1
        len_size, off_size = header & 0x0F, header >> 4
        if not 1 <= len_size <= 8 or off_size > 8 or pos + len_size + off_size > len(data):
            raise NtfsFormatError("数据运行编码非法")
        length = int.from_bytes(data[pos:pos + len_size], "little")
        pos += len_size
        if length == 0:
            raise NtfsFormatError("数据运行长度为 0")
        if off_size == 0:
            runs.append(DataRun(None, length))
            continue
        current += int.from_bytes(data[pos:pos + off_size], "little", signed=True)
        pos += off_size
        if current < 0:
            raise NtfsFormatError("数据运行的绝对 LCN 为负")
        runs.append(DataRun(current, length))
    return runs


def filetime_to_datetime(filetime: int) -> datetime | None:
    if filetime <= 0:
        return None
    try:
        return datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=filetime // 10)
    except (OverflowError, ValueError):
        return None


def parse_standard_information(data: bytes) -> StandardInfo:
    if len(data) < 48:
        raise NtfsFormatError("$STANDARD_INFORMATION 过短")
    *times, attributes = struct.unpack_from("<QQQQI", data, 0)
    return StandardInfo(*(filetime_to_datetime(t) for t in times), attributes)


def parse_file_name(data: bytes) -> FileNameInfo:
    if len(data) < 66:
        raise NtfsFormatError("$FILE_NAME 过短")
    parent, c, m, mm, a, allocated, real, flags = struct.unpack_from("<QQQQQQQI", data, 0)
    name_length, namespace = data[0x40], data[0x41]
    end = 66 + name_length * 2
    if end > len(data):
        raise NtfsFormatError("$FILE_NAME 文件名越界")
    name = bytes(data[66:end]).decode("utf-16-le", errors="replace")
    return FileNameInfo(parent & 0xFFFFFFFFFFFF, parent >> 48,
                        filetime_to_datetime(c), filetime_to_datetime(m),
                        filetime_to_datetime(mm), filetime_to_datetime(a),
                        allocated, real, flags, namespace, name)


_RESERVED = {"CON", "PRN", "AUX", "NUL",
             *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def sanitize_path_component(name: str) -> str:
    cleaned = "".join("_" if c in '/\\:*?"<>|' or ord(c) < 32 or "\ud800" <= c <= "\udfff" else c
                      for c in name).rstrip(". ")
    if cleaned in ("", ".", ".."):
        return "_"
    if cleaned.split(".", 1)[0].rstrip(" ").upper() in _RESERVED:
        return "_" + cleaned
    return cleaned


def _namespace_rank(namespace: int) -> int:
    return {1: 0, 3: 1, 0: 2, 2: 3}.get(namespace, 4)


def _parse_record(number: int, raw: bytes, record_size: int) -> _Record | None:
    """解析一条原始 MFT 记录；空槽位或损坏记录返回 None。"""
    if len(raw) < record_size or raw[:4] != b"FILE":
        return None
    try:
        rec = apply_fixup(raw, _FIXUP_STRIDE)
    except NtfsFormatError:
        return None
    sequence = struct.unpack_from("<H", rec, 0x10)[0]
    first, flags, used = struct.unpack_from("<HHI", rec, 0x14)
    base_ref = struct.unpack_from("<Q", rec, 0x20)[0]
    if first < 42 or first >= record_size:
        return None
    limit = record_size if used < first else min(used, record_size)

    standard: StandardInfo | None = None
    file_name: FileNameInfo | None = None
    data: DataAttribute | None = None
    has_list = False
    offset = first
    while offset + 4 <= limit:
        attr_type = struct.unpack_from("<I", rec, offset)[0]
        if attr_type == 0xFFFFFFFF or offset + 16 > limit:
            break
        length = struct.unpack_from("<I", rec, offset + 4)[0]
        if length < 16 or offset + length > limit:
            break
        attr = rec[offset:offset + length]
        offset += length
        if attr_type == 0x20:
            has_list = True
            continue
        if attr_type not in (0x10, 0x30, 0x80):
            continue
        non_resident, name_length = attr[8], attr[9]
        name_offset, attr_flags = struct.unpack_from("<HH", attr, 10)
        if non_resident > 1 or (name_length and name_offset + name_length * 2 > length):
            continue
        if non_resident == 0:
            if length < 24:
                continue
            value_length, value_offset = struct.unpack_from("<IH", attr, 16)
            if value_offset < 24 or value_offset + value_length > length:
                continue
            value = attr[value_offset:value_offset + value_length]
            try:
                if attr_type == 0x10:
                    standard = standard or parse_standard_information(value)
                elif attr_type == 0x30:
                    candidate = parse_file_name(value)
                    if file_name is None or _namespace_rank(candidate.namespace) < _namespace_rank(file_name.namespace):
                        file_name = candidate
                elif name_length == 0 and data is None:
                    data = DataAttribute("", False, attr_flags, 0, value_length, value_length,
                                         value_length, value, ())
            except NtfsFormatError:
                continue
        elif attr_type == 0x80 and name_length == 0 and data is None:
            # 仅取起始 VCN 为 0 的首段；后续段位于扩展记录（不支持）
            if length < 64 or struct.unpack_from("<Q", attr, 16)[0] != 0:
                continue
            runs_offset, unit = struct.unpack_from("<HH", attr, 32)
            allocated, real, initialized = struct.unpack_from("<QQQ", attr, 40)
            runs: tuple[DataRun, ...] = ()
            if 64 <= runs_offset < length:
                try:
                    runs = tuple(parse_data_runs(attr[runs_offset:]))
                except NtfsFormatError:
                    pass  # 保留大小信息，读取时报格式错误，避免静默恢复出空文件
            data = DataAttribute("", True, attr_flags, unit, real, allocated, initialized, None, runs)
    return _Record(number, sequence, flags, base_ref, standard, file_name, data, has_list)


# ---------------------------------------------------------------- 卷

class NtfsVolume:
    def __init__(self, reader: ReadOnlyReader) -> None:
        self._reader = reader
        if reader.size < 512:
            raise NtfsFormatError("数据源小于一个扇区")
        boot = self._boot = parse_boot_sector(reader.read(0, 512))
        cs, rs = boot.cluster_size, boot.mft_record_size
        record = _parse_record(0, reader.read(boot.mft_lcn * cs, rs), rs)
        if record is None or record.data is None:
            raise NtfsFormatError("$MFT 记录损坏或缺少 $DATA")
        data = record.data
        self._mft_resident = data.resident_data
        self._mft_runs: tuple[DataRun, ...] = data.data_runs
        self._starts: list[int] = []
        if self._mft_resident is None:
            if not data.data_runs:
                raise NtfsFormatError("$MFT 数据运行非法")
            total = 0
            for run in data.data_runs:
                if run.lcn is not None and run.lcn + run.length > boot.total_clusters:
                    raise NtfsFormatError("$MFT 数据运行超出卷范围")
                self._starts.append(total * cs)
                total += run.length
            effective = min(data.real_size, total * cs, reader.size)
        else:
            effective = len(self._mft_resident)
        self._count = effective // rs
        self._records: dict[int, _Record | None] = {}
        self._scanned = False
        self._bitmap: bytes | None = None
        self._bitmap_loaded = False

    @property
    def boot_sector(self) -> BootSector:
        return self._boot

    @property
    def mft_runs(self) -> tuple[DataRun, ...]:
        return self._mft_runs

    @property
    def mft_record_count(self) -> int:
        return self._count

    # ---- MFT 访问

    def _read_stream(self, offset: int, length: int) -> bytes:
        if self._mft_resident is not None:
            return self._mft_resident[offset:offset + length]
        cs = self._boot.cluster_size
        parts: list[bytes] = []
        index = bisect_right(self._starts, offset) - 1
        while length > 0 and index < len(self._mft_runs):
            run = self._mft_runs[index]
            within = offset - self._starts[index]
            count = min(length, run.length * cs - within)
            if run.lcn is None:
                chunk = bytes(count)
            else:
                chunk = self._reader.read(run.lcn * cs + within, count)
            parts.append(chunk)
            if len(chunk) < count:
                break
            offset += count
            length -= count
            index += 1
        return b"".join(parts)

    def _load(self, number: int) -> _Record | None:
        if not 0 <= number < self._count:
            return None
        if number not in self._records:
            if self._scanned:
                return None
            rs = self._boot.mft_record_size
            try:
                raw = self._read_stream(number * rs, rs)
            except OSError:
                return None
            self._records[number] = _parse_record(number, raw, rs)
        return self._records[number]

    def _scan(self) -> None:
        if self._scanned:
            return
        rs, cs = self._boot.mft_record_size, self._boot.cluster_size
        window, window_start, number = b"", 0, 0
        while number < self._count:
            offset = number * rs
            if self._mft_resident is None:
                index = bisect_right(self._starts, offset) - 1
                run = self._mft_runs[index]
                end = self._starts[index] + run.length * cs
                if run.lcn is None and offset + rs <= end:
                    number = end // rs  # 整段稀疏的记录直接跳过
                    continue
            if not window_start <= offset <= window_start + len(window) - rs:
                window_start = offset
                try:
                    window = self._read_stream(offset, min(max(_SCAN_WINDOW, rs), self._count * rs - offset))
                except OSError:
                    window = b""
            if offset <= window_start + len(window) - rs:
                start = offset - window_start
                record = _parse_record(number, window[start:start + rs], rs)
                if record is not None:
                    self._records[number] = record
            else:
                self._load(number)
            number += 1
        self._scanned = True

    # ---- 路径与质量

    def _path(self, record: _Record) -> str:
        if record.number == ROOT_RECORD_NUMBER:
            return "/"
        name = record.file_name.name
        lost = f"/{LOST_DIR_NAME}/{name}"
        parts = [name]
        visited = {record.number}
        current = record
        for _ in range(_MAX_DEPTH):
            p_rec = current.file_name.parent_record_number
            p_seq = current.file_name.parent_sequence_number
            if p_rec == ROOT_RECORD_NUMBER:
                return "/" + "/".join(reversed(parts))
            if p_rec in visited:
                return lost
            parent = self._load(p_rec)
            valid = (parent is not None and not parent.base_ref and parent.file_name is not None
                     and parent.is_directory and parent.file_name.name != "")
            if valid and not current.is_deleted and parent.is_deleted:
                valid = False
            if valid and p_seq:
                expected = (p_seq, (p_seq + 1) & 0xFFFF) if parent.is_deleted else (p_seq,)
                valid = parent.sequence in expected
            if not valid:
                return f"/{LOST_DIR_NAME}/" + "/".join(reversed(parts))
            visited.add(p_rec)
            parts.append(parent.file_name.name)
            current = parent
        return lost

    def _load_bitmap(self) -> bytes | None:
        if not self._bitmap_loaded:
            self._bitmap_loaded = True
            record = self._load(BITMAP_RECORD_NUMBER)
            data = record.data if record else None
            if data is not None:
                cs = self._boot.cluster_size
                run_bytes = sum(r.length for r in data.data_runs) * cs
                want = min(data.real_size, (self._boot.total_clusters + 7) // 8,
                           self._reader.size, _MAX_BITMAP,
                           run_bytes if data.non_resident else data.real_size)
                if want > 0 and not data.flags & 0x4001:
                    try:
                        self._bitmap = b"".join(self._iter_data(data, max(cs, 65536), want))
                    except (NtfsError, OSError):
                        self._bitmap = None
        return self._bitmap

    def _deleted_quality(self, data: DataAttribute | None) -> RecoveryQuality:
        if data is None or not data.non_resident or data.real_size == 0:
            return RecoveryQuality.GOOD
        if not data.data_runs:
            return RecoveryQuality.UNKNOWN
        cs = self._boot.cluster_size
        remaining = (data.real_size + cs - 1) // cs
        real_runs: list[tuple[int, int]] = []
        for run in data.data_runs:
            if remaining <= 0:
                break
            count = min(run.length, remaining)
            remaining -= count
            if run.lcn is not None:
                real_runs.append((run.lcn, count))
        # 运行表连已初始化数据都覆盖不全时，不能声称“良好”
        covered = sum(r.length for r in data.data_runs)
        short = covered < (min(data.real_size, data.initialized_size) + cs - 1) // cs
        good = RecoveryQuality.UNKNOWN if short else RecoveryQuality.GOOD
        if not real_runs:
            return good
        bitmap = self._load_bitmap()
        if bitmap is None:
            return RecoveryQuality.UNKNOWN
        limit = min(self._boot.total_clusters, len(bitmap) * 8)
        total = occupied = 0
        for lcn, count in real_runs:
            total += count
            stop = min(lcn + count, limit)
            inside = max(0, stop - lcn)
            occupied += count - inside
            if inside:
                bits = int.from_bytes(bitmap[lcn // 8:(stop + 7) // 8], "little") >> (lcn % 8)
                occupied += (bits & ((1 << inside) - 1)).bit_count()
        if occupied == 0:
            return good
        return RecoveryQuality.PARTIAL if occupied < total else RecoveryQuality.OVERWRITTEN

    def _entry(self, record: _Record) -> FileEntry | None:
        info = record.file_name
        if info is None or record.base_ref:
            return None
        directory = record.is_directory
        data = None if directory else record.data
        attributes = record.standard_info.file_attributes if record.standard_info else 0
        flags = data.flags if data else 0
        compressed = encrypted = sparse = False
        if not directory:
            sparse = bool(flags & 0x8000 or attributes & 0x0200
                          or (data and any(r.lcn is None for r in data.data_runs)))
            # 部分 NTFS 实现给纯稀疏流也写非 0 的压缩单元，故带稀疏标志时不凭它判压缩
            unit = bool(data and data.non_resident and data.compression_unit and not flags & 0x8000)
            compressed = bool(flags & 0x0001 or unit or attributes & 0x0800)
            encrypted = bool(flags & 0x4000 or attributes & 0x4000)
        if directory:
            quality = None
        elif compressed or encrypted:
            quality = RecoveryQuality.UNSUPPORTED
        elif not record.is_deleted:
            quality = RecoveryQuality.GOOD
        elif data is None and record.has_attribute_list:
            quality = RecoveryQuality.UNKNOWN
        else:
            quality = self._deleted_quality(data)
        return FileEntry(
            record.number, record.sequence, info.parent_record_number, info.parent_sequence_number,
            info.name, self._path(record), record.is_deleted, directory,
            data.real_size if data else 0, not (data and data.non_resident),
            compressed, encrypted, sparse, quality, record.standard_info, info,
            data.data_runs if data else ())

    def list_entries(self, *, include_normal: bool = True, include_deleted: bool = True,
                     include_dirs: bool = True, include_system: bool = False) -> list[FileEntry]:
        self._scan()
        result: list[FileEntry] = []
        for number in sorted(self._records):
            record = self._records[number]
            if record is None:
                continue
            if not (include_deleted if record.is_deleted else include_normal):
                continue
            if record.is_directory and not include_dirs:
                continue
            if number < SYSTEM_RECORD_LIMIT and not include_system:
                continue
            entry = self._entry(record)
            if entry is not None:
                result.append(entry)
        return result

    def get_entry(self, record_number: int) -> FileEntry | None:
        record = self._load(record_number)
        return self._entry(record) if record else None

    # ---- 读取与恢复

    def _readable(self, record_number: int) -> tuple[FileEntry, DataAttribute | None]:
        entry = self.get_entry(record_number)
        if entry is None:
            raise NtfsNotFoundError(f"MFT 记录 {record_number} 不存在或无有效条目")
        if entry.is_directory:
            raise NtfsUnsupportedError("目录不支持读取/恢复")
        if entry.is_compressed or entry.is_encrypted:
            raise NtfsUnsupportedError("压缩或加密文件不支持读取/恢复")
        record = self._load(record_number)
        if record.data is None and record.has_attribute_list:
            raise NtfsUnsupportedError("数据属性位于扩展记录（$ATTRIBUTE_LIST），暂不支持")
        return entry, record.data

    def _iter_data(self, data: DataAttribute, chunk_size: int, size: int) -> Iterator[bytes]:
        """产出数据流前 size 字节；size 不超过 data.real_size。"""
        if data.resident_data is not None:
            for start in range(0, size, chunk_size):
                yield data.resident_data[start:min(start + chunk_size, size)]
            return
        cs = self._boot.cluster_size
        total = sum(r.length for r in data.data_runs) * cs
        if data.real_size > total and data.real_size > self._reader.size:
            raise NtfsFormatError("文件大小远超数据运行与卷容量")
        valid = min(size, data.initialized_size)
        position = 0
        for run in data.data_runs:
            if position >= valid:
                break
            count = min(run.length * cs, valid - position)
            for start in range(0, count, chunk_size):
                length = min(chunk_size, count - start)
                if run.lcn is None:
                    yield bytes(length)
                    continue
                offset = run.lcn * cs + start
                if (offset + length > self._reader.size
                        or offset + length > self._boot.total_clusters * cs):
                    raise NtfsFormatError("数据运行指向卷外部")
                chunk = self._reader.read(offset, length)
                if len(chunk) != length:
                    raise NtfsFormatError("读取到的数据短于预期")
                yield chunk
            position += count
        if position < valid:
            raise NtfsFormatError("数据运行不足以覆盖文件内容")
        while position < size:  # initialized_size 之后补零
            length = min(chunk_size, size - position)
            yield bytes(length)
            position += length

    def iter_file_chunks(self, record_number: int, chunk_size: int = 65536) -> Iterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size 必须为正数")
        entry, data = self._readable(record_number)
        if data is None or entry.size == 0:
            return iter(())
        return self._iter_data(data, chunk_size, entry.size)

    def read_file(self, record_number: int, chunk_size: int = 65536) -> bytes:
        if chunk_size <= 0:
            raise ValueError("chunk_size 必须为正数")
        entry, _ = self._readable(record_number)
        if entry.size > _READ_FILE_LIMIT:
            raise NtfsUnsupportedError("文件过大，请使用 iter_file_chunks 或 recover_file")
        return b"".join(self.iter_file_chunks(record_number, chunk_size))

    def recover_file(self, record_number: int, output_dir: str | os.PathLike[str], *,
                     preserve_path: bool = True, chunk_size: int = 65536,
                     on_conflict: Literal["error", "rename"] = "error") -> Path:
        if on_conflict not in ("error", "rename"):
            raise ValueError("on_conflict 只能是 'error' 或 'rename'")
        if chunk_size <= 0:
            raise ValueError("chunk_size 必须为正数")
        entry, _ = self._readable(record_number)
        base = Path(output_dir).resolve()
        base.mkdir(parents=True, exist_ok=True)
        names = entry.path.lstrip("/").split("/") if preserve_path else [entry.name]
        target = base.joinpath(*(sanitize_path_component(n) for n in names))

        def check(path: Path) -> None:
            resolved = path.resolve()
            if resolved == base or not resolved.is_relative_to(base):
                raise NtfsPathError(f"输出路径不安全: {path}")

        check(target)
        if entry.size > shutil.disk_usage(base).free:
            raise NtfsError("输出磁盘剩余空间不足")
        target.parent.mkdir(parents=True, exist_ok=True)
        candidate, index = target, 0
        while True:
            check(candidate)
            # Windows 上以 "xb" 打开同名目录报 PermissionError，故先判断存在性
            if not os.path.lexists(candidate):
                try:
                    output = open(candidate, "xb")
                    break
                except FileExistsError:
                    pass
            if on_conflict == "error":
                raise FileExistsError(f"目标已存在: {candidate}")
            index += 1
            candidate = target.with_name(f"{target.stem}_{index}{target.suffix}")
        try:
            with output:
                for chunk in self.iter_file_chunks(record_number, chunk_size=chunk_size):
                    output.write(chunk)
        except BaseException:
            candidate.unlink(missing_ok=True)
            raise
        return candidate


# ---------------------------------------------------------------- 命令行

def _emit(text: str, stream=None) -> None:
    stream = stream or sys.stdout
    try:
        print(text, file=stream)
    except UnicodeEncodeError:
        encoding = stream.encoding or "ascii"
        print(text.encode(encoding, "replace").decode(encoding), file=stream)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ntfs.py", description="NTFS 只读解析与误删恢复（仅镜像文件）")
    commands = parser.add_subparsers(dest="command", required=True)
    info = commands.add_parser("info", help="查看卷信息")
    info.add_argument("image")
    info.add_argument("--json", action="store_true")
    listing = commands.add_parser("list", help="列出文件与目录")
    listing.add_argument("image")
    group = listing.add_mutually_exclusive_group()
    group.add_argument("--deleted-only", action="store_true")
    group.add_argument("--normal-only", action="store_true")
    listing.add_argument("--include-system", action="store_true")
    listing.add_argument("--json", action="store_true")
    recover = commands.add_parser("recover", help="恢复指定记录号的文件")
    recover.add_argument("image")
    recover.add_argument("--record", type=int, required=True)
    recover.add_argument("--output", required=True)
    recover.add_argument("--flat", action="store_true")
    recover.add_argument("--on-conflict", choices=("error", "rename"), default="error")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    try:
        with FileReader(args.image) as reader:
            volume = NtfsVolume(reader)
            if args.command == "info":
                boot = volume.boot_sector
                values = {key: getattr(boot, key) for key in (
                    "bytes_per_sector", "sectors_per_cluster", "cluster_size", "total_sectors",
                    "total_clusters", "mft_lcn", "mft_record_size")}
                values["mft_record_count"] = volume.mft_record_count
                values["mft_segment_count"] = len(volume.mft_runs) or 1
                values["volume_serial"] = boot.volume_serial
                if args.json:
                    _emit(json.dumps(values))
                else:
                    _emit("\n".join(f"{key}: {value}" for key, value in values.items()))
            elif args.command == "list":
                entries = volume.list_entries(include_normal=not args.deleted_only,
                                              include_deleted=not args.normal_only,
                                              include_system=args.include_system)
                if args.json:
                    keys = ("record_number", "name", "path", "is_deleted", "is_directory",
                            "size", "quality", "is_compressed", "is_encrypted")
                    _emit(json.dumps([{key: getattr(e, key) for key in keys} for e in entries]))
                else:
                    for e in entries:
                        state = "已删除" if e.is_deleted else "正常"
                        kind = "目录" if e.is_directory else "文件"
                        shown = "".join(c if c.isprintable() else "?" for c in e.path)
                        _emit(f"{e.record_number}\t{state}\t{kind}\t{e.size}\t{e.quality or '-'}\t{shown}")
            else:
                _emit(str(volume.recover_file(args.record, args.output, preserve_path=not args.flat,
                                              on_conflict=args.on_conflict)))
    except (NtfsError, OSError, ValueError) as exc:
        _emit(f"错误: {exc}", sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
