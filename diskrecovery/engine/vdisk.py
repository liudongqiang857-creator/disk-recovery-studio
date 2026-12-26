"""只读打开 VHD / VMDK / VDI 虚拟磁盘。

支持范围：
- VHD：固定容量（disk type 2）。
- VMDK：文本描述符 + 同目录单个 FLAT/VMFS extent（monolithicFlat / vmfs）。
- VDI：版本 1.1 固定布局（image type 2）。
动态、稀疏、差分、快照、多 extent 一律抛 UnsupportedFormatError。
"""

from __future__ import annotations

import codecs
import os
import re
import stat
import struct
from typing import BinaryIO, Literal

from . import rawdisk

SECTOR = 512
MAX_DESCRIPTOR = 64 * 1024
MAX_VDI_BLOCKS = 1 << 22  # 块映射表最多 16 MiB
MAX_READ = rawdisk.MAX_SINGLE_READ_SIZE

VHD_COOKIE = b"conectix"
VDI_SIGNATURE = 0xBEDA107F
VMDK_HEADER = b"# Disk DescriptorFile"
VMDK_SPARSE_MAGIC = b"KDMV"


class VDiskError(Exception):
    """本模块异常基类。"""


class InvalidPathError(VDiskError, ValueError):
    """设备命名空间、目录等非普通文件。"""


class VDiskNotFoundError(VDiskError, FileNotFoundError):
    """文件不存在。"""


class FormatError(VDiskError, ValueError):
    """格式不匹配、截断或字段损坏。"""


class UnsupportedFormatError(FormatError):
    """可识别但无法可靠解析的布局。"""


class VirtualDiskReader:
    """只读虚拟磁盘。"""

    def __init__(self, file: BinaryIO, size: int, *, base: int = 0, block_size: int = 0,
                 block_offsets: list[int] | None = None,
                 extra_stats: tuple[os.stat_result, ...] = ()) -> None:
        self._file = file
        self._size = size
        self._base = base
        self._block_size = block_size
        self._offsets = block_offsets  # None 表示从 base 起连续存放
        self._extra_stats = extra_stats  # 供调用方判断“同一文件”（如 VMDK 描述符）

    @property
    def size(self) -> int:
        return self._size

    @property
    def sector_size(self) -> int:
        return SECTOR

    def read(self, offset: int, length: int) -> bytes:
        if self._file.closed:
            raise ValueError("虚拟磁盘已关闭")
        for value in (offset, length):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"offset 和 length 必须是非负整数: {offset!r}, {length!r}")
        if offset >= self._size:
            return b""
        length = min(length, self._size - offset)
        if length > MAX_READ:
            raise ValueError(f"单次读取 {length} 字节超过上限 {MAX_READ}")
        if self._offsets is None:
            return _read_exact(self._file, self._base + offset, length)
        parts = []
        while length:
            index, within = divmod(offset, self._block_size)
            count = min(length, self._block_size - within)
            parts.append(_read_exact(self._file, self._offsets[index] + within, count))
            offset += count
            length -= count
        return b"".join(parts)

    def close(self) -> None:
        self._file.close()


def _read_exact(file: BinaryIO, offset: int, length: int) -> bytes:
    file.seek(offset)
    data = file.read(length)
    if len(data) != length:
        raise FormatError(f"数据区截断: offset={offset} 需要 {length} 实得 {len(data)}")
    return data


def _open_regular(path: str | os.PathLike[str]) -> tuple[str, BinaryIO, os.stat_result]:
    text = os.fspath(path)
    if not isinstance(text, str) or not text or "\x00" in text or rawdisk._is_device_namespace(text):
        raise InvalidPathError(f"无效或设备路径: {path!r}")
    absolute = os.path.abspath(text)
    if rawdisk._is_device_namespace(absolute):  # NUL 等保留设备名
        raise InvalidPathError(f"路径指向设备: {text!r}")
    try:
        if not stat.S_ISREG(os.stat(absolute).st_mode):
            raise InvalidPathError(f"不是普通文件: {absolute}")
        file = open(absolute, "rb")
    except FileNotFoundError as exc:
        raise VDiskNotFoundError(f"文件不存在: {absolute}") from exc
    info = os.fstat(file.fileno())
    if not stat.S_ISREG(info.st_mode):
        file.close()
        raise InvalidPathError(f"不是普通文件: {absolute}")
    return absolute, file, info


