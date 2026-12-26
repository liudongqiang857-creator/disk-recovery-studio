"""ext2/3/4 只读解析与恢复。只通过 reader.size / reader.read 访问源数据。

限制（删除恢复不保证成功）：
- 正常删除会清除目录项的 inode 号或名字（Linux 5.13 左右起整条清零）、复用目录空间，
  并把 inode 的大小和块映射截断，通常无法恢复文件名、路径或内容。
- 释放的 inode/数据块可能已被重用又释放；quality="possible" 只表示映射结构完整且
  当前位图标记空闲，不证明内容就是原文。
- 不重放日志、不从日志里找旧元数据、不校验 metadata_csum。
- 不支持 bigalloc、压缩、日志设备；不读取 inline_data 与加密文件。
"""
from __future__ import annotations

import os
import shutil
import stat
import struct
from bisect import bisect_right
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

from .ntfs import ReadOnlyReader, sanitize_path_component

__all__ = [
    "Ext4Error", "Ext4FormatError", "Ext4UnsupportedError", "Ext4NotFoundError", "Ext4PathError",
    "SuperBlock", "BlockGroup", "Inode", "Extent", "DirEntry", "FileEntry", "Ext4Volume",
    "parse_dir_block",
]


class Ext4Error(Exception):
    pass


class Ext4FormatError(Ext4Error):
    pass


class Ext4UnsupportedError(Ext4Error):
    pass


class Ext4NotFoundError(Ext4Error):
    pass


class Ext4PathError(Ext4Error):
    pass


# feature flags
_COMPAT_SPARSE_SUPER2 = 0x200
_INCOMPAT_FILETYPE = 0x2
_INCOMPAT_RECOVER = 0x4
_INCOMPAT_META_BG = 0x10
_INCOMPAT_EXTENTS = 0x40
_INCOMPAT_64BIT = 0x80
# filetype, recover, meta_bg, extents, 64bit, mmp, flex_bg, ea_inode,
# csum_seed, largedir, inline_data, encrypt, casefold
_INCOMPAT_SUPPORTED = (0x2 | 0x4 | 0x10 | 0x40 | 0x80 | 0x100 | 0x200 | 0x400
                       | 0x2000 | 0x4000 | 0x8000 | 0x10000 | 0x20000)
_RO_SPARSE_SUPER = 0x1
_RO_GDT_CSUM = 0x10
_RO_BIGALLOC = 0x200
_RO_METADATA_CSUM = 0x400

_FL_ENCRYPT = 0x800
_FL_INDEX = 0x1000
_FL_HUGE_FILE = 0x40000
_FL_EXTENTS = 0x80000
_FL_INLINE_DATA = 0x10000000

_BG_INODE_UNINIT = 0x1
_BG_BLOCK_UNINIT = 0x2

_ROOT_INODE = 2
_EXTENT_MAGIC = 0xF30A
_FT_DIR = 2

# 防恶意膨胀的上限
_MAX_GROUPS = 1 << 20
_MAX_META_NODES = 1 << 16        # 单个文件的 extent 节点 / 间接块数
_MAX_RUNS = 1 << 20              # 单个文件的映射段数
_MAX_DIR_BLOCKS = 1 << 18        # 一次遍历读取的目录块总数
_MAX_ENTRIES = 1 << 20
_MAX_PATH = 4096
_MAX_CHUNK = 16 << 20


@dataclass(frozen=True)
class SuperBlock:
    inodes_count: int
    blocks_count: int
    first_data_block: int
    block_size: int
    blocks_per_group: int
    inodes_per_group: int
    inode_size: int
    first_inode: int
    desc_size: int
    group_count: int
    feature_compat: int
    feature_incompat: int
    feature_ro_compat: int
    first_meta_bg: int
    reserved_gdt_blocks: int
    backup_bgs: tuple[int, int]
    uuid: bytes
    volume_name: str

    @property
    def is_64bit(self) -> bool:
        return bool(self.feature_incompat & _INCOMPAT_64BIT)

    @property
    def needs_recovery(self) -> bool:
        return bool(self.feature_incompat & _INCOMPAT_RECOVER)


