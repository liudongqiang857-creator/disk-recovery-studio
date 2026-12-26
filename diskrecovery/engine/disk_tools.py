"""界面用的镜像写操作封装（分区表、格式化、备份/还原、克隆、擦除）。

只处理普通的原始镜像文件：物理磁盘、VHD/VMDK/VDI、RAID 数据源一律拒绝。
每次修改分区表前，先把备份文件写到镜像文件之外。
"""

from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path

from . import formatter
from . import imaging
from . import partition_edit as pe
from . import rawdisk
from . import vdisk
from . import volumes

SECTOR = 512


class ToolError(Exception):
    pass


def writable_path(reader) -> str:
    """reader 是可写镜像时返回其路径，否则抛 ToolError 说明原因。"""
    if type(reader) is not rawdisk.FileReader:
        raise ToolError("写功能只支持原始镜像文件（img/bin/raw/dd）；"
                        "物理磁盘、VHD/VMDK/VDI 和 RAID 数据源一律只读。\n"
                        "可先用“制作磁盘镜像”转成 .img 再操作。")
    with open(reader.path, "rb") as f:
        head = f.read(SECTOR)
        f.seek(max(0, os.fstat(f.fileno()).st_size - SECTOR))
        tail = f.read(SECTOR)
    if (head.startswith((vdisk.VMDK_HEADER, vdisk.VMDK_SPARSE_MAGIC))
            or head[64:68] == vdisk.VDI_SIGNATURE.to_bytes(4, "little")
            or tail.startswith(vdisk.VHD_COOKIE)):
        raise ToolError("该文件内容是虚拟磁盘格式（VHD/VMDK/VDI），为避免损坏容器，不允许写入。")
    return reader.path


@contextlib.contextmanager
def open_writer(path):
    with open(path, "r+b") as handle:
        yield pe.FileImageWriter(handle)


def whole_volume(path) -> str | None:
    """镜像整体是一个文件系统（没有分区表）时返回其类型，否则返回 None。"""
    with rawdisk.FileReader(path) as reader:
        parts, _ = volumes.table_partitions(reader)
    return parts[0].type_name if parts and parts[0].source == "整卷" else None


def _clear_volume_signature(writer) -> list[tuple[int, bytes]]:
    """清除整卷文件系统的识别标识（FAT32/NTFS/exFAT 在扇区 0，ext 在扇区 2）。

    返回被改扇区的原始字节，供失败时写回。
    """
    head = writer.read(0, SECTOR)
    fields = []
    if head[3:11] in (b"NTFS    ", b"EXFAT   "):
        fields.append((3, 8))
    if head[0x52:0x5A] == b"FAT32   ":
        fields.append((0x52, 8))
    if writer.size >= 2048 and volumes.is_ext(writer.read(0, 2048)):
        fields.append((1080, 2))
    originals = []
    for offset, length in fields:
        base = offset // SECTOR * SECTOR
        sector = writer.read(base, SECTOR)
        originals.append((base, sector))
        inside = offset - base
        writer.write(base, sector[:inside] + bytes(length) + sector[inside + length:])
    writer.flush()
    return originals


def _new_table(writer, scheme: str, whole: bool) -> None:
    originals = _clear_volume_signature(writer) if whole else []
    try:
        pe.create_partition_table(writer, scheme)
    except BaseException:
        for offset, data in reversed(originals):
            writer.write(offset, data)
        writer.flush()
        raise


def current_table(path):
    """当前分区表；没有可解析的分区表时返回 None。整卷文件系统也视为没有分区表。"""
    with rawdisk.FileReader(path) as reader:
        head = reader.read(0, 2048)
    if volumes.filesystem_of(head[:SECTOR]):
        return None
    with open_writer(path) as writer:
        try:
            table = pe.read_partition_table(writer)
        except pe.ValidationError:
            return None
    return None if volumes.is_ext(head) and not table.partitions else table