# ---------------------------------------------------------------- VHD

def _vhd_footer(file: BinaryIO, file_size: int) -> bytes | None:
    if file_size < SECTOR:
        return None
    footer = _read_exact(file, file_size - SECTOR, SECTOR)
    return footer if footer[:8] == VHD_COOKIE else None


def _open_vhd(path: str, file: BinaryIO, info: os.stat_result) -> VirtualDiskReader:
    footer = _vhd_footer(file, info.st_size)
    if footer is None:
        raise FormatError("缺少 VHD 尾部 conectix 标识（格式不匹配或截断）")
    (version,) = struct.unpack_from(">I", footer, 12)
    (data_offset,) = struct.unpack_from(">Q", footer, 16)
    (current_size,) = struct.unpack_from(">Q", footer, 48)
    disk_type, checksum = struct.unpack_from(">II", footer, 60)
    if checksum != ~(sum(footer[:64]) + sum(footer[68:])) & 0xFFFFFFFF:
        raise FormatError("VHD 尾部校验和错误")
    if version != 0x00010000:
        raise UnsupportedFormatError(f"不支持的 VHD 版本 0x{version:08X}")
    if disk_type != 2:
        raise UnsupportedFormatError(f"只支持固定容量 VHD，disk type={disk_type}")
    if data_offset != 0xFFFFFFFFFFFFFFFF:
        raise FormatError("固定 VHD 的 data offset 应为全 1")
    if not current_size or current_size % SECTOR or current_size != info.st_size - SECTOR:
        raise FormatError(f"VHD 容量 {current_size} 与文件长度 {info.st_size} 不符（截断或损坏）")
    return VirtualDiskReader(file, current_size)


# ---------------------------------------------------------------- VDI

def _open_vdi(path: str, file: BinaryIO, info: os.stat_result) -> VirtualDiskReader:
    if info.st_size < SECTOR:
        raise FormatError("VDI 头截断")
    head = _read_exact(file, 0, SECTOR)
    signature, version, header_size, image_type = struct.unpack_from("<IIII", head, 64)
    if signature != VDI_SIGNATURE:
        raise FormatError("缺少 VDI 签名")
    if version != 0x00010001:
        raise UnsupportedFormatError(f"不支持的 VDI 版本 0x{version:08X}")
    if header_size < 320:
        raise FormatError(f"VDI cbHeader 过小: {header_size}")
    if image_type != 2:
        raise UnsupportedFormatError(f"只支持固定布局 VDI，image type={image_type}")
    map_offset, data_offset = struct.unpack_from("<II", head, 340)
    (disk_size,) = struct.unpack_from("<Q", head, 368)
    block_size, extra, blocks, allocated = struct.unpack_from("<IIII", head, 376)
    if extra:
        raise UnsupportedFormatError("不支持带块附加数据的 VDI")
    if block_size < SECTOR or block_size & (block_size - 1):
        raise FormatError(f"VDI 块大小无效: {block_size}")
    if not disk_size or disk_size % SECTOR or blocks != (disk_size + block_size - 1) // block_size:
        raise FormatError("VDI 磁盘容量与块数不一致")
    if blocks > MAX_VDI_BLOCKS:
        raise UnsupportedFormatError(f"VDI 块数超过上限: {blocks}")
    if allocated != blocks:
        raise FormatError("固定 VDI 的已分配块数应等于总块数")
    if map_offset < SECTOR or map_offset + 4 * blocks > data_offset:
        raise FormatError("VDI 块映射表位置无效")
    if data_offset + blocks * block_size > info.st_size:
        raise FormatError("VDI 数据区截断")
    entries = struct.unpack(f"<{blocks}I", _read_exact(file, map_offset, 4 * blocks))
    if len(set(entries)) != blocks or max(entries) >= blocks:
        raise FormatError("VDI 块映射表损坏（越界、重复或未分配）")
    return VirtualDiskReader(file, disk_size, block_size=block_size,
                             block_offsets=[data_offset + e * block_size for e in entries])


# ---------------------------------------------------------------- VMDK

