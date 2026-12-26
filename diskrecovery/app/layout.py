"""分区条与分区参数用到的几何计算和配色常量。"""

from __future__ import annotations

import dataclasses

FS_COLORS = {"NTFS": "#a85a00", "FAT32": "#2f37c8", "exFAT": "#0b7a43", "ext4": "#8a2a9e"}
OTHER_COLOR = "#555b66"
SELECT_COLOR = "#ff1f7a"
PAPER = "#fffff0"
CHS_HEADS, CHS_SECTORS = 255, 63  # CHS 列由 LBA 按此通行几何换算
MIN_GAP = 1 << 20  # 小于 1 MiB 的空隙视为对齐间隔，不单独显示
TABLE_SOURCES = ("分区表", "GPT")


@dataclasses.dataclass
class Segment:
    kind: str  # part / free
    index: int  # 分区序号，或第几段未分配空间
    offset: int
    size: int


def disk_segments(partitions, total: int, min_gap: int = MIN_GAP) -> list[Segment]:
    """按偏移排列的分区与未分配空间。"""
    segments, cursor, free = [], 0, 0
    for i, p in sorted(enumerate(partitions), key=lambda pair: pair[1].offset_bytes):
        if p.offset_bytes - cursor >= min_gap:
            segments.append(Segment("free", free, cursor, p.offset_bytes - cursor))
            free += 1
        segments.append(Segment("part", i, p.offset_bytes, p.size_bytes))
        cursor = max(cursor, p.offset_bytes + p.size_bytes)
    if total - cursor >= min_gap or not segments:
        segments.append(Segment("free", free, cursor, max(total - cursor, 0)))
    return segments


def segment_widths(sizes: list[int], width: float, minimum: float) -> list[float]:
    """按容量分配像素，但每段至少 minimum，保证小分区可见可点。"""
    count = len(sizes)
    if count * minimum >= width:
        return [width / count] * count
    spare, total = width - count * minimum, max(sum(sizes), 1)
    return [minimum + spare * size / total for size in sizes]


def chs(lba: int) -> tuple[int, int, int]:
    return lba // (CHS_HEADS * CHS_SECTORS), lba // CHS_SECTORS % CHS_HEADS, lba % CHS_SECTORS + 1
