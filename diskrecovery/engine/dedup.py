"""查找重复文件（纯标准库）。处理方式只有“移动”，本模块不删除任何文件。

scan() 按大小、再按 SHA-256 分组；move_duplicates() 把选中的副本移到所选文件夹下的
“重复文件”子文件夹（保留相对路径、不覆盖），移动前重新校验，并逐行写 CSV 清单。
"""

from __future__ import annotations

import csv
import dataclasses
import hashlib
import os
import stat
import sys
import threading
import time
from pathlib import Path

DUP_DIR = "重复文件"
CHUNK = 1024 * 1024
_REPARSE = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT：符号链接、联接点、挂载点、云端占位文件
_DRIVE_REMOVABLE = 2
# 任何盘的根目录下，这些名字（及其内部）一律视为系统位置
_SYSTEM_NAMES = ("windows", "program files", "program files (x86)", "programdata", "$recycle.bin",
                 "system volume information", "recovery")


class Cancelled(Exception):
    """用户点了“停止”。"""


class UnsafeFolderError(Exception):
    """所选文件夹不允许查重/移动。"""


@dataclasses.dataclass(frozen=True)
class FileEntry:
    path: str
    rel: str
    size: int
    mtime_ns: int


@dataclasses.dataclass
class Group:
    size: int
    sha256: str
    files: list[FileEntry]  # 第一个是默认保留项


@dataclasses.dataclass
class ScanResult:
    root: Path
    groups: list[Group]
    errors: list[tuple[str, str]]
    skipped_links: int = 0
    hardlinks: int = 0


@dataclasses.dataclass
class MoveResult:
    moved: list[tuple[str, str]]  # (原路径, 新路径)
    skipped: list[tuple[str, str]]  # (原路径, 原因)
    manifest: Path
    cancelled: bool = False


def keep_order(entry: FileEntry) -> tuple:
    """默认保留：路径最短，同长取修改时间最早。"""
    return len(entry.path), entry.mtime_ns, entry.path


# ---------------------------------------------------------------- 安全检查


def _parts(path) -> tuple[str, ...]:
    return tuple(p.casefold() for p in Path(path).parts)


def _inside(parts: tuple, base: tuple) -> bool:
    return parts[:len(base)] == base


def system_reason(folder: Path) -> str:
    """folder 是系统位置时返回原因，否则返回空串。"""
    parts = _parts(folder)
    if len(parts) > 1 and parts[1] in _SYSTEM_NAMES:
        return "系统文件夹"
    for name in ("SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "ProgramData"):
        value = os.environ.get(name)
        if value:
            base = _parts(Path(value).resolve())
            if _inside(parts, base) or _inside(base, parts):
                return "系统文件夹"
    profiles = []
    home = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    if os.path.isabs(home):
        base = _parts(Path(home).resolve())
        if _inside(base, parts):
            return "用户配置根目录（请选择其中的具体文件夹，如“下载”“图片”）"
        profiles.append(base)
    if len(parts) > 1 and parts[1] == "users":
        if len(parts) <= 3:
            return "用户配置根目录（请选择其中的具体文件夹，如“下载”“图片”）"
        profiles.append(parts[:3])
    for profile in profiles:
        data = profile + ("appdata",)
        if _inside(parts, data) and not _inside(parts, data + ("local", "temp")):
            return "程序配置文件夹 (AppData)"
    return ""


def check_folder(folder: str | os.PathLike) -> Path:
    """返回解析后的文件夹；磁盘根目录、系统位置、网络/设备路径等抛 UnsafeFolderError。"""
    text = os.fspath(folder).strip()
    if not text or not os.path.isabs(text):
        raise UnsafeFolderError("请填写本地文件夹的完整路径。")
    if text.replace("/", "\\").startswith("\\\\"):
        raise UnsafeFolderError(f"只支持本地文件夹，不支持网络或设备路径：{text}")
    try:
        path = Path(text).resolve()
    except (OSError, ValueError) as exc:
        raise UnsafeFolderError(f"无法解析路径：{text}（{exc}）") from exc
    if str(path).startswith("\\\\"):
        raise UnsafeFolderError(f"只支持本地文件夹，该路径实际指向：{path}")
    if not path.is_dir():
        raise UnsafeFolderError(f"文件夹不存在：{path}")
    if path == Path(path.anchor):
        raise UnsafeFolderError(f"不能选择磁盘根目录：{path}")
    reason = system_reason(path)
    if reason:
        raise UnsafeFolderError(f"不能选择{reason}：{path}")
    return path


def is_removable(folder: str | os.PathLike) -> bool:
    """所在盘是否为可移动盘（U 盘、存储卡）。USB 移动硬盘常报告为固定盘，判断不出。"""
    if sys.platform != "win32":
        return False
    import ctypes

    anchor = Path(folder).resolve().anchor
    return ctypes.windll.kernel32.GetDriveTypeW(anchor) == _DRIVE_REMOVABLE


# ---------------------------------------------------------------- 扫描


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE)


