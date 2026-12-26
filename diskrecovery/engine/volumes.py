"""界面与各恢复引擎之间的适配层：统一数据源、分区识别、目录读取、分块读取与安全写出。

全部只读访问数据源；本模块不修改任何引擎模块。
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import gc
import hashlib
import importlib.util
import os
import stat
import sys
import threading
import types
from collections import OrderedDict
from pathlib import Path
from typing import NamedTuple

from . import carve_ext
from . import disk_recovery as dr
from . import exfat_gpt
from . import ext4
from . import ntfs
from . import rawdisk

CHUNK = 1024 * 1024
_BLOCK = 64 * 1024
_CACHE_BLOCKS = 256
BROWSABLE = ("FAT32", "NTFS", "exFAT", "ext4")
EXT4_QUALITY = {"good": "良好", "possible": "可能可恢复", "unrecoverable": "无法恢复"}
EXFAT_QUALITY = {"normal": "良好", "good": "良好", "partial": "部分覆盖", "overwritten": "已被覆盖",
                 "unknown": "未知", "unrecoverable": "无法恢复"}
FAT_QUALITY = {"good": "良好", "overwritten": "已被覆盖"}


class Cancelled(Exception):
    """用户点了“停止”。"""


@contextlib.contextmanager
def gc_paused():
    """批量创建几百万个无环小对象时暂停分代回收，否则耗时成倍增加。"""
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


class SourceReader:
    """线程安全、带小块缓存、可在后台线程中取消的只读数据源。"""

    def __init__(self, raw, cancel: threading.Event | None = None):
        self.raw = raw
        self.size: int = raw.size
        self.sector_size: int = raw.sector_size
        self._cancel = cancel
        self._lock = threading.Lock()
        self.closed = False
        self._cache: OrderedDict[int, bytes] = OrderedDict()

    def _block(self, index: int) -> bytes:
        data = self._cache.get(index)
        if data is None:
            data = self.raw.read(index * _BLOCK, _BLOCK)
            self._cache[index] = data
            if len(self._cache) > _CACHE_BLOCKS:
                self._cache.popitem(last=False)
        else:
            self._cache.move_to_end(index)
        return data

    def read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0:
            raise ValueError("offset 和 length 不能为负数")
        if (self._cancel is not None and self._cancel.is_set()
                and threading.current_thread() is not threading.main_thread()):
            raise Cancelled()
        length = min(length, max(0, self.size - offset))
        if not length:
            return b""
        with self._lock:
            if self.closed:
                raise ValueError("读取器已关闭")
            if length <= _BLOCK:
                index, inside = divmod(offset, _BLOCK)
                data = self._block(index)[inside:inside + length]
                if len(data) < length and inside + length > _BLOCK:
                    data += self._block(index + 1)[:length - len(data)]
                return data
            parts, done = [], 0
            while done < length:
                chunk = self.raw.read(offset + done, min(CHUNK, length - done))
                if not chunk:
                    break
                parts.append(chunk)
                done += len(chunk)
            return b"".join(parts)

    def drop_cache(self) -> None:
        """丢弃缓存块，之后的读取重新从数据源取（正在使用的卷内容会变）。"""
        with self._lock:
            self._cache.clear()

    def close(self) -> None:
        with self._lock:  # 等正在进行的读取结束后再关底层句柄
            if not self.closed:
                self.closed = True
                self._cache.clear()
                self.raw.close()


# ---------------------------------------------------------------- 让 disk_recovery 读“读取器”而不是路径
# 另载一份私有副本并替换它的文件访问入口，原模块与引擎文件都不受影响。


class _ReaderFile:
    def __init__(self, reader):
        self.reader, self.pos = reader, 0

    def seek(self, pos):
        self.pos = pos

    def read(self, length):
        data = self.reader.read(self.pos, length)
        self.pos += len(data)
        return data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _ReaderPath:
    def __init__(self, reader, progress=None):
        self.reader, self.progress = reader, progress

    def stat(self):
        return types.SimpleNamespace(st_size=self.reader.size)

    def open(self):
        return _ReaderFile(self.reader)


class _ReaderView:
    """carve_files 需要的类 mmap 接口：len、切片、find。"""

    def __init__(self, reader, progress=None):
        self.reader, self.progress, self._mark = reader, progress, -1

    def __len__(self):
        return self.reader.size

    def __getitem__(self, key):
        start, stop, _ = key.indices(self.reader.size)
        if self.progress:
            percent = start * 100 // max(1, self.reader.size)
            if percent > self._mark:
                self._mark = percent
                self.progress(percent, 100)
        return self.reader.read(start, max(0, stop - start))

    def find(self, sub, start, end):
        end = min(end, self.reader.size)
        while start < end:
            chunk = self.reader.read(start, min(CHUNK, end - start))
            index = chunk.find(sub)
            if index >= 0:
                return start + index
            if len(chunk) < len(sub) or start + len(chunk) >= end:
                break
            start += len(chunk) - len(sub) + 1
        return -1


def _load_fat_engine():
    spec = importlib.util.spec_from_file_location("_disk_recovery_reader", dr.__file__)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    @contextlib.contextmanager
    def open_map(path):
        yield _ReaderView(path.reader, path.progress)

    module.Path = module._require_file = lambda path: path
    module.open = lambda path, *_a, **_k: path.open()
    module._open_map = open_map
    return module


fat = _load_fat_engine()


def carve(reader, types_, progress=None) -> list:
    return fat.carve_files(_ReaderPath(reader, progress), file_types=types_)


class _ProgressReader:
    def __init__(self, reader, progress):
        self.reader, self.progress, self.size, self._mark = reader, progress, reader.size, -1

    def read(self, offset, length):
        percent = min(offset + length, self.size) * 100 // max(1, self.size)
        if percent > self._mark:
            self._mark = percent
            self.progress(percent, 100)
        return self.reader.read(offset, length)


def carve_more(reader, kinds, progress=None) -> list:
    """carve_ext 支持的扩展类型。"""
    return list(carve_ext.scan(_ProgressReader(reader, progress) if progress else reader, kinds=kinds))


def is_ext(head: bytes) -> bool:
    """head 为卷起始的至少 1082 字节：超级块位于偏移 1024，magic 0xEF53。"""
    return head[1080:1082] == b"\x53\xef"


# ---------------------------------------------------------------- 分区识别


def _reread(reader) -> None:
    """重新识别、重新列目录前丢掉旧缓存块：正在使用的卷内容可能已经变了。"""
    drop = getattr(reader, "drop_cache", None)
    if drop is not None:
        drop()


@dataclasses.dataclass
class Part:
    type_name: str
    offset_bytes: int
    size_bytes: int
    start_lba: int
    sector_count: int
    source: str
    volume_label: str = ""
    bootable: bool = False


def filesystem_of(boot: bytes) -> str | None:
    if len(boot) < 512 or boot[510:512] != b"\x55\xaa":
        return "ext4" if is_ext(boot) else None
    # BitLocker 卷头在 0x52 处也可能带 "FAT32   "，必须先判断，否则会当成 FAT32 读取
    if boot[3:11] == b"-FVE-FS-":
        return "BitLocker"
    if boot[3:11] == b"NTFS    ":
        return "NTFS"
    if boot[3:11] == b"EXFAT   ":
        return "exFAT"
    if boot[0x52:0x5A] == b"FAT32   ":
        return "FAT32"
    return "ext4" if is_ext(boot) else None


def _label(reader, fs: str, offset: int, size: int) -> str:
    try:
        if fs == "FAT32":
            label = reader.read(offset + 0x47, 11).decode("latin1").strip()
            return "" if label == "NO NAME" else label
        if fs == "ext4":
            return reader.read(offset + 1024 + 0x78, 16).split(b"\0")[0].decode("utf-8", "replace")
        if fs == "exFAT":
            return exfat_gpt.ExFatVolume(exfat_gpt.SliceReader(reader, offset, size)).volume_label
    except (exfat_gpt.ExFatGptError, ValueError, OSError):
        pass
    return ""


def table_partitions(reader) -> tuple[list[Part], list[str]]:
    """分区表（或整卷）识别；返回 (分区, 警告)。"""
    _reread(reader)
    ss = reader.sector_size if reader.sector_size in (512, 4096) else 512
    fs = filesystem_of(reader.read(0, 512))
    def whole(name):
        return [Part(name, 0, reader.size, 0, reader.size // ss, "整卷", _label(reader, name, 0, reader.size))], []

    if fs:  # 无分区表：整个数据源就是一个卷
        return whole(fs)
    ext = is_ext(reader.read(0, 2048))
    table, errors = None, []
    for sector_size in (ss, 4096 if ss == 512 else 512):
        try:
            table = exfat_gpt.parse_partition_table(reader, sector_size)
            break
        except (exfat_gpt.ExFatGptError, ValueError, OSError) as exc:
            errors.append(str(exc))
    if ext and (table is None or not table.partitions):
        return whole("ext4")
    if table is None:
        return [], errors[:1]
    parts = []
    for p in table.partitions:
        if p.kind == "extended" or p.offset_bytes >= reader.size:
            continue
        fs = filesystem_of(reader.read(p.offset_bytes, 2048))
        type_name = fs or ("GPT 分区" if p.mbr_type is None else dr._type_name(p.mbr_type))
        if not fs and type_name in BROWSABLE:
            type_name += "（引导扇区损坏）"
        label = (_label(reader, fs, p.offset_bytes, p.size_bytes) if fs else "") or p.name
        parts.append(Part(type_name, p.offset_bytes, p.size_bytes, p.start_lba, p.sector_count,
                          "GPT" if p.scheme == "GPT" else "分区表", label, p.bootable))
    return parts, list(table.warnings)


def lost_partitions(reader, known: list[Part]) -> list[Part]:
    """扫描丢失的 FAT32 分区（引擎只支持 FAT32），忽略落在已知分区内的结果。"""
    return [Part("FAT32", p.offset_bytes, p.size_bytes, p.start_lba, p.sector_count, "扫描发现",
                 p.volume_label)
            for p in fat.scan_lost_partitions(_ReaderPath(reader))
            if not any(k.offset_bytes <= p.offset_bytes < k.offset_bytes + k.size_bytes for k in known)]


# ---------------------------------------------------------------- 目录与文件内容


class NtfsRef(NamedTuple):
    """列表里每个 NTFS 文件只保留读取内容所需的字段，百万级记录时省内存。"""

    record_number: int
    sequence_number: int
    name: str
    data_runs: tuple
    is_deleted: bool
    size: int


class _CountingView:
    """统计 MFT 扫描读了多少，用来给出进度。"""

    def __init__(self, view):
        self.view, self.size = view, view.size
        self.done, self.total, self.report, self._mark = 0, 0, None, -1

    def read(self, offset, length):
        data = self.view.read(offset, length)
        if self.report is not None:
            self.done += len(data)
            percent = min(self.done * 100 // max(1, self.total), 100)
            if percent != self._mark:
                self._mark = percent
                self.report(percent)
        return data


@dataclasses.dataclass
class FileRow:
    key: str
    path: str
    size: int
    deleted: bool
    quality: str
    source: object


def _attribute_text(bits: int) -> str:
    """DOS/Windows 文件属性位（FAT32 / NTFS / exFAT 通用）。"""
    return "".join(letter for bit, letter in ((0x01, "R"), (0x02, "H"), (0x04, "S"), (0x20, "A"),
                                             (0x800, "C"), (0x4000, "E")) if bits & bit)


class Volume:
    """一个可浏览分区：files / dirs / chunks()。progress(当前, 总数, 文字) 目前只有 NTFS 会调用。"""

    def __init__(self, reader, part: Part, progress=None):
        _reread(reader)
        self.reader, self.part, self.fs = reader, part, part.type_name
        self.files: list[FileRow] = []
        self.dirs: list[str] = []
        self.meta: dict[str, tuple] = {}  # key -> (属性文字, 带时区的修改时间或 None)，仅供显示
        self.warnings: list[str] = []
        if self.fs == "FAT32":
            self._info = fat.parse_fat32_info(_ReaderPath(reader), part.offset_bytes)
            for n, e in enumerate(fat.list_fat32_entries(_ReaderPath(reader), partition_offset=part.offset_bytes,
                                                         include_deleted=True, include_dirs=True)):
                if e.is_dir:
                    self.dirs.append(e.path)
                else:
                    self.files.append(FileRow(
                        f"fs:{n}:{e.path}", e.path, e.size, e.status == "deleted",
                        FAT_QUALITY.get(e.recovery_quality, e.recovery_quality), e))
            self._fill_meta()
            return
        view = exfat_gpt.SliceReader(reader, part.offset_bytes, part.size_bytes)
        if self.fs == "NTFS":
            with gc_paused():
                self._list_ntfs(view, progress)
            self.dirs = [d for d in self.dirs if d != "/"]
            return
        elif self.fs == "exFAT":
            self._volume = exfat_gpt.ExFatVolume(view)
            for n, e in enumerate(self._volume.list_entries()):
                if e.is_dir:
                    self.dirs.append(e.path)
                else:
                    self.files.append(FileRow(f"fs:{n}:{e.path}", e.path, e.size, e.deleted,
                                              EXFAT_QUALITY.get(e.recovery_quality, e.recovery_quality), e))
        elif self.fs == "ext4":
            self._volume = ext4.Ext4Volume(view)
            for n, e in enumerate(self._volume.list_entries()):
                if e.is_directory:
                    self.dirs.append(e.path)
                else:
                    self.files.append(FileRow(f"fs:{n}:{e.path}", e.path, e.size, e.is_deleted,
                                              EXT4_QUALITY.get(e.quality, e.quality), e))
            self.warnings = list(self._volume.warnings)
            if self._volume.superblock.needs_recovery:
                self.warnings.append("ext4 日志未回放（卷未正常卸载），目录内容可能不是最新的。")
        else:
            raise ValueError(f"{self.fs} 暂不支持目录浏览")
        self.dirs = [d for d in self.dirs if d != "/"]
        self._fill_meta()

    def _list_ntfs(self, view, progress) -> None:
        """等价于 NtfsVolume.list_entries()，但可报进度、可停止，且不同时保留两份记录。"""
        counter = _CountingView(view)
        volume = self._volume = ntfs.NtfsVolume(counter)
        if progress:
            total = volume.mft_record_count
            counter.total = total * volume.boot_sector.mft_record_size
            counter.report = lambda p: progress(p * 7, 1000, f"正在扫描 NTFS 主文件表（{total} 条记录）{p}%")
        volume._scan()  # 引擎没有进度接口：按它 list_entries 的做法逐条整理
        counter.report = None
        mft = volume._load(ntfs.MFT_RECORD_NUMBER)
        covered = sum(r.length for r in volume.mft_runs) * volume.boot_sector.cluster_size
        if mft and mft.data and mft.data.non_resident and mft.data.real_size > covered:
            self.warnings.append(f"主文件表过于零碎，只读到 {covered * 100 // mft.data.real_size}%，"
                                 "部分文件不会列出（可用「深度扫描」按特征查找）。")
        cancel = getattr(self.reader, "_cancel", None)
        records = volume._records
        numbers = sorted(records)
        n = 0
        for index, number in enumerate(numbers):
            if not index % 2000:
                if cancel is not None and cancel.is_set() and threading.current_thread() is not threading.main_thread():
                    raise Cancelled()
                if progress:
                    progress(700 + index * 200 // len(numbers), 1000, f"正在整理目录和文件 {index} / {len(numbers)}")
            record = records.get(number)
            if record is None or number < ntfs.SYSTEM_RECORD_LIMIT:
                continue
            entry = volume.get_entry(number)
            if not record.is_directory:  # 文件记录不会再被当作父目录引用，可立即释放
                records[number] = None
            if entry is None:
                continue
            if entry.is_directory:
                self.dirs.append(entry.path)
            else:
                key = f"fs:{n}:{number}"
                self.files.append(FileRow(key, entry.path, entry.size, entry.is_deleted, str(entry.quality), NtfsRef(
                    number, entry.sequence_number, entry.name, entry.data_runs, entry.is_deleted,
                    entry.size)))
                self.meta[key] = self._details(entry)
            n += 1
        volume._records, volume._scanned = {}, False  # 之后按需重新读取单条记录

    def _fill_meta(self) -> None:
        self.meta = {row.key: self._details(row.source) for row in self.files}

    def _details(self, entry) -> tuple:
        """只取引擎给得出的字段：NTFS 有属性和修改时间，FAT32/exFAT 只有属性。"""
        if self.fs == "NTFS":
            info = entry.standard_info
            return (_attribute_text(info.file_attributes), info.modified_time) if info else ("", None)
        if self.fs in ("FAT32", "exFAT"):
            return _attribute_text(entry.attributes), None
        # ext4：已删除项的 inode 可能已被重用，不据此显示
        if not entry.is_deleted and entry.inode_number:
            try:
                inode = self._volume.get_inode(entry.inode_number)
                if inode is not None:
                    modified = datetime.datetime.fromtimestamp(inode.mtime, datetime.timezone.utc)
                    return stat.filemode(inode.mode), modified
            except (ext4.Ext4Error, ValueError, OverflowError, OSError):
                pass
        return "", None

    def chunks(self, entry):
        if self.fs == "NTFS":
            # 正在使用的卷上记录可能在列目录之后被重用：对不上就拒绝，避免张冠李戴。
            # 引擎的记录缓存和读取器的块缓存都要先丢掉，否则校验的是预览时读到的旧数据。
            self._volume._records = {}
            _reread(self.reader)
            current = self._volume.get_entry(entry.record_number)
            if current is None or (current.sequence_number, current.name, current.data_runs,
                                   current.is_deleted, current.size) != (
                    entry.sequence_number, entry.name, entry.data_runs, entry.is_deleted, entry.size):
                raise ntfs.NtfsError("该文件记录在读取目录之后已发生变化（卷仍在使用中），请重新分析后再试")
            return self._volume.iter_file_chunks(entry.record_number, chunk_size=CHUNK)
        if self.fs == "exFAT":
            return self._volume.iter_file_chunks(entry, CHUNK)
        if self.fs == "ext4":
            # 无法恢复的旧目录项可能指向已改名/重用的 inode，绝不能按它读取
            if entry.quality == "unrecoverable":
                raise ext4.Ext4UnsupportedError(entry.note or "无法恢复")
            return self._volume.iter_file_chunks(entry.inode_number, chunk_size=CHUNK)
        return self._fat_chunks(entry)

    def _fat_chunks(self, entry):
        """与 disk_recovery.read_fat32_file 语义一致，但分块产出。"""
        info, size = self._info, self.reader.size
        remaining, cluster = entry.size, entry.start_cluster
        if remaining <= 0 or cluster < 2:
            return
        if entry.status != "active":  # 已删除：按连续簇读取
            offset = fat._cluster_offset(info, cluster)
            while remaining > 0 and 0 <= offset < size:
                data = self.reader.read(offset, min(CHUNK, remaining))
                if not data:
                    return
                yield data
                offset += len(data)
                remaining -= len(data)
            return
        visited, pending, f = set(), bytearray(), _ReaderFile(self.reader)
        while remaining > 0 and cluster >= 2 and cluster not in visited:
            offset = fat._cluster_offset(info, cluster)
            if not 0 <= offset < size:
                break
            visited.add(cluster)
            data = self.reader.read(offset, min(info.cluster_size, remaining))
            pending += data
            remaining -= len(data)
            if len(pending) >= CHUNK:
                yield bytes(pending)
                pending.clear()
            value = fat._fat_value(f, info, cluster, size)
            if value is None or value >= 0x0FFFFFF7 or value < 2:
                break
            cluster = value
        if pending:
            yield bytes(pending)


def range_chunks(reader, offset: int, size: int):
    while size > 0:
        data = reader.read(offset, min(CHUNK, size))
        if not data:
            return
        yield data
        offset += len(data)
        size -= len(data)


# ---------------------------------------------------------------- 安全写出


def check_destination(raw_reader, path, backend=None) -> None:
    """目标是源文件本身或位于源磁盘上时抛 rawdisk.UnsafeTargetError（无法判断也拒绝）。"""
    rawdisk._check_not_source(raw_reader, Path(path).resolve(), backend)


def safe_target(root: Path, entry_path: str) -> Path:
    parts = [ntfs.sanitize_path_component(p) for p in entry_path.strip("/").split("/")]
    target = root.joinpath(*parts)
    base, resolved = root.resolve(), target.resolve()
    if resolved == base or not resolved.is_relative_to(base):
        raise ValueError(f"路径越出输出目录: {entry_path}")
    return target


def open_new(target: Path):
    """独占新建；重名时加序号，绝不覆盖。返回 (文件对象, 实际路径)。"""
    candidate, n = target, 1
    while True:
        if not os.path.lexists(candidate):
            try:
                return open(candidate, "xb"), candidate
            except FileExistsError:
                pass
        n += 1
        candidate = target.with_name(f"{target.stem}_{n}{target.suffix}")


def write_chunks(target: Path, chunks, cancel: threading.Event, progress=None) -> tuple[Path, int, str]:
    """分块写到新文件；失败或取消时只删除本次创建的半成品。返回 (路径, 字节数, SHA256)。"""
    digest, written = hashlib.sha256(), 0
    output, path = open_new(target)
    try:
        with output:
            for chunk in chunks:
                if cancel.is_set():
                    raise Cancelled()
                output.write(chunk)
                digest.update(chunk)
                written += len(chunk)
                if progress:
                    progress(written)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path, written, digest.hexdigest()
