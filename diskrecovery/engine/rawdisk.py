"""只读原始磁盘 / 卷 / 镜像文件数据源层。

本模块从不以写方式打开数据源：FileReader 用 "rb"，Win32Backend 只申请 GENERIC_READ。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import stat
import sys
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Protocol, Self

GENERIC_READ: int = 0x80000000
DEFAULT_SECTOR_SIZE: int = 512
DEFAULT_CHUNK_SIZE: int = 1024 * 1024
MAX_SINGLE_READ_SIZE: int = 64 * 1024 * 1024
MAX_SECTOR_SIZE: int = 1024 * 1024

BUS_TYPE_NAMES: dict[int, str] = {
    0: "Unknown",
    1: "SCSI",
    2: "ATAPI",
    3: "ATA",
    4: "1394",
    5: "SSA",
    6: "Fibre",
    7: "USB",
    8: "RAID",
    9: "iSCSI",
    10: "SAS",
    11: "SATA",
    12: "SD",
    13: "MMC",
    14: "Virtual",
    15: "FileBackedVirtual",
    16: "Spaces",
    17: "NVMe",
    18: "SCM",
    19: "UFS",
}

_DEVICE_RE = re.compile(
    r"\\\\\.\\(?:PhysicalDrive(0|[1-9][0-9]*)|([A-Z]):)", re.IGNORECASE | re.ASCII
)
_VOLUME_RE = re.compile(r"[A-Z]:", re.IGNORECASE | re.ASCII)


def bus_type_name(code: int) -> str:
    if not _is_int(code):
        return "Unknown"
    return BUS_TYPE_NAMES.get(code, "Unknown")


class RawDiskError(Exception):
    """rawdisk 模块异常基类。"""


class PrivilegeError(RawDiskError, PermissionError):
    """非管理员或权限不足时抛出。"""


class DeviceNotFoundError(RawDiskError, FileNotFoundError):
    """物理盘、卷或镜像文件不存在时抛出。"""


class UnsafeTargetError(RawDiskError):
    """目标输出路径不安全时抛出。"""


@dataclass(frozen=True)
class DiskInfo:
    number: int
    device_path: str
    model: str
    size: int
    sector_size: int
    bus_type: str
    volumes: tuple[str, ...] = ()


@dataclass(frozen=True)
class BadSector:
    offset: int
    length: int
    sector: int
    error: str


@dataclass(frozen=True)
class ImageResult:
    dest: str
    bytes_written: int
    total_bytes: int
    bad_sectors: list[BadSector]
    cancelled: bool
    completed: bool


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_sector_size(value: object) -> bool:
    return _is_int(value) and 0 < value <= MAX_SECTOR_SIZE and value & (value - 1) == 0


def _check_read_args(offset: object, length: object) -> None:
    if not _is_int(offset) or not _is_int(length) or offset < 0 or length < 0:
        raise ValueError(f"offset 和 length 必须是非负整数: {offset!r}, {length!r}")


def _privilege_message(what: str) -> str:
    return f"需要管理员权限 (Administrator) 才能{what}"


# ---------------------------------------------------------------- 操作系统后端


class OSBackend(Protocol):
    def is_admin(self) -> bool: ...
    def open_device(self, device_path: str) -> Any: ...
    def close_device(self, handle: Any) -> None: ...
    def get_device_geometry(self, handle: Any) -> tuple[int, int]: ...
    def read_aligned(self, handle: Any, offset: int, length: int) -> bytes: ...
    def list_disks(self) -> list[DiskInfo]: ...
    def get_volume_disk_numbers(self, volume: str) -> set[int]: ...
    def get_path_volume(self, path: str) -> str | None: ...


@dataclass
class _Handle:
    value: int | None
    path: str


class Win32Backend:
    """Windows 默认后端。只在方法被调用时才触碰 Win32 API。"""

    OPEN_ACCESS: int = GENERIC_READ
    _SHARE_MODE = 0x00000003  # FILE_SHARE_READ | FILE_SHARE_WRITE
    _OPEN_EXISTING = 3
    _IOCTL_LENGTH = 0x0007405C
    _IOCTL_GEOMETRY_EX = 0x000700A0
    _IOCTL_QUERY_PROPERTY = 0x002D1400
    _IOCTL_VOLUME_EXTENTS = 0x00560000

    def _kernel32(self) -> Any:
        if os.name != "nt":
            raise RawDiskError("原始设备访问仅支持 Windows")
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        dword_ptr = ctypes.POINTER(wintypes.DWORD)
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.DeviceIoControl.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
            ctypes.c_void_p, wintypes.DWORD, dword_ptr, ctypes.c_void_p,
        ]
        k32.DeviceIoControl.restype = wintypes.BOOL
        k32.SetFilePointerEx.argtypes = [
            wintypes.HANDLE, ctypes.c_longlong, ctypes.c_void_p, wintypes.DWORD,
        ]
        k32.SetFilePointerEx.restype = wintypes.BOOL
        k32.ReadFile.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, dword_ptr, ctypes.c_void_p,
        ]
        k32.ReadFile.restype = wintypes.BOOL
        k32.GetLogicalDrives.argtypes = []
        k32.GetLogicalDrives.restype = wintypes.DWORD
        return k32

    def is_admin(self) -> bool:
        if os.name != "nt":
            return False
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except (AttributeError, OSError):
            return False

    def open_device(self, device_path: str) -> Any:
        if not _DEVICE_RE.fullmatch(device_path):
            raise ValueError(f"不是受支持的设备路径: {device_path!r}")
        k32 = self._kernel32()
        value = k32.CreateFileW(
            device_path, self.OPEN_ACCESS, self._SHARE_MODE, None,
            self._OPEN_EXISTING, 0, None,
        )
        if value is None or value == ctypes.c_void_p(-1).value:
            code = ctypes.get_last_error()
            if code == 5:
                raise PrivilegeError(_privilege_message(f"打开设备: {device_path}"))
            if code in (2, 3):
                raise DeviceNotFoundError(f"设备不存在: {device_path}")
            raise RawDiskError(f"打开设备失败: {device_path} (Win32 错误 {code})")
        return _Handle(value, device_path)

    def close_device(self, handle: Any) -> None:
        if handle.value is None:
            return
        value, handle.value = handle.value, None
        self._kernel32().CloseHandle(value)

    def _ioctl(self, handle: _Handle, code: int, out_size: int, in_data: bytes = b"") -> bytes:
        from ctypes import wintypes

        if handle.value is None:
            raise RawDiskError("设备句柄已关闭")
        k32 = self._kernel32()
        in_buf = ctypes.create_string_buffer(in_data, len(in_data)) if in_data else None
        out_buf = ctypes.create_string_buffer(out_size)
        returned = wintypes.DWORD(0)
        if not k32.DeviceIoControl(
            handle.value, code, in_buf, len(in_data), out_buf, out_size,
            ctypes.byref(returned), None,
        ):
            error = ctypes.get_last_error()
            raise RawDiskError(f"DeviceIoControl 0x{code:08X} 失败 (Win32 错误 {error})")
        return out_buf.raw[: min(returned.value, out_size)]

    def get_device_geometry(self, handle: Any) -> tuple[int, int]:
        geometry = self._ioctl(handle, self._IOCTL_GEOMETRY_EX, 1024)
        if len(geometry) < 32:
            raise RawDiskError("磁盘几何信息返回过短")
        sector_size = int.from_bytes(geometry[20:24], "little")
        try:
            length = self._ioctl(handle, self._IOCTL_LENGTH, 8)
            if len(length) != 8:
                raise RawDiskError("容量信息返回长度异常")
            size = int.from_bytes(length, "little", signed=True)
        except RawDiskError:
            # 几何里的容量是整块物理盘的，卷不能拿来顶替
            if "physicaldrive" not in handle.path.lower():
                raise
            size = int.from_bytes(geometry[24:32], "little", signed=True)
        return size, sector_size

    def read_aligned(self, handle: Any, offset: int, length: int) -> bytes:
        from ctypes import wintypes

        if handle.value is None:
            raise RawDiskError("设备句柄已关闭")
        k32 = self._kernel32()
        if not k32.SetFilePointerEx(handle.value, offset, None, 0):
            raise OSError(f"定位失败 offset={offset} (Win32 错误 {ctypes.get_last_error()})")
        buffer = ctypes.create_string_buffer(length)
        done = wintypes.DWORD(0)
        if not k32.ReadFile(handle.value, buffer, length, ctypes.byref(done), None):
            raise OSError(
                f"读取失败 offset={offset} length={length} (Win32 错误 {ctypes.get_last_error()})"
            )
        return ctypes.string_at(buffer, min(done.value, length))

    def _query_model(self, handle: _Handle) -> tuple[str, str]:
        data = self._ioctl(handle, self._IOCTL_QUERY_PROPERTY, 4096, bytes(12))
        if len(data) < 32:
            return "", "Unknown"

        def text(position: int) -> str:
            start = int.from_bytes(data[position : position + 4], "little")
            if not 0 < start < len(data):
                return ""
            return data[start:].split(b"\x00", 1)[0].decode("ascii", "replace").strip()

        model = " ".join(part for part in (text(12), text(16)) if part)
        return model, bus_type_name(int.from_bytes(data[28:32], "little"))

    def list_disks(self) -> list[DiskInfo]:
        mask = self._kernel32().GetLogicalDrives()
        volumes: dict[int, list[str]] = {}
        for index in range(26):
            if mask & (1 << index):
                letter = f"{chr(ord('A') + index)}:"
                for number in self.get_volume_disk_numbers(letter):
                    volumes.setdefault(number, []).append(letter)

        disks: list[DiskInfo] = []
        for number in range(64):
            path = f"\\\\.\\PhysicalDrive{number}"
            try:
                handle = self.open_device(path)
            except PrivilegeError:
                raise
            except RawDiskError:
                continue
            try:
                size, sector_size = self.get_device_geometry(handle)
                try:
                    model, bus_type = self._query_model(handle)
                except RawDiskError:
                    model, bus_type = "", "Unknown"
                disks.append(
                    DiskInfo(number, path, model, size, sector_size, bus_type,
                             tuple(volumes.get(number, ())))
                )
            except RawDiskError:
                continue  # 例如未插卡的读卡器
            finally:
                self.close_device(handle)
        return disks

    def get_volume_disk_numbers(self, volume: str) -> set[int]:
        if not _VOLUME_RE.fullmatch(volume):
            return set()
        try:
            handle = self.open_device(f"\\\\.\\{volume.upper()}")
            try:
                data = self._ioctl(handle, self._IOCTL_VOLUME_EXTENTS, 8 + 24 * 128)
            finally:
                self.close_device(handle)
        except (RawDiskError, OSError):
            return set()
        if len(data) < 8:
            return set()
        count = min(int.from_bytes(data[:4], "little"), (len(data) - 8) // 24)
        return {int.from_bytes(data[8 + 24 * i : 12 + 24 * i], "little") for i in range(count)}

    def get_path_volume(self, path: str) -> str | None:
        drive = os.path.splitdrive(os.path.abspath(path))[0]
        if drive.startswith("\\\\?\\"):
            drive = drive[4:]
        return drive.upper() if _VOLUME_RE.fullmatch(drive) else None


def get_default_backend() -> OSBackend:
    return Win32Backend()


# ---------------------------------------------------------------- 读取器


class RawReader(ABC):
    """只读读取器接口。"""

    @property
    @abstractmethod
    def size(self) -> int: ...

    @property
    def sector_size(self) -> int:
        return DEFAULT_SECTOR_SIZE

    @property
    def bad_sectors(self) -> list[BadSector]:
        return []

    @property
    def closed(self) -> bool:
        return False

    @abstractmethod
    def read(self, offset: int, length: int) -> bytes: ...

    def close(self) -> None:
        return None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()


def _is_device_namespace(path: str) -> bool:
    normalized = path.replace("/", "\\")
    if normalized.startswith(("\\\\.\\", "\\??\\")):
        return True
    # \\?\ 只放行长路径写法 \\?\X:\ 和 \\?\UNC\
    if normalized.startswith("\\\\?\\"):
        return not re.match(r"(?:[A-Za-z]:\\|UNC\\)", normalized[4:], re.IGNORECASE)
    return False


class FileReader(RawReader):
    """镜像文件只读读取器。"""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        sector_size: int = DEFAULT_SECTOR_SIZE,
        max_read_size: int = MAX_SINGLE_READ_SIZE,
    ) -> None:
        text = os.fspath(path)
        if not isinstance(text, str) or not text or _is_device_namespace(text):
            raise ValueError(f"无效的镜像文件路径（原始设备请用 DeviceReader）: {path!r}")
        for name, value in (("sector_size", sector_size), ("max_read_size", max_read_size)):
            if not _is_int(value) or value <= 0:
                raise ValueError(f"{name} 必须是正整数: {value!r}")
        absolute = os.path.abspath(text)
        if _is_device_namespace(absolute):  # 例如 NUL 等保留设备名
            raise ValueError(f"路径指向设备: {text!r}")
        try:
            info = os.stat(absolute)
        except FileNotFoundError as exc:
            raise DeviceNotFoundError(f"镜像文件不存在: {absolute}") from exc
        if not stat.S_ISREG(info.st_mode):
            raise RawDiskError(f"不是常规文件: {absolute}")
        self.path: str = absolute
        self._file = open(absolute, "rb")
        self._size = os.fstat(self._file.fileno()).st_size
        self._sector_size = sector_size
        self._max_read_size = max_read_size

    @property
    def size(self) -> int:
        return self._size

    @property
    def sector_size(self) -> int:
        return self._sector_size

    @property
    def closed(self) -> bool:
        return self._file.closed

    def read(self, offset: int, length: int) -> bytes:
        if self.closed:
            raise ValueError("读取器已关闭")
        _check_read_args(offset, length)
        if length == 0 or offset >= self._size:
            return b""
        actual = min(length, self._size - offset)
        if actual > self._max_read_size:
            raise ValueError(f"单次读取 {actual} 字节超过上限 {self._max_read_size}")
        self._file.seek(offset)
        return self._file.read(actual)

    def close(self) -> None:
        self._file.close()


class DeviceReader(RawReader):
    """Windows 物理盘 / 卷只读读取器，自动扇区对齐、坏扇区补零。"""

    def __init__(
        self,
        device_path: str,
        *,
        backend: OSBackend | None = None,
        max_retries: int = 3,
        max_read_size: int = MAX_SINGLE_READ_SIZE,
    ) -> None:
        match = _DEVICE_RE.fullmatch(device_path) if isinstance(device_path, str) else None
        if match is None:
            raise ValueError(f"无效的设备路径: {device_path!r}")
        if not _is_int(max_retries) or max_retries < 0:
            raise ValueError(f"max_retries 必须是非负整数: {max_retries!r}")
        if not _is_int(max_read_size) or max_read_size <= 0:
            raise ValueError(f"max_read_size 必须是正整数: {max_read_size!r}")

        number, letter = match.groups()
        self.disk_number: int | None = None if number is None else int(number)
        self.volume: str | None = None if letter is None else f"{letter.upper()}:"
        self.device_path: str = (
            f"\\\\.\\{self.volume}" if number is None else f"\\\\.\\PhysicalDrive{self.disk_number}"
        )
        self.backend: OSBackend = backend if backend is not None else get_default_backend()
        self._max_retries = max_retries
        self._max_read_size = max_read_size
        self._bad: dict[int, BadSector] = {}

        if not self.backend.is_admin():
            raise PrivilegeError(_privilege_message(f"打开设备: {self.device_path}"))
        try:
            handle = self.backend.open_device(self.device_path)
        except (PrivilegeError, DeviceNotFoundError):
            raise
        except PermissionError as exc:
            raise PrivilegeError(_privilege_message(f"打开设备: {self.device_path}")) from exc
        except FileNotFoundError as exc:
            raise DeviceNotFoundError(f"设备不存在: {self.device_path}") from exc
        except OSError as exc:
            raise RawDiskError(f"打开设备失败: {self.device_path}: {exc}") from exc

        try:
            size, sector_size = self.backend.get_device_geometry(handle)
            if not _is_int(size) or size < 0 or not _valid_sector_size(sector_size):
                raise RawDiskError(f"非法的磁盘几何信息: size={size!r}, sector_size={sector_size!r}")
        except Exception as exc:
            self.backend.close_device(handle)
            raise RawDiskError(f"查询磁盘几何失败: {self.device_path}: {exc}") from exc
        except BaseException:
            self.backend.close_device(handle)
            raise
        self._handle = handle
        self._size: int = size
        self._sector_size: int = sector_size
        self._closed = False

    @property
    def size(self) -> int:
        return self._size

    @property
    def sector_size(self) -> int:
        return self._sector_size

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def bad_sectors(self) -> list[BadSector]:
        return [self._bad[key] for key in sorted(self._bad)]

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.backend.close_device(self._handle)

    def read(self, offset: int, length: int) -> bytes:
        if self._closed:
            raise ValueError("读取器已关闭")
        _check_read_args(offset, length)
        if length == 0 or offset >= self._size:
            return b""
        actual = min(length, self._size - offset)
        if actual > self._max_read_size:
            raise ValueError(f"单次读取 {actual} 字节超过上限 {self._max_read_size}")
        ss = self._sector_size
        start = offset // ss * ss
        end = (offset + actual + ss - 1) // ss * ss
        data = self._read_range(start, end - start)
        return data[offset - start : offset - start + actual]

    def _attempt(self, offset: int, length: int) -> tuple[bytes | None, str]:
        try:
            data = self.backend.read_aligned(self._handle, offset, length)
        except (OSError, RawDiskError) as exc:
            return None, str(exc) or type(exc).__name__
        if not isinstance(data, bytes) or len(data) != length:
            got = len(data) if isinstance(data, bytes) else type(data).__name__
            return None, f"畸形读取返回: 期望 {length} 字节，实际 {got}"
        return data, ""

    def _read_range(self, offset: int, length: int) -> bytes:
        """整块读；失败则二分到单扇区。递归深度不超过 log2(扇区数)+1。"""
        data, error = self._attempt(offset, length)
        if data is not None:
            return data
        ss = self._sector_size
        if length == ss:
            return self._retry_sector(offset, self._max_retries, error)
        left = length // ss // 2 * ss
        parts = []
        for part_offset, part_length in ((offset, left), (offset + left, length - left)):
            if part_length == ss:
                parts.append(self._retry_sector(part_offset, self._max_retries + 1, "读取失败"))
            else:
                parts.append(self._read_range(part_offset, part_length))
        return b"".join(parts)

    def _retry_sector(self, offset: int, attempts: int, error: str) -> bytes:
        ss = self._sector_size
        for _ in range(attempts):
            data, error = self._attempt(offset, ss)
            if data is not None:
                return data
        self._bad[offset] = BadSector(offset, ss, offset // ss, error)
        return bytes(ss)


# ---------------------------------------------------------------- 枚举与镜像


def list_disks(backend: OSBackend | None = None) -> list[DiskInfo]:
    backend = backend if backend is not None else get_default_backend()
    if not backend.is_admin():
        raise PrivilegeError(_privilege_message("枚举磁盘"))
    try:
        entries = list(backend.list_disks())
    except PrivilegeError:
        raise
    except PermissionError as exc:
        raise PrivilegeError(_privilege_message("枚举磁盘")) from exc

    result: list[DiskInfo] = []
    for entry in entries:
        if not isinstance(entry, DiskInfo):
            continue
        if not (
            _is_int(entry.number) and entry.number >= 0
            and _is_int(entry.size) and entry.size >= 0
            and _valid_sector_size(entry.sector_size)
            and isinstance(entry.model, str)
            and isinstance(entry.bus_type, str)
            and isinstance(entry.volumes, (tuple, list, set, frozenset))
        ):
            continue
        volumes = {
            v.upper() for v in entry.volumes if isinstance(v, str) and _VOLUME_RE.fullmatch(v)
        }
        result.append(
            DiskInfo(
                number=entry.number,
                device_path=f"\\\\.\\PhysicalDrive{entry.number}",
                model=entry.model.strip(),
                size=entry.size,
                sector_size=entry.sector_size,
                bus_type=entry.bus_type.strip() or "Unknown",
                volumes=tuple(sorted(volumes)),
            )
        )
    return sorted(result, key=lambda disk: disk.number)


def _resolve_target(
    dest: str | os.PathLike[str], base_dir: str | os.PathLike[str] | None
) -> tuple[Path, Path]:
    """返回 (解析前路径, 解析后路径)；不安全时抛 UnsafeTargetError。"""
    text = os.fspath(dest)
    if not isinstance(text, str) or not text or "\x00" in text:
        raise UnsafeTargetError(f"无效的目标路径: {text!r}")
    if text.replace("/", "\\").startswith(("\\\\.\\", "\\\\?\\", "\\??\\")):
        raise UnsafeTargetError(f"目标不能是设备路径: {text!r}")
    if ".." in re.split(r"[\\/]", text):
        raise UnsafeTargetError(f"目标路径不能包含 '..': {text!r}")
    raw = Path(text)
    if base_dir is not None:
        base = Path(base_dir).resolve()
        if not raw.is_absolute():
            raw = base / text
        target = raw.resolve()
        if target == base or not target.is_relative_to(base):
            raise UnsafeTargetError(f"目标路径超出 base_dir: {text!r}")
    else:
        target = raw.resolve()
    if _is_device_namespace(str(target)):
        raise UnsafeTargetError(f"目标指向设备: {text!r}")
    # NTFS 备用数据流 (file:stream) 会改到已有文件上
    if os.name == "nt" and ":" in os.path.splitdrive(str(target))[1]:
        raise UnsafeTargetError(f"目标不能是备用数据流: {text!r}")
    return raw, target


def _is_device_source(reader: object) -> bool:
    if isinstance(reader, DeviceReader):
        return True
    if any(hasattr(reader, name) for name in ("disk_number", "volume", "device_path", "backend")):
        return True
    path = getattr(reader, "path", None)
    return path is not None and _is_device_namespace(str(path))


def _source_chain(reader: object) -> list[object]:
    """读取器本身，以及它实例属性（含列表/元组）里直接持有的底层读取器，递归展开。"""
    chain: list[object] = [reader]
    seen = {id(reader)}
    for node in chain:  # 遍历中追加；seen 保证有限
        for value in list(getattr(node, "__dict__", {}).values()):
            for item in value if isinstance(value, (list, tuple)) else (value,):
                if id(item) in seen:
                    continue
                if isinstance(item, RawReader) or (
                    callable(getattr(item, "read", None)) and _is_device_source(item)
                ):
                    seen.add(id(item))
                    chain.append(item)
    return chain


def _check_device_source(source: object, target: Path, backend: OSBackend | None) -> None:
    """只有能证明目标不在源设备上才放行，任何无法判断的情况都拒绝。"""
    volume = getattr(source, "volume", None)
    disk_number = getattr(source, "disk_number", None)
    has_volume = isinstance(volume, str) and _VOLUME_RE.fullmatch(volume) is not None
    has_disk = _is_int(disk_number) and disk_number >= 0
    if (volume is None and disk_number is None) or not (
        (volume is None or has_volume) and (disk_number is None or has_disk)
    ):
        raise UnsafeTargetError("设备类数据源缺少有效的 disk_number/volume，无法确认目标不在源盘上")
    effective = backend or getattr(source, "backend", None) or get_default_backend()
    try:
        dest_vol = effective.get_path_volume(str(target))
        if not isinstance(dest_vol, str) or not _VOLUME_RE.fullmatch(dest_vol):
            raise UnsafeTargetError(f"无法判断目标所在卷（如网络路径），拒绝写入: {target}")
        dest_vol = dest_vol.upper()
        if has_volume and dest_vol == volume.upper():
            raise UnsafeTargetError(f"不能把镜像写到源卷 {dest_vol} 上")
        dest_disks = effective.get_volume_disk_numbers(dest_vol)
    except UnsafeTargetError:
        raise
    except (OSError, RawDiskError) as exc:
        raise UnsafeTargetError(f"无法判断目标所在磁盘，拒绝写入: {target}: {exc}") from exc
    if not dest_disks:
        raise UnsafeTargetError(f"无法判断目标卷 {dest_vol} 所在磁盘，拒绝写入")
    if has_disk and disk_number in dest_disks:
        raise UnsafeTargetError(f"目标卷 {dest_vol} 位于源物理盘 {disk_number} 上")


def _check_not_source(reader: RawReader, target: Path, backend: OSBackend | None) -> None:
    for source in _source_chain(reader):
        source_path = getattr(source, "path", None)
        if source_path is not None:
            if os.path.normcase(str(Path(source_path).resolve())) == os.path.normcase(str(target)):
                raise UnsafeTargetError(f"不能把镜像写到源文件自身: {target}")
        if _is_device_source(source):
            _check_device_source(source, target, backend)


def make_image(
    reader: RawReader,
    dest: str | os.PathLike[str],
    progress: Callable[[int, int], None] | None = None,
    cancel: Callable[[], bool] | None = None,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    base_dir: str | os.PathLike[str] | None = None,
    backend: OSBackend | None = None,
) -> ImageResult:
    if not _is_int(chunk_size) or not 0 < chunk_size <= MAX_SINGLE_READ_SIZE:
        raise ValueError(f"chunk_size 必须在 1..{MAX_SINGLE_READ_SIZE} 之间: {chunk_size!r}")
    if getattr(reader, "closed", False):
        raise ValueError("读取器已关闭")
    raw, target = _resolve_target(dest, base_dir)
    _check_not_source(reader, target, backend)
    if os.path.lexists(raw) or os.path.lexists(target):
        raise FileExistsError(f"目标已存在，拒绝覆盖: {target}")

    total = reader.size
    if not _is_int(total) or total < 0:
        raise RawDiskError(f"数据源容量非法: {total!r}")
    written = 0
    cancelled = False
    with open(target, "xb") as output:
        if total == 0:
            if cancel is not None and cancel():
                cancelled = True
            elif progress is not None:
                progress(0, 0)
        while written < total:
            if cancel is not None and cancel():
                cancelled = True
                break
            to_read = min(chunk_size, total - written)
            data = reader.read(written, to_read)
            if not isinstance(data, bytes) or len(data) > to_read:
                raise RawDiskError(f"读取器返回异常数据 (offset={written})")
            if not data:
                break
            output.write(data)
            written += len(data)
            if progress is not None:
                progress(written, total)

    bad = sorted(
        (b for b in getattr(reader, "bad_sectors", []) if b.offset < written),
        key=lambda b: b.offset,
    )
    return ImageResult(
        dest=str(target),
        bytes_written=written,
        total_bytes=total,
        bad_sectors=bad,
        cancelled=cancelled,
        completed=not cancelled and written == total,
    )


# ---------------------------------------------------------------- 命令行


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rawdisk.py", description="只读磁盘读取与镜像工具")
    commands = parser.add_subparsers(dest="command", required=True)

    listing = commands.add_parser("list", help="列出物理磁盘")
    listing.add_argument("--json", action="store_true")

    reading = commands.add_parser("read", help="读取字节并以十六进制输出")
    reading.add_argument("source")
    reading.add_argument("--offset", type=int, required=True)
    reading.add_argument("--length", type=int, required=True)

    imaging = commands.add_parser("image", help="制作镜像")
    imaging.add_argument("source")
    imaging.add_argument("dest")
    imaging.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE)
    imaging.add_argument("--retries", type=int, default=3)
    imaging.add_argument("--json", action="store_true")
    return parser


def _open_source(source: str, backend: OSBackend | None, retries: int = 3) -> RawReader:
    if source.startswith("\\\\.\\"):
        return DeviceReader(source, backend=backend, max_retries=retries)
    return FileReader(source)


def _run(args: argparse.Namespace, backend: OSBackend | None) -> None:
    if args.command == "list":
        disks = list_disks(backend)
        if args.json:
            print(json.dumps([asdict(disk) for disk in disks]))
            return
        if not disks:
            print("未发现物理磁盘")
        for disk in disks:
            print(
                f"[{disk.number}] {disk.device_path}  型号: {disk.model or '未知'}  "
                f"容量: {disk.size} 字节  扇区: {disk.sector_size}  总线: {disk.bus_type}  "
                f"卷: {', '.join(disk.volumes) or '-'}"
            )
    elif args.command == "read":
        with _open_source(args.source, backend) as reader:
            print(reader.read(args.offset, args.length).hex())
    else:
        with _open_source(args.source, backend, args.retries) as reader:
            result = make_image(
                reader, args.dest, chunk_size=args.chunk_size, backend=backend
            )
        if args.json:
            print(json.dumps(asdict(result)))
        else:
            state = "完成" if result.completed else "未完成"
            print(
                f"镜像{state}: {result.dest}  已写入 {result.bytes_written}/{result.total_bytes} 字节  "
                f"坏扇区 {len(result.bad_sectors)} 个"
            )


def main(argv: list[str] | None = None, *, backend: OSBackend | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        _run(args, backend)
    except PrivilegeError as exc:
        print(f"权限不足（请以管理员身份运行）: {exc}", file=sys.stderr)
        return 3
    except (RawDiskError, OSError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