def _check_cancel(cancel: threading.Event | None):
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def _hash(path: str, cancel, on_bytes=None) -> tuple[str, int]:
    """分块读取，返回 (SHA256, 实际字节数)。"""
    digest, total = hashlib.sha256(), 0
    with open(path, "rb") as stream:
        while True:
            _check_cancel(cancel)
            data = stream.read(CHUNK)
            if not data:
                return digest.hexdigest(), total
            digest.update(data)
            total += len(data)
            if on_bytes:
                on_bytes(len(data))


class _Reporter:
    """限频上报：report(当前, 总数, 文字)。"""

    def __init__(self, report):
        self.report, self.last = report, 0.0

    def __call__(self, current, total, text, force=False):
        if self.report and (force or time.monotonic() - self.last >= 0.1):
            self.last = time.monotonic()
            self.report(current, max(total, 1), text)


def scan(folder, cancel: threading.Event | None = None, report=None, include_empty: bool = False) -> ScanResult:
    root = check_folder(folder)
    tell = _Reporter(report)
    errors: list[tuple[str, str]] = []
    unique: dict = {}  # 文件标识 -> FileEntry；同一文件的多个硬链接只留一个
    links = hardlinks = count = 0
    pending = [str(root)]
    while pending:
        _check_cancel(cancel)
        current = pending.pop()
        try:
            with os.scandir(current) as listing:
                entries = sorted(listing, key=lambda e: e.name)
        except OSError as exc:
            errors.append((current, str(exc)))
            continue
        for item in entries:
            _check_cancel(cancel)
            try:
                seen = item.stat(follow_symlinks=False)
                if _is_link(seen):
                    links += 1
                    continue
                if stat.S_ISDIR(seen.st_mode):
                    if not (current == str(root) and item.name.casefold() == DUP_DIR.casefold()):
                        pending.append(item.path)
                    continue
                info = os.stat(item.path, follow_symlinks=False)  # DirEntry 在 Windows 上不给文件编号
            except OSError as exc:
                errors.append((item.path, str(exc)))
                continue
            if not stat.S_ISREG(info.st_mode) or (not info.st_size and not include_empty):
                continue
            entry = FileEntry(item.path, os.path.relpath(item.path, root), info.st_size, info.st_mtime_ns)
            key = (info.st_dev, info.st_ino) if info.st_ino else item.path
            other = unique.get(key)
            if other is not None:
                hardlinks += 1
            if other is None or keep_order(entry) < keep_order(other):
                unique[key] = entry
            count += 1
            tell(0, 1, f"正在列出文件… {count}")

    sizes: dict[int, list[FileEntry]] = {}
    for entry in unique.values():
        sizes.setdefault(entry.size, []).append(entry)
    candidates = [e for same in sizes.values() if len(same) > 1 for e in same]
    total, done = sum(e.size for e in candidates), [0]
    hashes: dict[tuple[int, str], list[FileEntry]] = {}
    for n, entry in enumerate(candidates, 1):
        text = f"正在比较内容 {n}/{len(candidates)}：{os.path.basename(entry.path)}"
        start = done[0]

        def advance(size, text=text):
            done[0] += size
            tell(done[0], total, text)

        tell(start, total, text, force=n == 1)
        try:
            digest, length = _hash(entry.path, cancel, advance)
        except OSError as exc:
            errors.append((entry.path, str(exc)))
        else:
            if length == entry.size:
                hashes.setdefault((entry.size, digest), []).append(entry)
            else:
                errors.append((entry.path, "扫描期间大小发生变化"))
        done[0] = start + entry.size
    groups = [Group(size, digest, sorted(files, key=keep_order))
              for (size, digest), files in hashes.items() if len(files) > 1]
    groups.sort(key=lambda g: (-g.size * (len(g.files) - 1), keep_order(g.files[0])))
    return ScanResult(root, groups, errors, links, hardlinks)


# ---------------------------------------------------------------- 移动