def _snapshot(writer, extra_spans=()):
    """当前分区表扇区 + extra_spans（(起始扇区, 扇区数)）的原始字节备份。"""
    total = writer.size // SECTOR
    try:
        table = pe.backup_partition_table(writer)
        scheme, spans = table.scheme, [(o // SECTOR, len(d) // SECTOR) for o, d in table.regions]
    except pe.ValidationError:
        scheme, spans = None, []
    spans += [(a, n) for a, n in extra_spans]
    merged: list[list[int]] = []
    for start, count in sorted(spans):
        start, end = max(0, start), min(total, start + count)
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    if not merged:
        return None
    regions = tuple((a * SECTOR, writer.read(a * SECTOR, (b - a) * SECTOR)) for a, b in merged)
    return pe.PartitionTableBackup(scheme, SECTOR, writer.size, regions, pe._digest(regions))


def _save_backup(backup, image, directory) -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"{Path(image).name}.分区表备份_{time.strftime('%Y%m%d_%H%M%S')}"
    n = 1
    while True:
        path = directory / (f"{stem}.ptbk" if n == 1 else f"{stem}_{n}.ptbk")
        try:
            pe.save_partition_table_backup(backup, path)
            return path
        except FileExistsError:
            n += 1


def edit_table(path, action: str, params: dict, backup_dir) -> Path | None:
    """action: new/create/delete/type/active/resize/restore。返回写前备份文件路径。"""
    whole = action == "new" and whole_volume(path) is not None
    with open_writer(path) as writer:
        total = writer.size // SECTOR
        extra = ()
        if action == "new":
            extra = ((0, 34), (total - 33, 33)) if params["scheme"] == "gpt" else ((0, 2), (total - 1, 1))
            if whole:
                extra += ((0, 4),)  # 含 ext 超级块所在扇区
        elif action == "restore":
            loaded = pe.load_partition_table_backup(params["file"])
            extra = tuple((o // SECTOR, len(d) // SECTOR) for o, d in loaded.regions)
        backup = _snapshot(writer, extra)
        saved = _save_backup(backup, path, backup_dir) if backup is not None else None
        try:
            if action == "new":
                _new_table(writer, params["scheme"], whole)
            elif action == "create":
                pe.create_partition(writer, params["start"], params["end"], **params["type"])
            elif action == "delete":
                pe.delete_partition(writer, params["id"])
            elif action == "type":
                pe.change_partition_type(writer, params["id"], **params["type"])
            elif action == "active":
                pe.set_active_partition(writer, params["id"])
            elif action == "resize":
                pe.resize_partition(writer, params["id"], params["start"], params["end"])
            elif action == "restore":
                pe.restore_partition_table(writer, loaded)
            else:
                raise ToolError(f"未知操作: {action}")
        except Exception as exc:
            raise ToolError(f"{exc}\n\n操作前的分区表备份：{saved}") from exc
    return saved


def format_volume(path, start: int, count: int, filesystem: str, label: str) -> None:
    with open_writer(path) as writer:
        formatter.format_partition(writer, start, count, filesystem, volume_label=label or "NO NAME")


def backup_volume(path, start: int, count: int, dest) -> imaging.ImagingResult:
    with rawdisk.FileReader(path) as reader:
        volumes.check_destination(reader, dest)
        return imaging.backup_partition(reader, start, count, dest)


def restore_volume(path, source, start: int, count: int) -> imaging.ImagingResult:
    """把备份写回分区；备份大于分区时拒绝，避免覆盖后续分区。"""
    size = os.path.getsize(source)
    if size > count * SECTOR:
        raise ToolError(f"备份（{size} 字节）大于目标分区（{count * SECTOR} 字节），拒绝还原。")
    with rawdisk.FileReader(path) as reader, open_writer(path) as writer:
        return imaging.restore_partition(reader, source, writer, start)


def clone(path, dest) -> imaging.ImagingResult:
    """克隆到新文件；不覆盖已有文件，失败时删除本次创建的半成品。"""
    with rawdisk.FileReader(path) as reader:
        _, target = rawdisk._resolve_target(dest, None)
        volumes.check_destination(reader, target)
        if os.path.lexists(dest) or os.path.lexists(target):
            raise ToolError(f"目标已存在，拒绝覆盖: {target}")
        handle = open(target, "xb")
        try:
            with handle:
                handle.truncate(reader.size)
            with open_writer(target) as writer:
                return imaging.clone_image(reader, writer)
        except BaseException:
            target.unlink(missing_ok=True)
            raise


def erase(path, confirm: str, backup_dir) -> Path | None:
    """整个镜像清零；confirm 必须是 imaging.ERASE_PHRASE。返回分区表备份路径。"""
    if confirm != imaging.ERASE_PHRASE:
        raise ToolError("确认词不正确，未擦除。")
    saved = None
    with open_writer(path) as writer:
        if current_table(path) is not None:
            saved = _save_backup(pe.backup_partition_table(writer), path, backup_dir)
        imaging.erase_image(writer, confirm=confirm)
    return saved