def _open_vmdk(path: str, file: BinaryIO, info: os.stat_result) -> VirtualDiskReader:
    file.seek(0)
    raw = file.read(MAX_DESCRIPTOR + 1)
    if raw.startswith(VMDK_SPARSE_MAGIC):
        raise UnsupportedFormatError("不支持稀疏 VMDK（KDMV）")
    if not raw.startswith(VMDK_HEADER):
        raise FormatError("不是 VMDK 描述符")
    if len(raw) > MAX_DESCRIPTOR:
        raise FormatError("VMDK 描述符过大")
    declared = re.search(rb'^\s*encoding\s*=\s*"([A-Za-z0-9_\-]+)"', raw, re.MULTILINE)
    try:
        encoding = codecs.lookup(declared[1].decode() if declared else "utf-8").name
        text = raw.decode(encoding)
    except (LookupError, UnicodeError) as exc:
        raise FormatError(f"VMDK 描述符编码无法解析: {exc}") from exc

    values: dict[str, str] = {}
    extents: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.split()[0] in ("RW", "RDONLY", "NOACCESS"):
            extents.append(line)
            continue
        key, separator, value = line.partition("=")
        if separator:
            values[key.strip()] = value.strip().strip('"')

    if values.get("version") != "1":
        raise UnsupportedFormatError(f"不支持的 VMDK 版本: {values.get('version')!r}")
    if values.get("parentCID", "").lower() != "ffffffff" or "parentFileNameHint" in values:
        raise UnsupportedFormatError("不支持差分/快照 VMDK")
    if values.get("createType") not in ("monolithicFlat", "vmfs"):
        raise UnsupportedFormatError(f"不支持的 createType: {values.get('createType')!r}")
    if len(extents) != 1:
        raise UnsupportedFormatError(f"只支持单 extent VMDK，实际 {len(extents)} 个")
    match = re.fullmatch(r'(?:RW|RDONLY)\s+(\d{1,16})\s+(FLAT|VMFS)\s+"([^"]+)"(?:\s+(\d{1,16}))?',
                         extents[0])
    if not match:
        raise UnsupportedFormatError(f"不支持的 extent 行: {extents[0]!r}")
    sectors, name, start = int(match[1]), match[3], int(match[4] or 0)
    # 只接受描述符同目录下的纯文件名，防止借描述符读取任意文件
    if name in (".", "..") or any(c in name for c in "/\\:\x00"):
        raise FormatError(f"extent 文件名必须是同目录纯文件名: {name!r}")
    extent_path = os.path.join(os.path.dirname(path), name)
    if os.path.islink(extent_path):
        raise FormatError(f"extent 不能是符号链接: {name!r}")
    _, extent, extent_info = _open_regular(extent_path)
    if not sectors or (start + sectors) * SECTOR > extent_info.st_size:
        extent.close()
        raise FormatError("VMDK extent 截断或扇区数无效")
    file.close()
    return VirtualDiskReader(extent, sectors * SECTOR, base=start * SECTOR, extra_stats=(info,))


_OPENERS = {"vhd": _open_vhd, "vmdk": _open_vmdk, "vdi": _open_vdi}


def _detect(file: BinaryIO, file_size: int) -> str:
    file.seek(0)
    head = file.read(SECTOR)
    found = []
    if head.startswith((VMDK_HEADER, VMDK_SPARSE_MAGIC)):
        found.append("vmdk")
    if head[64:68] == struct.pack("<I", VDI_SIGNATURE):
        found.append("vdi")
    if _vhd_footer(file, file_size) is not None:
        found.append("vhd")
    if len(found) != 1:
        raise UnsupportedFormatError(f"无法唯一识别格式 {found}，请指定 format")
    return found[0]


def open_vdisk(path: str | os.PathLike[str], *,
               format: Literal["vhd", "vmdk", "vdi"] | None = None) -> VirtualDiskReader:
    if format is not None and format not in _OPENERS:
        raise UnsupportedFormatError(f"未知格式: {format!r}")
    absolute, file, info = _open_regular(path)
    try:
        return _OPENERS[format or _detect(file, info.st_size)](absolute, file, info)
    except BaseException:
        file.close()
        raise
