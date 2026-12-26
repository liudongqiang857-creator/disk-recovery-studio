"""分区参数页用的只读信息：分区表条目与文件系统超级块/位图。

只返回能从数据源实际读到的项目；读不到或解析失败的一律不给出，不做估计。
"""

from __future__ import annotations

import array
import struct
import uuid

from . import exfat_gpt
from . import ext4
from . import ntfs
from . import volumes

_MAX_FAT = 64 * 1024 * 1024  # 超过此大小的 FAT 不为统计已用空间而整表读取
_MAX_BITMAP = 64 * 1024 * 1024  # 分配位图上限（4 KiB 簇时约 2 TiB），超过不统计已用空间
_CHUNK = 64 * 1024  # 位图分块读取与统计的大小


def table_info(reader, warnings: list | None = None) -> tuple[str, dict]:
    """返回 (分区表类型 "GPT"/"MBR"/"", {字节偏移: PartitionInfo})。

    读盘异常记入 warnings 并返回空结果；取消照常向外抛出。
    """
    try:
        if volumes.filesystem_of(reader.read(0, 512)):
            return "", {}
        first = reader.sector_size if reader.sector_size in (512, 4096) else 512
        for sector_size in (first, 4096 if first == 512 else 512):
            try:
                table = exfat_gpt.parse_partition_table(reader, sector_size)
            except (exfat_gpt.ExFatGptError, ValueError):
                continue
            entries = {p.offset_bytes: p for p in table.partitions if p.kind != "extended"}
            return table.scheme.upper(), entries
    except volumes.Cancelled:
        raise
    except Exception as exc:
        if warnings is not None:
            warnings.append(f"读取分区表参数失败：{str(exc) or type(exc).__name__}")
    return "", {}


def _set_bits(chunks, total: int) -> int | None:
    """分块统计位图前 total 位中置 1 的个数；数据不够时返回 None。"""
    count, left = 0, total
    for chunk in chunks:
        if left < len(chunk) * 8:  # 最后一块：丢弃多余字节与末字节的填充位
            whole, rest = divmod(left, 8)
            count += int.from_bytes(chunk[:whole], "little").bit_count()
            if rest:
                count += (chunk[whole] & ((1 << rest) - 1)).bit_count()
            return count
        count += int.from_bytes(chunk, "little").bit_count()
        left -= len(chunk) * 8
    return count if not left else None


def _usage(info: dict, cluster_size: int, total: int, free: int | None = None):
    info["cluster_size"], info["total_clusters"] = cluster_size, total
    if free is not None and 0 <= free <= total:
        info["free_clusters"], info["used_clusters"] = free, total - free
        info["free_bytes"], info["used_bytes"] = free * cluster_size, (total - free) * cluster_size


def _ntfs(view, info):
    volume = ntfs.NtfsVolume(view)
    boot = volume.boot_sector
    info.update(serial=f"{boot.volume_serial:016X}", mft_lcn=boot.mft_lcn, mirror_lcn=boot.mft_mirror_lcn,
                record_size=boot.mft_record_size, index_size=boot.index_block_size)
    used = _ntfs_used(volume, boot)
    _usage(info, boot.cluster_size, boot.total_clusters, None if used is None else boot.total_clusters - used)


def _ntfs_used(volume, boot) -> int | None:
    """流式读取 $Bitmap（引擎只有整块读入的私有接口，这里用它的分块迭代器）。"""
    need = (boot.total_clusters + 7) // 8
    if need > _MAX_BITMAP:
        return None
    record = volume._load(ntfs.BITMAP_RECORD_NUMBER)
    data = record.data if record else None
    if data is None or data.flags & 0x4001 or data.real_size < need:
        return None
    if data.non_resident and sum(r.length for r in data.data_runs) * boot.cluster_size < need:
        return None
    try:
        return _set_bits(volume._iter_data(data, _CHUNK, need), boot.total_clusters)
    except ntfs.NtfsError:  # 位图损坏：其余参数仍然有效
        return None