def _verify(root: Path, entry: FileEntry, digest: str, cancel) -> os.stat_result:
    """文件仍在原处且内容未变时返回其状态，否则抛 OSError。"""
    path = Path(entry.path)
    if not path.parent.resolve().is_relative_to(root):
        raise OSError("所在目录已不在所选文件夹内")
    info = os.stat(entry.path, follow_symlinks=False)
    if _is_link(info) or not stat.S_ISREG(info.st_mode):
        raise OSError("不再是普通文件")
    if info.st_size != entry.size:
        raise OSError("大小已变化")
    if _hash(entry.path, cancel) != (digest, entry.size):
        raise OSError("内容已变化")
    return info


def _destination_root(root: Path) -> Path:
    """创建并返回“重复文件”子文件夹；它是链接/联接点时拒绝。"""
    base = root / DUP_DIR
    base.mkdir(exist_ok=True)
    if _is_link(os.stat(base, follow_symlinks=False)) or base.resolve() != base:
        raise UnsafeFolderError(f"“{DUP_DIR}”是链接或联接点，拒绝移入：{base}")
    return base


def _move(source: str, base: Path, rel: str) -> str:
    """改名到 base/rel；重名加序号，绝不覆盖（Windows 的 rename 本身也拒绝覆盖）。"""
    target = base / rel
    # 建目录前先解析已存在的部分：里面的联接点不能把文件带出去
    if not target.parent.resolve().is_relative_to(base):
        raise OSError("目标目录越出“重复文件”文件夹")
    target.parent.mkdir(parents=True, exist_ok=True)
    candidate, n = target, 1
    while True:
        if not os.path.lexists(candidate):
            try:
                os.rename(source, candidate)
                return str(candidate)
            except FileExistsError:
                pass
        n += 1
        candidate = target.with_name(f"{target.stem}_{n}{target.suffix}")


def _new_manifest(base: Path):
    name, n = f"移动清单_{time.strftime('%Y%m%d_%H%M%S')}", 1
    path = base / f"{name}.csv"
    while True:
        try:
            return open(path, "x", newline="", encoding="utf-8-sig", errors="backslashreplace"), path
        except FileExistsError:
            n += 1
            path = base / f"{name}_{n}.csv"


def move_duplicates(folder, selections, cancel: threading.Event | None = None, report=None) -> MoveResult:
    """selections: [(Group, 保留的 FileEntry, [要移走的 FileEntry])]。

    每组的保留项必须不在移走列表里。停止时返回已完成的部分（cancelled=True）。
    """
    root = check_folder(folder)
    selections = [(group, keep, list(moves)) for group, keep, moves in selections if moves]
    for group, keep, moves in selections:
        if keep not in group.files or keep in moves or any(m not in group.files for m in moves):
            raise ValueError("每组必须保留至少一个文件")
    base = _destination_root(root)
    total = sum(len(moves) for _g, _k, moves in selections)
    tell = _Reporter(report)
    stream, manifest = _new_manifest(base)
    result = MoveResult([], [], manifest)
    with stream:
        writer = csv.writer(stream)

        def record(source, target, keep, digest, note):
            writer.writerow([source, target, keep, digest, note])
            stream.flush()

        record("原路径", "移到哪里", "保留的是哪个", "SHA256", "结果")
        done = 0
        try:
            for group, keep, moves in selections:
                _check_cancel(cancel)
                try:
                    kept, problem = _verify(root, keep, group.sha256, cancel), ""
                except OSError as exc:
                    kept, problem = None, f"保留的文件无法确认（{exc}）"
                for entry in moves:
                    _check_cancel(cancel)
                    tell(done, total, f"正在移动 {done + 1}/{total}：{entry.rel}", force=not done)
                    done += 1
                    target, note = "", problem
                    if kept is not None:
                        try:
                            info = _verify(root, entry, group.sha256, cancel)
                            now = os.stat(keep.path, follow_symlinks=False)
                            if (now.st_size, now.st_mtime_ns) != (kept.st_size, kept.st_mtime_ns):
                                raise OSError("保留的文件刚刚发生变化")
                            if os.path.samestat(info, now):
                                raise OSError("与保留的文件是同一个文件")
                            target = _move(entry.path, base, entry.rel)
                        except OSError as exc:
                            note = str(exc)
                    if target:
                        result.moved.append((entry.path, target))
                    else:
                        result.skipped.append((entry.path, note))
                    record(entry.path, target, keep.path, group.sha256, "已移动" if target else f"跳过：{note}")
        except Cancelled:
            result.cancelled = True
    return result
