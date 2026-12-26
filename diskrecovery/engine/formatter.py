"""在磁盘镜像的单个空分区上创建 FAT32 / exFAT 文件系统。

只接受 partition_edit 的认证写入器（MemoryWriter、FileImageWriter 及其子类），
本模块不接收路径、不打开任何文件或设备。分区内只要有一个非零字节就拒绝格式化。
NTFS 未实现。
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from typing import Literal

from . import partition_edit
from .partition_edit import DiskWriter


class FormatError(Exception):
    """本模块异常基类。"""


class UnsupportedFormatError(FormatError, ValueError):
    """不支持的文件系统类型（未写入）。"""


@dataclass(frozen=True)
class FormatResult:
    filesystem: str
    start_lba: int
    sector_count: int
    sector_size: int
    volume_serial: int
    written_ranges: tuple[tuple[int, int], ...]  # (镜像内字节偏移, 长度)


DEFAULT_LABEL = "NO NAME"
_CHUNK = 1 << 20

FAT32_RESERVED = 32
FAT32_FATS = 2
FAT32_MIN_CLUSTERS = 65525
FAT32_MAX_CLUSTERS = 0x0FFFFFF5
_FAT32_BAD_LABEL = '"*+,./:;<=>?[\\]|'

EXFAT_FAT_OFFSET = 128
EXFAT_MAX_CLUSTERS = 0xFFFFFFF5
_EXFAT_BAD_LABEL = '"*/:<>?\\|'


def _ceil(a: int, b: int) -> int:
    return (a + b - 1) // b


def _pad(data: bytes, unit: int) -> bytes:
    return data.ljust(_ceil(len(data), unit) * unit, b"\0")


# ---------------------------------------------------------------- FAT32

def _fat32_label(label: str) -> bytes | None:
    """返回 11 字节卷标；默认卷标返回 None（根目录不建卷标项）。"""
    text = label.rstrip(" ")
    if not text or text.upper() == DEFAULT_LABEL:
        return None
    if (not text.isascii() or len(text) > 11 or text[0] == " "
            or any(c < " " or c == "\x7f" or c in _FAT32_BAD_LABEL for c in text)):
        raise ValueError(f"非法 FAT32 卷标（最多 11 个 ASCII 字符）: {label!r}")
    return text.upper().encode("ascii").ljust(11, b" ")


def _build_fat32(start_lba, sectors, ss, label, serial) -> list[tuple[int, bytes]]:
    """返回 (分区内扇区号, 数据) 写入列表，主引导扇区排最后。"""
    if ss != 512:
        raise ValueError("FAT32 仅支持 512 字节扇区")
    if sectors > 0xFFFFFFFF or start_lba > 0xFFFFFFFF:
        raise ValueError("超出 FAT32 的 32 位扇区范围")
    name = _fat32_label(label)
    # 微软推荐的簇大小分档（512 字节扇区）
    for limit, spc in ((532480, 1), (16777216, 8), (33554432, 16), (67108864, 32)):
        if sectors <= limit:
            break
    else:
        spc = 64
    # fatgen103 的 FAT 长度公式（结果足够大，可能略有富余）
    spf = _ceil(max(sectors - FAT32_RESERVED, 0), (256 * spc + FAT32_FATS) // 2)
    data_start = FAT32_RESERVED + FAT32_FATS * spf
    clusters = max(sectors - data_start, 0) // spc
    if not FAT32_MIN_CLUSTERS <= clusters <= FAT32_MAX_CLUSTERS:
        raise ValueError(f"分区大小不适合 FAT32：簇数 {clusters}，须至少 {FAT32_MIN_CLUSTERS}")

    boot = bytearray(ss)
    boot[:3] = b"\xeb\x58\x90"
    boot[3:11] = b"MSWIN4.1"
    struct.pack_into("<HBHB", boot, 11, ss, spc, FAT32_RESERVED, FAT32_FATS)
    struct.pack_into("<BHHHII", boot, 21, 0xF8, 0, 63, 255, start_lba, sectors)
    # FATSz32, ExtFlags, FSVer, RootClus, FSInfo, BkBootSec
    struct.pack_into("<IHHIHH", boot, 36, spf, 0, 0, 2, 1, 6)
    struct.pack_into("<BBBI", boot, 64, 0x80, 0, 0x29, serial)
    boot[71:82] = name or DEFAULT_LABEL.encode("ascii").ljust(11, b" ")
    boot[82:90] = b"FAT32   "
    boot[90:93] = b"\xf4\xeb\xfd"  # 不可引导：hlt 循环
    boot[510:512] = b"\x55\xaa"

    info = bytearray(ss)
    struct.pack_into("<I", info, 0, 0x41615252)
    struct.pack_into("<III", info, 484, 0x61417272, clusters - 1, 3)
    struct.pack_into("<I", info, 508, 0xAA550000)
    third = bytearray(ss)
    third[510:512] = b"\x55\xaa"

    fat = _pad(struct.pack("<III", 0x0FFFFFF8, 0x0FFFFFFF, 0x0FFFFFFF), ss)
    root = bytearray(spc * ss)
    if name:
        root[:11] = name
        root[11] = 0x08  # ATTR_VOLUME_ID
    rest = bytes(info) + bytes(third)
    return [
        (FAT32_RESERVED, fat),
        (FAT32_RESERVED + spf, fat),
        (data_start, bytes(root)),
        (6, bytes(boot) + rest),
        (1, rest),
        (0, bytes(boot)),
    ]


# ---------------------------------------------------------------- exFAT

def _exfat_label(label: str) -> bytes | None:
    if not label or label == DEFAULT_LABEL:
        return None
    if any(c < " " or c in _EXFAT_BAD_LABEL or "\ud800" <= c <= "\udfff" for c in label):
        raise ValueError(f"非法 exFAT 卷标: {label!r}")
    encoded = label.encode("utf-16-le")
    if len(encoded) > 22:
        raise ValueError(f"exFAT 卷标超过 11 个 UTF-16 单元: {label!r}")
    return encoded


def _upcase_table() -> bytes:
    """按本机 Unicode 数据生成压缩大写表（0xFFFF, n 表示 n 个恒等映射）。"""
    mapping = []
    for code in range(0x10000):
        upper = chr(code).upper() if not 0xD800 <= code <= 0xDFFF else chr(code)
        mapping.append(ord(upper) if len(upper) == 1 and ord(upper) < 0xFFFF else code)
    out = mapping[:128]  # 规范强制的前 128 项，不压缩
    code = 128
    while code < 0x10000:
        end = code
        while end < 0x10000 and mapping[end] == end:
            end += 1
        if end - code > 2 or end == 0x10000:
            out += (0xFFFF, end - code)
            code = end
        else:
            out.append(mapping[code])
            code += 1
    return struct.pack(f"<{len(out)}H", *out)


def _checksum32(data: bytes, skip=()) -> int:
    value = 0
    for index, byte in enumerate(data):
        if index not in skip:
            value = (((value & 1) << 31) + (value >> 1) + byte) & 0xFFFFFFFF
    return value


def _build_exfat(start_lba, sectors, ss, label, serial) -> list[tuple[int, bytes]]:
    if not 512 <= ss <= 4096:
        raise ValueError("exFAT 仅支持 512–4096 字节扇区")
    name = _exfat_label(label)
    volume = sectors * ss
    if volume < 1 << 20:
        raise ValueError("exFAT 卷至少 1 MiB")
    if sectors >= 1 << 64 or start_lba >= 1 << 64:
        raise ValueError("超出 exFAT 的 64 位扇区范围")
    cluster_bytes = 4096 if volume <= 256 << 20 else 32768 if volume <= 32 << 30 else 131072
    spc = cluster_bytes // ss
    bound = (sectors - EXFAT_FAT_OFFSET) // spc
    fat_length = _ceil((bound + 2) * 4, ss)
    heap = _ceil(EXFAT_FAT_OFFSET + fat_length, spc) * spc
    clusters = (sectors - heap) // spc
    table = _upcase_table()
    bitmap_length = _ceil(max(clusters, 0), 8)
    bitmap_count = _ceil(bitmap_length, cluster_bytes)
    table_count = _ceil(len(table), cluster_bytes)
    used = bitmap_count + table_count + 1
    if not used <= clusters <= EXFAT_MAX_CLUSTERS or heap > 0xFFFFFFFF:
        raise ValueError(f"分区大小不适合 exFAT：簇数 {clusters}")

    table_first = 2 + bitmap_count
    root_first = table_first + table_count

    def at(cluster):
        return heap + (cluster - 2) * spc

    fat = [0xFFFFFFF8, 0xFFFFFFFF]
    for first, count in ((2, bitmap_count), (table_first, table_count), (root_first, 1)):
        fat += range(first + 1, first + count)
        fat.append(0xFFFFFFFF)

    bitmap = ((1 << used) - 1).to_bytes(_ceil(used, 8), "little")

    records = b""
    if name:
        records += (bytes([0x83, len(name) // 2]) + name).ljust(32, b"\0")
    records += struct.pack("<BB18xIQ", 0x81, 0, 2, bitmap_length)
    records += struct.pack("<B3xI12xIQ", 0x82, _checksum32(table), table_first, len(table))

    boot = bytearray(ss)
    boot[:3] = b"\xeb\x76\x90"
    boot[3:11] = b"EXFAT   "
    struct.pack_into("<QQIIIIIIHHBBBBB", boot, 64,
                     start_lba, sectors, EXFAT_FAT_OFFSET, fat_length, heap, clusters,
                     root_first, serial, 0x0100, 0,
                     ss.bit_length() - 1, spc.bit_length() - 1, 1, 0x80,
                     used * 100 // clusters)
    boot[120:510] = b"\xf4" * 390
    boot[510:512] = b"\x55\xaa"
    extended = bytes(ss - 4) + struct.pack("<I", 0xAA550000)
    region = bytes(boot) + extended * 8 + bytes(ss * 2)  # + OEM 参数 + 保留扇区
    checksum = _checksum32(region, skip=(106, 107, 112))
    region += struct.pack("<I", checksum) * (ss // 4)

    return [
        (EXFAT_FAT_OFFSET, _pad(struct.pack(f"<{len(fat)}I", *fat), ss)),
        (at(2), _pad(bitmap, ss)),
        (at(table_first), _pad(table, ss)),
        (at(root_first), records.ljust(cluster_bytes, b"\0")),
        (12, region),
        (0, region),
    ]


# ---------------------------------------------------------------- 入口

def _require_empty(writer, offset: int, length: int) -> None:
    end = offset + length
    while offset < end:
        want = min(_CHUNK, end - offset)
        data = writer.read(offset, want)
        if len(data) != want:
            raise ValueError(f"读取不完整 offset={offset}")
        if data.count(0) != want:
            raise ValueError(f"分区内存在非零数据（偏移 {offset} 起的块），拒绝格式化")
        offset += want


def _write_all(writer, writes) -> None:
    """写入、刷新、回读；失败则把已确认为全零的目标区写回零。"""
    try:
        for offset, data in writes[:-1]:
            writer.write(offset, data)
        writer.flush()  # 主引导区最后落盘
        writer.write(*writes[-1])
        writer.flush()
        for offset, data in writes:
            if writer.read(offset, len(data)) != data:
                raise OSError(f"写后回读不一致 offset={offset}")
    except BaseException as error:
        try:
            partition_edit._rollback(writer, [(o, bytes(len(d))) for o, d in writes])
        except BaseException as rollback_error:
            raise partition_edit.RollbackError(
                f"format_partition: 写入失败（{error!r}）且回滚失败（{rollback_error!r}）",
                None, error, rollback_error) from error
        if not isinstance(error, Exception):
            raise
        raise partition_edit.WriteError(
            f"format_partition: 写入失败，已恢复为全零: {error!r}", None, error) from error


def format_partition(
    writer: DiskWriter,
    start_lba: int,
    sector_count: int,
    filesystem: Literal["fat32", "exfat"],
    *,
    sector_size: int = 512,
    volume_label: str = DEFAULT_LABEL,
    volume_serial: int | None = None,
) -> FormatResult:
    """把空分区 [start_lba, start_lba+sector_count) 格式化；所有校验在首次写入前完成。"""
    if filesystem not in ("fat32", "exfat"):
        raise UnsupportedFormatError(f"不支持的文件系统: {filesystem!r}")
    total = partition_edit._check_writer(writer, sector_size)
    for name, value in (("start_lba", start_lba), ("sector_count", sector_count)):
        if not partition_edit._is_int(value):
            raise TypeError(f"{name} 必须是整数: {value!r}")
    if start_lba < 0 or sector_count <= 0 or start_lba + sector_count > total:
        raise ValueError(
            f"分区越界 start_lba={start_lba} sector_count={sector_count}（镜像共 {total} 扇区）")
    if not isinstance(volume_label, str):
        raise TypeError("volume_label 必须是字符串")
    if volume_serial is None:
        volume_serial = int.from_bytes(os.urandom(4), "little")
    if not partition_edit._is_int(volume_serial):
        raise TypeError("volume_serial 必须是整数")
    if not 0 <= volume_serial <= 0xFFFFFFFF:
        raise ValueError("volume_serial 超出 32 位范围")

    build = _build_fat32 if filesystem == "fat32" else _build_exfat
    layout = build(start_lba, sector_count, sector_size, volume_label, volume_serial)
    base = start_lba * sector_size
    writes = [(base + sector * sector_size, data) for sector, data in layout]
    _require_empty(writer, base, sector_count * sector_size)
    _write_all(writer, writes)
    return FormatResult(filesystem, start_lba, sector_count, sector_size, volume_serial,
                        tuple(sorted((o, len(d)) for o, d in writes)))