def _exfat(view, info):
    volume = exfat_gpt.ExFatVolume(view)
    boot = volume.boot
    info.update(serial=f"{boot.volume_serial:08X}", version=f"{boot.fs_revision[0]}.{boot.fs_revision[1]:02d}")
    count, used = boot.cluster_count, None
    need, size = (count + 7) // 8, boot.bytes_per_cluster
    clusters = volume._bitmap_clusters  # 引擎没有公开接口
    if (volume.has_bitmap and need <= _MAX_BITMAP and volume._bitmap_length >= need
            and len(clusters) * size >= need):
        used = _set_bits(_exfat_chunks(view, volume, clusters, size, need), count)
    _usage(info, size, count, None if used is None else count - used)


def _exfat_chunks(view, volume, clusters, cluster_size: int, need: int):
    """按块产出分配位图，相邻簇合并读取；每块经由 reader，取消可及时生效。"""
    done = 0
    while done < need:
        index, inside = divmod(done, cluster_size)
        start = volume.cluster_to_offset(clusters[index]) + inside
        size = min(cluster_size - inside, need - done, _CHUNK)
        while (size < _CHUNK and done + size < need and not (done + size) % cluster_size
               and clusters[(done + size) // cluster_size] == clusters[(done + size) // cluster_size - 1] + 1):
            size += min(cluster_size, need - done - size, _CHUNK - size)
        chunk = view.read(start, size)
        if len(chunk) != size:
            return
        yield chunk
        done += size


def _ext4(view, info):
    volume = ext4.Ext4Volume(view)
    sb = volume.superblock
    info["uuid"] = str(uuid.UUID(bytes=sb.uuid)).upper()
    _usage(info, sb.block_size, sb.blocks_count, sum(g.free_blocks_count for g in volume.block_groups))


def _fat32(view, info):
    boot = view.read(0, 512)
    bps = struct.unpack_from("<H", boot, 0x0B)[0]
    spc, fats = boot[0x0D], boot[0x10]
    reserved = struct.unpack_from("<H", boot, 0x0E)[0]
    total = struct.unpack_from("<H", boot, 0x13)[0] or struct.unpack_from("<I", boot, 0x20)[0]
    spf = struct.unpack_from("<I", boot, 0x24)[0]
    if not bps or not spc or not spf:
        return
    serial = struct.unpack_from("<I", boot, 0x43)[0]
    info["serial"] = f"{serial >> 16:04X}-{serial & 0xFFFF:04X}"
    clusters = (total - reserved - fats * spf) // spc
    if clusters <= 0:
        return
    free, need = None, (clusters + 2) * 4
    if need <= min(spf * bps, _MAX_FAT):
        free, position = 0, 8  # 前两个表项保留
        while position < need:
            chunk = view.read(reserved * bps + position, min(volumes.CHUNK, need - position))
            if not chunk or len(chunk) % 4:
                free = None
                break
            values = array.array("I", chunk)
            free += sum(1 for v in values if not v & 0x0FFFFFFF)
            position += len(chunk)
    _usage(info, bps * spc, clusters, free)


_READERS = {"NTFS": _ntfs, "exFAT": _exfat, "ext4": _ext4, "FAT32": _fat32}


def volume_info(reader, part, warnings: list | None = None) -> dict:
    """一个分区的文件系统参数；取消会向外抛出，读盘或解析异常记入 warnings 并返回空字典。"""
    info: dict = {}
    read = _READERS.get(part.type_name)
    if read is None:
        return info
    try:
        read(exfat_gpt.SliceReader(reader, part.offset_bytes, part.size_bytes), info)
    except volumes.Cancelled:
        raise
    except Exception as exc:  # 坏扇区、损坏的卷等
        if warnings is not None:
            warnings.append(f"读取 {part.type_name} 分区参数失败（偏移 {part.offset_bytes}）："
                            f"{str(exc) or type(exc).__name__}")
        return {}
    return info
