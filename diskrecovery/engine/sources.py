"""把虚拟磁盘、RAID 阵列包装成 rawdisk.RawReader 接口的只读数据源。

实现要点：参与组成数据源的每个文件都以带 path 的 RawReader 挂在实例属性上，
这样 rawdisk 的“不得写到源文件自身”保护对它们同样生效。
"""

from __future__ import annotations

import os

from . import raid
from . import rawdisk
from . import vdisk

VDISK_SUFFIXES = (".vhd", ".vmdk", ".vdi")
UNLOCK_HINT = ("如果这是 BitLocker 加密卷，请先在 Windows 里解锁（资源管理器中双击该盘符，输入密码或恢复密钥），"
               "解锁后再按盘符打开。")


class VolumeUnavailableError(rawdisk.RawDiskError):
    """盘符卷打不开或读不出内容（多为 BitLocker 未解锁）。"""


def open_volume(letter: str, backend=None) -> rawdisk.DeviceReader:
    """按盘符只读打开卷（\\\\.\\X:）；BitLocker 已解锁时读到的是解密后的内容。"""
    letter = letter.upper()
    try:
        reader = rawdisk.DeviceReader(f"\\\\.\\{letter}", backend=backend)
    except rawdisk.PrivilegeError:
        raise
    except rawdisk.RawDiskError as exc:
        raise VolumeUnavailableError(f"无法打开盘符卷 {letter}：{exc}\n\n{UNLOCK_HINT}") from exc
    try:
        head = reader.read(0, 512)
        if any(bad.offset == 0 for bad in reader.bad_sectors):
            raise VolumeUnavailableError(f"读不出盘符卷 {letter} 的第一个扇区。\n\n{UNLOCK_HINT}")
        if head[3:11] == b"-FVE-FS-":
            raise VolumeUnavailableError(f"盘符卷 {letter} 仍是 BitLocker 密文（未解锁）。\n\n{UNLOCK_HINT}")
    except BaseException:
        reader.close()
        raise
    return reader


def volume_extents(letter: str, backend) -> list[tuple[int, int]] | None:
    """盘符卷所在的 [(物理盘号, 起始字节偏移)]；只读查询，查不到返回 None。

    后端提供 get_volume_extents(letter) 时用它（测试注入）；默认 Win32 后端用只读的
    IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS（rawdisk 只取了盘号，这里另取偏移）。
    """
    try:
        query = getattr(backend, "get_volume_extents", None)
        if query is not None:
            return [(int(disk), int(offset)) for disk, offset in query(letter)] or None
        if not isinstance(backend, rawdisk.Win32Backend):
            return None
        handle = backend.open_device(f"\\\\.\\{letter}")
        try:
            data = backend._ioctl(handle, backend._IOCTL_VOLUME_EXTENTS, 8 + 24 * 128)
        finally:
            backend.close_device(handle)
    except (rawdisk.RawDiskError, OSError, ValueError, TypeError):
        return None
    if len(data) < 8:
        return None
    count = min(int.from_bytes(data[:4], "little"), (len(data) - 8) // 24)
    return [(int.from_bytes(data[8 + 24 * i:12 + 24 * i], "little"),
             int.from_bytes(data[16 + 24 * i:24 + 24 * i], "little", signed=True)) for i in range(count)] or None


def match_letters(letters, disk_number: int, offset: int, backend) -> tuple[list, list, list]:
    """把盘符按“是否对应 disk_number 上偏移 offset 的分区”分为 (匹配, 查不到, 确定不是)。"""
    matched, unknown, elsewhere = [], [], []
    for letter in letters:
        extents = volume_extents(letter, backend)
        if extents is None:
            unknown.append(letter)
        else:
            (matched if (disk_number, offset) in extents else elsewhere).append(letter)
    return matched, unknown, elsewhere


class _PathMarker(rawdisk.RawReader):
    """只用于路径保护（如 VMDK 的 extent 文件）。"""

    def __init__(self, path: str):
        self.path = path

    @property
    def size(self) -> int:
        return 0

    def read(self, offset: int, length: int) -> bytes:
        return b""


class VDiskSource(rawdisk.RawReader):
    def __init__(self, path):
        self.path = os.path.abspath(path)
        self._disk = vdisk.open_vdisk(path, format=os.path.splitext(self.path)[1][1:].lower())
        self.extent = _PathMarker(os.path.abspath(self._disk._file.name))

    @property
    def size(self) -> int:
        return self._disk.size

    @property
    def closed(self) -> bool:
        return self._disk._file.closed

    def read(self, offset: int, length: int) -> bytes:
        try:
            return self._disk.read(offset, length)
        except vdisk.VDiskError as exc:
            raise rawdisk.RawDiskError(str(exc)) from exc

    def close(self) -> None:
        self._disk.close()


def open_file_source(path) -> rawdisk.RawReader:
    """按扩展名打开镜像文件或虚拟磁盘；虚拟磁盘解析失败时不回退为原始字节。"""
    if os.path.splitext(os.fspath(path))[1].lower() in VDISK_SUFFIXES:
        return VDiskSource(path)
    return rawdisk.FileReader(path)


class RaidSource(rawdisk.RawReader):
    """paths 中的 None 表示缺失盘。成员第 0 字节即阵列数据区起点。"""

    def __init__(self, paths, level, stripe_size: int = 65536, layout: str = "left-symmetric"):
        present = [p for p in paths if p]
        for i, a in enumerate(present):
            if any(os.path.samefile(a, b) for b in present[i + 1:]):
                raise ValueError(f"同一个镜像被重复添加: {a}")
        self.members: list = []
        try:
            for p in paths:
                self.members.append(open_file_source(p) if p else None)
            self._raid = raid.RaidReader(self.members, level, stripe_size=stripe_size, layout=layout)
        except BaseException:
            self.close()
            raise
        self._closed = False

    @property
    def size(self) -> int:
        return self._raid.size

    @property
    def closed(self) -> bool:
        return self._closed

    def read(self, offset: int, length: int) -> bytes:
        try:
            return self._raid.read(offset, length)
        except raid.RaidError as exc:
            raise rawdisk.RawDiskError(str(exc)) from exc

    def close(self) -> None:
        self._closed = True
        for member in self.members:
            if member is not None:
                member.close()