@dataclass(frozen=True)
class BlockGroup:
    number: int
    block_bitmap: int
    inode_bitmap: int
    inode_table: int
    free_blocks_count: int
    free_inodes_count: int
    used_dirs_count: int
    flags: int


@dataclass(frozen=True)
class Inode:
    number: int
    mode: int
    uid: int
    gid: int
    size: int
    atime: int
    ctime: int
    mtime: int
    crtime: int | None
    dtime: int
    links_count: int
    blocks: int          # i_blocks 原值（含高 16 位）；HUGE_FILE 时单位为文件系统块，否则为 512 字节
    flags: int
    version: int
    generation: int
    block: bytes         # i_block[15] 原始 60 字节

    @property
    def is_directory(self) -> bool:
        return stat.S_ISDIR(self.mode)

    @property
    def is_regular(self) -> bool:
        return stat.S_ISREG(self.mode)


@dataclass(frozen=True)
class Extent:
    logical: int
    physical: int
    length: int
    initialized: bool = True


@dataclass(frozen=True)
class DirEntry:
    inode: int
    rec_len: int
    name_len: int
    file_type: int
    name: str


@dataclass(frozen=True)
class FileEntry:
    inode_number: int    # 0 表示目录项的 inode 指针已被清除
    name: str
    path: str
    size: int
    is_directory: bool
    is_deleted: bool
    quality: str         # "good" | "possible" | "unrecoverable"
    note: str = ""


def _u16(data: bytes, offset: int) -> int:
    return struct.unpack_from("<H", data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def _align4(value: int) -> int:
    return (value + 3) & ~3


def _decode_rec_len(raw: int, block_size: int) -> int:
    if block_size < 65536:
        return raw
    if raw in (0, 0xFFFF):
        return block_size
    return (raw & 0xFFFC) | ((raw & 3) << 16)


def _raw_entry(data: bytes, offset: int, filetype: bool) -> tuple[int, int, int, int]:
    inode, rec_len = struct.unpack_from("<IH", data, offset)
    if filetype:
        name_len, file_type = data[offset + 6], data[offset + 7]
    else:
        name_len, file_type = _u16(data, offset + 6), 0
    return inode, _decode_rec_len(rec_len, len(data)), name_len, file_type


def parse_dir_block(data: bytes, filetype: bool = True) -> list[tuple[int, DirEntry]]:
    """解析一个目录块，返回 (块内偏移, DirEntry)；结构损坏抛 Ext4FormatError。"""
    result = []
    offset = 0
    while offset < len(data):
        if offset + 8 > len(data):
            raise Ext4FormatError("目录项头越过块边界")
        inode, rec_len, name_len, file_type = _raw_entry(data, offset, filetype)
        if rec_len < 8 or rec_len % 4 or offset + rec_len > len(data) or name_len + 8 > rec_len:
            raise Ext4FormatError(f"目录项损坏: offset={offset} rec_len={rec_len} name_len={name_len}")
        name = data[offset + 8:offset + 8 + name_len].decode("utf-8", "surrogateescape")
        result.append((offset, DirEntry(inode, rec_len, name_len, file_type, name)))
        offset += rec_len
    return result


class Ext4Volume:
    READ_FILE_LIMIT = 256 << 20

    def __init__(self, reader: ReadOnlyReader) -> None:
        self._reader = reader
        self._size = reader.size
        self._sb = self._parse_superblock()
        self._groups = self._parse_groups()
        self._bitmaps: dict[int, bytes] = {}
        self._metadata = self._metadata_ranges()
        self._warnings: list[str] = []
        root = self.get_inode(_ROOT_INODE)
        if root is None or not root.is_directory:
            raise Ext4FormatError("根目录 inode 无效")

    @property
    def superblock(self) -> SuperBlock:
        return self._sb

    @property
    def block_groups(self) -> tuple[BlockGroup, ...]:
        return self._groups

    @property
    def warnings(self) -> tuple[str, ...]:
        """最近一次 list_entries 跳过的损坏/不支持内容。"""
        return tuple(self._warnings)

    # ------------------------------------------------------------ 基础读取

    def _read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > self._size:
            raise Ext4FormatError(f"读取越界: offset={offset} length={length}")
        data = self._reader.read(offset, length)
        if len(data) != length:
            raise Ext4FormatError(f"读取不完整: offset={offset} length={length}")
        return data

    def _read_block(self, block: int) -> bytes:
        self._check_blocks(block, 1)
        return self._read(block * self._sb.block_size, self._sb.block_size)

    def _check_blocks(self, start: int, count: int) -> None:
        if count <= 0 or start <= self._sb.first_data_block or start + count > self._sb.blocks_count:
            raise Ext4FormatError(f"物理块越界: start={start} count={count}")

    # ------------------------------------------------------------ 超级块与块组

    def _parse_superblock(self) -> SuperBlock:
        raw = self._read(1024, 1024)
        if _u16(raw, 0x38) != 0xEF53:
            raise Ext4FormatError("超级块 magic 错误")
        log_block = _u32(raw, 0x18)
        if log_block > 6:
            raise Ext4FormatError("块大小无效")
        block_size = 1024 << log_block
        compat, incompat, ro_compat = struct.unpack_from("<III", raw, 0x5C)
        if incompat & ~_INCOMPAT_SUPPORTED:
            raise Ext4UnsupportedError(f"不支持的 incompat 特性: {incompat & ~_INCOMPAT_SUPPORTED:#x}")
        if ro_compat & _RO_BIGALLOC:
            raise Ext4UnsupportedError("不支持 bigalloc")
        is_64bit = bool(incompat & _INCOMPAT_64BIT)
        revision = _u32(raw, 0x4C)
        inode_size = _u16(raw, 0x58) if revision else 128
        first_inode = _u32(raw, 0x54) if revision else 11
        desc_size = _u16(raw, 0xFE) if is_64bit else 32
        inodes_count = _u32(raw, 0)
        blocks_count = _u32(raw, 4) | ((_u32(raw, 0x150) << 32) if is_64bit else 0)
        first_data_block = _u32(raw, 0x14)
        blocks_per_group = _u32(raw, 0x20)
        inodes_per_group = _u32(raw, 0x28)

        if inode_size < 128 or inode_size > block_size or inode_size & (inode_size - 1):
            raise Ext4FormatError(f"inode 大小无效: {inode_size}")
        if is_64bit and (desc_size < 64 or desc_size > min(block_size, 1024) or desc_size & (desc_size - 1)):
            raise Ext4FormatError(f"块组描述符大小无效: {desc_size}")
        if first_data_block != (1 if block_size == 1024 else 0):
            raise Ext4FormatError("s_first_data_block 无效")
        if not 0 < blocks_per_group <= block_size * 8:
            raise Ext4FormatError("每组块数无效")
        if not 0 < inodes_per_group <= block_size * 8:
            raise Ext4FormatError("每组 inode 数无效")
        if blocks_count <= first_data_block + 1:
            raise Ext4FormatError("块总数无效")
        group_count = (blocks_count - first_data_block + blocks_per_group - 1) // blocks_per_group
        if group_count > _MAX_GROUPS:
            raise Ext4UnsupportedError("块组数量超过上限")
        if inodes_count != group_count * inodes_per_group or inodes_count < _ROOT_INODE:
            raise Ext4FormatError("inode 总数与块组数量不一致")
        return SuperBlock(
            inodes_count, blocks_count, first_data_block, block_size, blocks_per_group,
            inodes_per_group, inode_size, first_inode, desc_size, group_count,
            compat, incompat, ro_compat, _u32(raw, 0x104), _u16(raw, 0xCE),
            struct.unpack_from("<II", raw, 0x24C), raw[0x68:0x78],
            raw[0x78:0x88].split(b"\0")[0].decode("utf-8", "replace"),
        )

    def _has_super(self, group: int) -> bool:
        sb = self._sb
        if group == 0:
            return True
        if sb.feature_compat & _COMPAT_SPARSE_SUPER2:
            return group in sb.backup_bgs
        if group == 1 or not sb.feature_ro_compat & _RO_SPARSE_SUPER:
            return True
        for base in (3, 5, 7):
            power = base
            while power < group:
                power *= base
            if power == group:
                return True
        return False

    def _parse_groups(self) -> tuple[BlockGroup, ...]:
        sb = self._sb
        per_block = sb.block_size // sb.desc_size
        groups: list[BlockGroup] = []
        table_blocks = (sb.inodes_per_group * sb.inode_size + sb.block_size - 1) // sb.block_size
        for index in range((sb.group_count + per_block - 1) // per_block):
            if sb.feature_incompat & _INCOMPAT_META_BG and index >= sb.first_meta_bg:
                first_group = index * per_block
                block = (sb.first_data_block + first_group * sb.blocks_per_group
                         + int(self._has_super(first_group)))
            else:
                block = sb.first_data_block + 1 + index
            data = self._read_block(block)
            for slot in range(min(per_block, sb.group_count - len(groups))):
                raw = data[slot * sb.desc_size:(slot + 1) * sb.desc_size]
                bbitmap, ibitmap, itable = struct.unpack_from("<III", raw, 0)
                free_blocks, free_inodes, used_dirs, flags = struct.unpack_from("<HHHH", raw, 0xC)
                if sb.is_64bit:
                    hi = struct.unpack_from("<IIIHHH", raw, 0x20)
                    bbitmap |= hi[0] << 32
                    ibitmap |= hi[1] << 32
                    itable |= hi[2] << 32
                    free_blocks |= hi[3] << 16
                    free_inodes |= hi[4] << 16
                    used_dirs |= hi[5] << 16
                self._check_blocks(bbitmap, 1)
                self._check_blocks(ibitmap, 1)
                self._check_blocks(itable, table_blocks)
                groups.append(BlockGroup(len(groups), bbitmap, ibitmap, itable,
                                         free_blocks, free_inodes, used_dirs, flags))
        return tuple(groups)

    def _metadata_ranges(self) -> list[tuple[int, int]]:
        """合并后的 (起, 止) 元数据块区间：超级块/GDT 副本、位图、inode 表。"""
        sb = self._sb
        per_block = sb.block_size // sb.desc_size
        gdt_blocks = (sb.group_count + per_block - 1) // per_block
        table_blocks = (sb.inodes_per_group * sb.inode_size + sb.block_size - 1) // sb.block_size
        ranges = []
        for group in self._groups:
            start = sb.first_data_block + group.number * sb.blocks_per_group
            meta_bg = bool(sb.feature_incompat & _INCOMPAT_META_BG)
            has_super = int(self._has_super(group.number))
            if meta_bg and group.number // per_block >= sb.first_meta_bg:
                # meta_bg：每个元组的第 1、2、末块组各放一个描述符块
                length = has_super + int(group.number % per_block in (0, 1, per_block - 1))
            elif has_super:
                length = 1 + (sb.first_meta_bg if meta_bg else gdt_blocks) + sb.reserved_gdt_blocks
            else:
                length = 0
            if length:
                ranges.append((start, start + length))
            ranges.append((group.block_bitmap, group.block_bitmap + 1))
            ranges.append((group.inode_bitmap, group.inode_bitmap + 1))
            ranges.append((group.inode_table, group.inode_table + table_blocks))
        merged: list[tuple[int, int]] = []
        for start, end in sorted(ranges):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        return merged

    def _overlaps_metadata(self, start: int, count: int) -> bool:
        index = bisect_right(self._metadata, (start + count - 1, self._sb.blocks_count + 1))
        return index > 0 and self._metadata[index - 1][1] > start

    def _bitmap(self, block: int) -> bytes:
        if block not in self._bitmaps:
            if len(self._bitmaps) >= 1024:
                self._bitmaps.clear()
            self._bitmaps[block] = self._read_block(block)
        return self._bitmaps[block]

    def _uninit(self, group: BlockGroup, flag: int) -> bool:
        return bool(self._sb.feature_ro_compat & (_RO_GDT_CSUM | _RO_METADATA_CSUM)
                    and group.flags & flag)

    def _inode_allocated(self, number: int) -> bool:
        group_index, bit = divmod(number - 1, self._sb.inodes_per_group)
        group = self._groups[group_index]
        if self._uninit(group, _BG_INODE_UNINIT):
            return False
        return bool(self._bitmap(group.inode_bitmap)[bit // 8] & (1 << (bit % 8)))

    def _any_block_allocated(self, start: int, count: int) -> bool:
        sb = self._sb
        for block in range(start, start + count):
            group_index, bit = divmod(block - sb.first_data_block, sb.blocks_per_group)
            group = self._groups[group_index]
            if self._uninit(group, _BG_BLOCK_UNINIT):
                continue
            if self._bitmap(group.block_bitmap)[bit // 8] & (1 << (bit % 8)):
                return True
        return False

    # ------------------------------------------------------------ inode

    def get_inode(self, inode_number: int) -> Inode | None:
        """编号越界或从未使用过的 inode 返回 None。"""
        sb = self._sb
        if not 1 <= inode_number <= sb.inodes_count:
            return None
        group, index = divmod(inode_number - 1, sb.inodes_per_group)
        raw = self._read(self._groups[group].inode_table * sb.block_size + index * sb.inode_size,
                         sb.inode_size)
        if not any(raw):
            return None
        mode, uid, size, atime, ctime, mtime, dtime, gid, links, blocks, flags, version = \
            struct.unpack_from("<HHIIIIIHHIII", raw, 0)
        block = raw[0x28:0x64]
        generation = _u32(raw, 0x64)
        if stat.S_ISREG(mode) or stat.S_ISDIR(mode):
            size |= _u32(raw, 0x6C) << 32
        blocks |= _u16(raw, 0x74) << 32
        uid |= _u16(raw, 0x78) << 16
        gid |= _u16(raw, 0x7A) << 16

        extra_end = 128
        if sb.inode_size > 128:
            extra_end += _u16(raw, 0x80)
            if extra_end > sb.inode_size:
                extra_end = 128

        def seconds(value: int, extra_offset: int) -> int:
            if value >= 1 << 31:
                value -= 1 << 32
            if extra_offset + 4 <= extra_end:
                value += (_u32(raw, extra_offset) & 3) << 32
            return value

        atime, ctime, mtime = seconds(atime, 0x8C), seconds(ctime, 0x84), seconds(mtime, 0x88)
        crtime = seconds(_u32(raw, 0x90), 0x94) if extra_end >= 0x94 else None
        if extra_end >= 0x9C:
            version |= _u32(raw, 0x98) << 32
        return Inode(inode_number, mode, uid, gid, size, atime, ctime, mtime, crtime, dtime,
                     links, blocks, flags, version, generation, block)

    def _is_deleted(self, inode: Inode) -> bool:
        # 在用 inode 的 i_dtime 可能是 orphan 链表指针，所以不单凭 dtime 判删除
        return inode.links_count == 0 or not self._inode_allocated(inode.number)

    # ------------------------------------------------------------ 块映射

    def _map(self, inode: Inode) -> list[Extent]:
        """返回覆盖 i_size 的映射段（按逻辑块递增）；空洞不出现。"""
        if inode.flags & _FL_INLINE_DATA:
            raise Ext4UnsupportedError("不支持 inline_data")
        if inode.flags & _FL_ENCRYPT:
            raise Ext4UnsupportedError("不支持加密文件")
        needed = (inode.size + self._sb.block_size - 1) // self._sb.block_size
        if inode.flags & _FL_EXTENTS:
            if needed > 1 << 32:
                raise Ext4FormatError("文件大小超过 extent 上限")
            return self._map_extents(inode.block, needed)
        return self._map_indirect(inode.block, needed)

    def _map_extents(self, root: bytes, needed: int) -> list[Extent]:
        runs: list[Extent] = []
        visited: set[int] = set()
        next_logical = 0

        def walk(node: bytes, depth: int | None, low: int, high: int) -> None:
            nonlocal next_logical
            magic, entries, maximum, node_depth = struct.unpack_from("<HHHH", node, 0)
            if magic != _EXTENT_MAGIC:
                raise Ext4FormatError("extent magic 错误")
            if entries > maximum or maximum > (len(node) - 12) // 12:
                raise Ext4FormatError("extent entries/max 无效")
            if node_depth > 5 or (depth is not None and node_depth != depth):
                raise Ext4FormatError("extent depth 无效")
            if node_depth == 0:
                for i in range(entries):
                    logical, length, start_hi, start_lo = struct.unpack_from("<IHHI", node, 12 + i * 12)
                    initialized = length <= 32768
                    if not initialized:
                        length -= 32768
                    physical = start_lo | start_hi << 32
                    self._check_blocks(physical, length)
                    if logical < next_logical or logical < low or logical + length > high:
                        raise Ext4FormatError("extent 重叠或乱序")
                    next_logical = logical + length
                    if logical < needed:
                        runs.append(Extent(logical, physical, length, initialized))
                        if len(runs) > _MAX_RUNS:
                            raise Ext4FormatError("extent 数量超过上限")
                return
            keys = [_u32(node, 12 + i * 12) for i in range(entries)]
            if any(a >= b for a, b in zip(keys, keys[1:])) or (keys and keys[0] < low):
                raise Ext4FormatError("extent 索引乱序")
            for i, key in enumerate(keys):
                leaf_lo, leaf_hi = struct.unpack_from("<IH", node, 16 + i * 12)
                child = leaf_lo | leaf_hi << 32
                if child in visited or len(visited) >= _MAX_META_NODES:
                    raise Ext4FormatError("extent 树循环或过大")
                visited.add(child)
                walk(self._read_block(child), node_depth - 1, key,
                     keys[i + 1] if i + 1 < entries else high)

        walk(root, None, 0, 1 << 32)
        return runs

    def _map_indirect(self, i_block: bytes, needed: int) -> list[Extent]:
        sb = self._sb
        per_block = sb.block_size // 4
        if needed > 12 + per_block + per_block ** 2 + per_block ** 3:
            raise Ext4FormatError("文件大小超过间接块寻址上限")
        pointers = struct.unpack("<15I", i_block)
        runs: list[Extent] = []
        visited: set[int] = set()

        def add(logical: int, physical: int) -> None:
            self._check_blocks(physical, 1)
            last = runs[-1] if runs else None
            if last and last.logical + last.length == logical and last.physical + last.length == physical:
                runs[-1] = replace(last, length=last.length + 1)
            else:
                if len(runs) >= _MAX_RUNS:
                    raise Ext4FormatError("映射段数量超过上限")
                runs.append(Extent(logical, physical, 1))

        def walk(block: int, level: int, logical: int) -> None:
            if not block or logical >= needed:
                return
            if block in visited or len(visited) >= _MAX_META_NODES:
                raise Ext4FormatError("间接块循环或数量超过上限")
            visited.add(block)
            span = per_block ** (level - 1)
            for i, child in enumerate(struct.unpack(f"<{per_block}I", self._read_block(block))):
                position = logical + i * span
                if position >= needed:
                    break
                if level == 1:
                    if child:
                        add(position, child)
                else:
                    walk(child, level - 1, position)

        for i in range(min(12, needed)):
            if pointers[i]:
                add(i, pointers[i])
        logical = 12
        for level in (1, 2, 3):
            walk(pointers[11 + level], level, logical)
            logical += per_block ** level
        return runs

    # ------------------------------------------------------------ 删除项验证

    def _deleted_runs(self, inode: Inode) -> list[Extent]:
        """已删除 inode 的映射必须完整且未被占用，否则拒绝（不以零填充充当原文）。"""
        if not inode.is_regular:
            raise Ext4UnsupportedError("仅支持恢复普通文件")
        if inode.size == 0:
            raise Ext4UnsupportedError("已删除 inode 的大小已清零，无法恢复")
        runs = self._map(inode)
        covered = 0
        for run in runs:
            if run.logical != covered or not run.initialized:
                break
            covered += run.length
        needed = (inode.size + self._sb.block_size - 1) // self._sb.block_size
        if covered < needed:
            raise Ext4UnsupportedError("已删除 inode 的块映射不完整，无法验证内容")
        for run in runs:
            length = min(run.length, needed - run.logical)
            if self._overlaps_metadata(run.physical, length) or self._any_block_allocated(run.physical, length):
                raise Ext4UnsupportedError("数据块已被重用")
            if (run.physical + length) * self._sb.block_size > self._size:
                raise Ext4FormatError("数据块超出镜像范围")
        return runs

    # ------------------------------------------------------------ 目录遍历

    def list_entries(self, *, include_normal: bool = True, include_deleted: bool = True,
                     include_dirs: bool = True) -> list[FileEntry]:
        self._warnings = []
        filetype = bool(self._sb.feature_incompat & _INCOMPAT_FILETYPE)
        live: list[FileEntry] = []
        stale: list[FileEntry] = []
        queue = deque([(_ROOT_INODE, "")])
        visited = {_ROOT_INODE}
        dir_blocks = 0

        while queue:
            number, parent = queue.popleft()
            try:
                directory = self.get_inode(number)
                runs = self._map(directory)
            except Ext4Error as error:
                self._warnings.append(f"目录 {parent or '/'}: {error}")
                continue
            for logical, physical in ((r.logical + i, r.physical + i)
                                      for r in runs if r.initialized for i in range(r.length)):
                if logical * self._sb.block_size >= directory.size:
                    break
                dir_blocks += 1
                if dir_blocks > _MAX_DIR_BLOCKS or len(live) + len(stale) > _MAX_ENTRIES:
                    self._warnings.append("目录遍历超过上限，结果不完整")
                    queue.clear()
                    break
                try:
                    data = self._read_block(physical)
                    parsed = parse_dir_block(data, filetype)
                except Ext4Error as error:
                    self._warnings.append(f"目录 {parent or '/'} 块 {physical}: {error}")
                    continue
                for offset, entry in parsed:
                    indexed = directory.flags & _FL_INDEX
                    # htree 索引节点的余下空间是哈希表，不能当作删除项扫描
                    index_data = indexed and (
                        (logical == 0 and entry.name == "..")
                        or (not entry.inode and not entry.name_len and entry.rec_len == len(data)))
                    if entry.name_len and entry.name not in (".", ".."):
                        item = self._entry(entry, parent, deleted_slot=not entry.inode)
                        if item is not None:
                            (stale if item.is_deleted else live).append(item)
                            child = entry.inode
                            if (item.is_directory and not item.is_deleted and child not in visited
                                    and item.quality == "good" and len(item.path) < _MAX_PATH):
                                visited.add(child)
                                queue.append((child, item.path))
                    if not index_data:
                        for ghost in self._slack(data, offset, entry, filetype):
                            item = self._entry(ghost, parent, deleted_slot=True)
                            if item is not None:
                                stale.append(item)

        # htree 分裂、改名会留下仍指向在用 inode 的旧项；与现存项完全相同的忽略
        seen = {(e.inode_number, e.path) for e in live}
        deleted = []
        for item in stale:
            key = (item.inode_number, item.path)
            if key not in seen:
                seen.add(key)
                deleted.append(item)
        result = (live if include_normal else []) + (deleted if include_deleted else [])
        return [e for e in result if include_dirs or not e.is_directory]

    def _slack(self, data: bytes, offset: int, entry: DirEntry, filetype: bool) -> Iterator[DirEntry]:
        end = offset + entry.rec_len
        position = offset + (_align4(8 + entry.name_len) if entry.name_len else 8)
        while position + 12 <= end:
            inode, rec_len, name_len, file_type = _raw_entry(data, position, filetype)
            size = _align4(8 + name_len)
            if (0 < inode <= self._sb.inodes_count and 0 < name_len <= 255 and file_type <= 7
                    and size <= rec_len and rec_len % 4 == 0 and position + rec_len <= len(data)
                    and position + size <= end):
                raw = data[position + 8:position + 8 + name_len]
                try:
                    name = raw.decode("utf-8")
                except UnicodeDecodeError:
                    name = ""
                if name not in ("", ".", "..") and "/" not in name and "\0" not in name:
                    yield DirEntry(inode, rec_len, name_len, file_type, name)
                    position += size
                    continue
            position += 4

    def _entry(self, entry: DirEntry, parent: str, *, deleted_slot: bool) -> FileEntry | None:
        path = f"{parent}/{entry.name}"
        is_dir = entry.file_type == _FT_DIR

        def lost(note: str, deleted: bool = True, size: int = 0) -> FileEntry:
            return FileEntry(entry.inode, entry.name, path, size, is_dir, deleted, "unrecoverable", note)

        if not entry.inode:
            return lost("目录项的 inode 号已清除")
        try:
            inode = self.get_inode(entry.inode)
            if inode is None:
                return lost("inode 为空或编号越界", deleted_slot)
            deleted = self._is_deleted(inode)
            if deleted_slot and not deleted:
                return lost("inode 仍在使用（改名、移动或已重用），不能按旧名恢复")
            is_dir = inode.is_directory
            if not deleted:
                return FileEntry(entry.inode, entry.name, path, inode.size, is_dir, False, "good")
            self._deleted_runs(inode)
        except Ext4Error as error:
            return lost(str(error))
        return FileEntry(entry.inode, entry.name, path, inode.size, is_dir, True, "possible",
                         "块映射完整且当前空闲，但内容可能已被覆盖")

    # ------------------------------------------------------------ 读取与恢复

    def _readable(self, inode_number: int) -> tuple[Inode, list[Extent]]:
        inode = self.get_inode(inode_number)
        if inode is None:
            raise Ext4NotFoundError(f"inode 不存在: {inode_number}")
        if not inode.is_regular:
            raise Ext4UnsupportedError("仅支持读取普通文件")
        if self._is_deleted(inode):
            return inode, self._deleted_runs(inode)
        return inode, self._map(inode)

    def iter_file_chunks(self, inode_number: int, chunk_size: int = 65536) -> Iterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size 必须为正数")
        inode, runs = self._readable(inode_number)
        return self._iter_data(inode.size, runs, min(chunk_size, _MAX_CHUNK))

    def _iter_data(self, size: int, runs: list[Extent], chunk_size: int) -> Iterator[bytes]:
        block_size = self._sb.block_size
        position = index = 0
        while position < size:
            want = min(chunk_size, size - position)
            chunk = bytearray()
            while len(chunk) < want:
                at = position + len(chunk)
                while index < len(runs) and (runs[index].logical + runs[index].length) * block_size <= at:
                    index += 1
                remaining = want - len(chunk)
                run = runs[index] if index < len(runs) else None
                if run is None or at < run.logical * block_size:
                    count = remaining if run is None else min(remaining, run.logical * block_size - at)
                    chunk += bytes(count)
                    continue
                count = min(remaining, (run.logical + run.length) * block_size - at)
                if run.initialized:
                    chunk += self._read(run.physical * block_size + at - run.logical * block_size, count)
                else:
                    chunk += bytes(count)
            position += want
            yield bytes(chunk)

    def read_file(self, inode_number: int, chunk_size: int = 65536) -> bytes:
        if chunk_size <= 0:
            raise ValueError("chunk_size 必须为正数")
        inode, _ = self._readable(inode_number)
        if inode.size > self.READ_FILE_LIMIT:
            raise Ext4UnsupportedError("文件过大，请使用 iter_file_chunks 或 recover_file")
        return b"".join(self.iter_file_chunks(inode_number, chunk_size))

    def recover_file(self, inode_number: int, output_dir: str | os.PathLike[str], *,
                     preserve_path: bool = True, chunk_size: int = 65536,
                     on_conflict: str = "error") -> Path:
        if on_conflict not in ("error", "rename"):
            raise ValueError("on_conflict 只能是 'error' 或 'rename'")
        if chunk_size <= 0:
            raise ValueError("chunk_size 必须为正数")
        inode, _ = self._readable(inode_number)

        matches = [e for e in self.list_entries(include_dirs=False) if e.inode_number == inode_number]
        matches.sort(key=lambda e: (e.quality == "unrecoverable", e.is_deleted))
        if matches and matches[0].quality != "unrecoverable":
            names = matches[0].path.lstrip("/").split("/") if preserve_path else [matches[0].name]
        else:
            names = [f"inode_{inode_number}"]

        base = Path(output_dir).resolve()
        base.mkdir(parents=True, exist_ok=True)
        target = base.joinpath(*(sanitize_path_component(n) for n in names))

        def check(path: Path) -> None:
            resolved = path.resolve()
            if resolved == base or not resolved.is_relative_to(base):
                raise Ext4PathError(f"输出路径不安全: {path}")

        check(target)
        if inode.size > shutil.disk_usage(base).free:
            raise Ext4Error("输出磁盘剩余空间不足")
        target.parent.mkdir(parents=True, exist_ok=True)
        candidate, index = target, 0
        while True:
            check(candidate)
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
                for chunk in self.iter_file_chunks(inode_number, chunk_size):
                    output.write(chunk)
        except BaseException:
            candidate.unlink(missing_ok=True)
            raise
        return candidate
