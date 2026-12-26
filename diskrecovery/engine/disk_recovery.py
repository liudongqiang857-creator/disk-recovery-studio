"""Data recovery toolkit (standard library only)."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import json
import mmap
import os
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

SECTOR_SIZE: int = 512
SUPPORTED_CARVE_TYPES: tuple = ("png", "jpg", "pdf", "zip", "sqlite")


class DiskRecoveryError(Exception):
    """Base class for module errors."""


class InvalidImageError(DiskRecoveryError):
    """Truncated image or invalid MBR / FAT32 structures."""


class EntryNotFoundError(DiskRecoveryError):
    """Requested FAT32 entry was not found."""


@dataclass
class PartitionEntry:
    index: int
    bootable: bool
    partition_type: int
    type_name: str
    start_lba: int
    sector_count: int
    offset_bytes: int
    size_bytes: int
    volume_label: str = ""


@dataclass
class Fat32Info:
    partition_offset: int
    bytes_per_sector: int
    sectors_per_cluster: int
    cluster_size: int
    reserved_sectors: int
    num_fats: int
    total_sectors: int
    sectors_per_fat: int
    root_cluster: int
    fat_offset: int
    data_offset: int
    volume_label: str


@dataclass
class FatFileEntry:
    path: str
    name: str
    is_dir: bool
    status: str
    size: int
    start_cluster: int
    attributes: int
    recovery_quality: str


@dataclass
class CarvedFile:
    index: int
    file_type: str
    offset: int
    size: int
    sha256: str
    suggested_name: str


@dataclass
class RecoveryResult:
    source: str
    output_path: str
    size: int
    sha256: str
    status: str
    recovery_quality: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_TYPE_NAMES = {
    0x01: "FAT12",
    0x04: "FAT16",
    0x06: "FAT16",
    0x0E: "FAT16",
    0x07: "NTFS/exFAT",
    0x0B: "FAT32",
    0x0C: "FAT32",
    0x05: "Extended",
    0x0F: "Extended",
    0x82: "Linux Swap",
    0x83: "Linux",
    0xEE: "GPT Protective",
}

_VALID_SPC = {1, 2, 4, 8, 16, 32, 64, 128}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require_file(image_path) -> Path:
    p = Path(image_path)
    if not p.is_file():
        raise FileNotFoundError(f"image not found: {p}")
    return p


@contextlib.contextmanager
def _open_map(path: Path) -> Iterator:
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if size == 0:
            yield b""
            return
        mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            yield mm
        finally:
            mm.close()


def _check_output_dir(image_path, output_dir) -> Path:
    out = Path(output_dir)
    if out.exists() and not out.is_dir():
        raise ValueError(f"output path is an existing file: {out}")
    try:
        same = out.resolve() == Path(image_path).resolve()
    except OSError:
        same = False
    if same:
        raise ValueError("output path must not be the source image")
    return out


def _type_name(ptype: int) -> str:
    return _TYPE_NAMES.get(ptype, f"UNKNOWN(0x{ptype:02X})")


# ---------------------------------------------------------------------------
# MBR and lost partitions
# ---------------------------------------------------------------------------

def parse_mbr(image_path) -> list:
    p = _require_file(image_path)
    with open(p, "rb") as f:
        data = f.read(512)
    if len(data) < 512 or data[510:512] != b"\x55\xaa":
        raise InvalidImageError("invalid MBR")
    result = []
    for slot in range(4):
        off = 446 + slot * 16
        e = data[off : off + 16]
        ptype = e[4]
        start_lba = struct.unpack_from("<I", e, 8)[0]
        count = struct.unpack_from("<I", e, 12)[0]
        if ptype == 0 or count == 0:
            continue
        result.append(
            PartitionEntry(
                index=slot + 1,
                bootable=(e[0] == 0x80),
                partition_type=ptype,
                type_name=_type_name(ptype),
                start_lba=start_lba,
                sector_count=count,
                offset_bytes=start_lba * 512,
                size_bytes=count * 512,
                volume_label="",
            )
        )
    return result


def _parse_vbr(sector: bytes):
    """Return dict of BPB fields or None if not a valid FAT32 VBR."""
    if len(sector) < 512:
        return None
    if sector[510:512] != b"\x55\xaa" or sector[0x52:0x5A] != b"FAT32   ":
        return None
    bps = struct.unpack_from("<H", sector, 0x0B)[0]
    spc = sector[0x0D]
    reserved = struct.unpack_from("<H", sector, 0x0E)[0]
    nfats = sector[0x10]
    total = struct.unpack_from("<I", sector, 0x20)[0]
    spf = struct.unpack_from("<I", sector, 0x24)[0]
    root = struct.unpack_from("<I", sector, 0x2C)[0]
    if bps != 512 or spc not in _VALID_SPC or reserved < 1 or nfats < 1:
        return None
    if total <= 0 or spf <= 0 or root < 2:
        return None
    if reserved + nfats * spf >= total:
        return None
    return {
        "bps": bps,
        "spc": spc,
        "reserved": reserved,
        "nfats": nfats,
        "total": total,
        "spf": spf,
        "root": root,
        "label": sector[0x47:0x52].decode("latin1").strip(),
    }


def scan_lost_partitions(image_path, sector_size: int = 512) -> list:
    p = _require_file(image_path)
    if sector_size <= 0:
        raise ValueError("sector_size must be positive")
    found = []
    size = p.stat().st_size
    with open(p, "rb") as f:
        lba = 0
        while (lba * sector_size) + 512 <= size:
            f.seek(lba * sector_size)
            sector = f.read(512)
            if len(sector) < 512:
                break
            bpb = _parse_vbr(sector)
            if bpb is None:
                lba += 1
                continue
            found.append(
                PartitionEntry(
                    index=len(found) + 1,
                    bootable=False,
                    partition_type=0x0C,
                    type_name="FAT32",
                    start_lba=lba,
                    sector_count=bpb["total"],
                    offset_bytes=lba * sector_size,
                    size_bytes=bpb["total"] * 512,
                    volume_label=bpb["label"],
                )
            )
            lba += max(1, bpb["total"])
    return found


# ---------------------------------------------------------------------------
# FAT32
# ---------------------------------------------------------------------------

def parse_fat32_info(image_path, partition_offset: int = 0) -> Fat32Info:
    if partition_offset < 0:
        raise ValueError("partition_offset must be >= 0")
    p = _require_file(image_path)
    with open(p, "rb") as f:
        f.seek(partition_offset)
        sector = f.read(512)
    bpb = _parse_vbr(sector)
    if bpb is None:
        raise InvalidImageError("invalid FAT32 boot sector")
    bps = bpb["bps"]
    return Fat32Info(
        partition_offset=partition_offset,
        bytes_per_sector=bps,
        sectors_per_cluster=bpb["spc"],
        cluster_size=bps * bpb["spc"],
        reserved_sectors=bpb["reserved"],
        num_fats=bpb["nfats"],
        total_sectors=bpb["total"],
        sectors_per_fat=bpb["spf"],
        root_cluster=bpb["root"],
        fat_offset=partition_offset + bpb["reserved"] * bps,
        data_offset=partition_offset + (bpb["reserved"] + bpb["nfats"] * bpb["spf"]) * bps,
        volume_label=bpb["label"],
    )


def fat_checksum(raw_11: bytes) -> int:
    s = 0
    for b in raw_11:
        s = (((s & 1) << 7) + (s >> 1) + b) & 0xFF
    return s


def _fat_value(f, info: Fat32Info, cluster: int, file_size: int):
    """Return FAT1 value (low 28 bits) or None if outside the image."""
    off = info.fat_offset + cluster * 4
    if off < 0 or off + 4 > file_size:
        return None
    f.seek(off)
    raw = f.read(4)
    if len(raw) < 4:
        return None
    return struct.unpack("<I", raw)[0] & 0x0FFFFFFF


def _cluster_offset(info: Fat32Info, cluster: int) -> int:
    return info.data_offset + (cluster - 2) * info.cluster_size


def _read_chain(f, info: Fat32Info, start: int, file_size: int, limit: int = -1) -> bytes:
    """Read a cluster chain following FAT1. limit<0 means unbounded."""
    out = bytearray()
    visited = set()
    c = start
    while True:
        if c < 2 or c in visited:
            break
        off = _cluster_offset(info, c)
        if off < 0 or off >= file_size:
            break
        visited.add(c)
        f.seek(off)
        out.extend(f.read(info.cluster_size))
        if 0 <= limit <= len(out):
            break
        val = _fat_value(f, info, c, file_size)
        if val is None or val >= 0x0FFFFFF8 or val == 0x0FFFFFF7 or val < 2:
            break
        c = val
    return bytes(out)


def _short_name(raw11: bytes, deleted: bool) -> str:
    first = raw11[0:1]
    if deleted:
        first = bytes([ord("_")])
    base = (first + raw11[1:8]).decode("latin1").rstrip(" ")
    ext = raw11[8:11].decode("latin1").rstrip(" ")
    return f"{base}.{ext}" if ext else base


def _deleted_quality(f, info: Fat32Info, size: int, start: int, file_size: int) -> str:
    if size == 0:
        return "good"
    if start < 2:
        return "overwritten"
    needed = (size + info.cluster_size - 1) // info.cluster_size
    for c in range(start, start + needed):
        val = _fat_value(f, info, c, file_size)
        if val is None or val != 0:
            return "overwritten"
        if _cluster_offset(info, c) + info.cluster_size > file_size:
            return "overwritten"
    return "good"


def list_fat32_entries(
    image_path,
    partition_offset: int = 0,
    include_deleted: bool = True,
    include_dirs: bool = False,
) -> list:
    info = parse_fat32_info(image_path, partition_offset)
    p = Path(image_path)
    file_size = p.stat().st_size
    entries: list = []
    visited_dirs = {info.root_cluster}

    with open(p, "rb") as f:

        def walk(dir_cluster: int, prefix: str) -> None:
            data = _read_chain(f, info, dir_cluster, file_size)
            lfn_parts: dict = {}
            lfn_last = 0
            lfn_sum = -1
            lfn_active = False

            def reset() -> None:
                nonlocal lfn_parts, lfn_last, lfn_sum, lfn_active
                lfn_parts = {}
                lfn_last = 0
                lfn_sum = -1
                lfn_active = False

            subdirs = []
            for pos in range(0, len(data) - 31, 32):
                e = data[pos : pos + 32]
                if e[0] == 0x00:
                    break
                attr = e[11]
                if attr == 0x0F:
                    if e[0] == 0xE5:
                        reset()
                        continue
                    chars = e[1:11] + e[14:26] + e[28:32]
                    if e[0] & 0x40:
                        seq = e[0] & 0x1F
                        if seq < 1:
                            reset()
                            continue
                        lfn_parts = {seq: chars}
                        lfn_last = seq
                        lfn_sum = e[13]
                        lfn_active = True
                    else:
                        if lfn_active and e[0] == lfn_last - 1 and e[13] == lfn_sum:
                            lfn_parts[e[0]] = chars
                            lfn_last = e[0]
                        else:
                            reset()
                    continue
                if (attr & 0x08) != 0:
                    reset()
                    continue

                raw11 = bytes(e[0:11])
                is_dir = bool(attr & 0x10)
                start = (
                    (struct.unpack_from("<H", e, 20)[0] << 16) | struct.unpack_from("<H", e, 26)[0]
                ) & 0x0FFFFFFF
                size = 0 if is_dir else struct.unpack_from("<I", e, 28)[0]
                if e[0] == 0xE5:
                    status = "deleted"
                    reset()
                    name = _short_name(raw11, True)
                else:
                    status = "active"
                    name = None
                    if lfn_active and lfn_last == 1 and lfn_sum == fat_checksum(raw11):
                        raw = b"".join(lfn_parts[i] for i in sorted(lfn_parts))
                        text = raw.decode("utf-16le", errors="replace")
                        if "\x00" in text:
                            text = text.split("\x00", 1)[0]
                        text = text.rstrip("\uffff")
                        if text:
                            name = text
                    reset()
                    if name is None:
                        name = _short_name(raw11, False)
                if name in (".", ".."):
                    continue

                if is_dir:
                    quality = "n/a"
                elif status == "active":
                    quality = "good"
                else:
                    quality = _deleted_quality(f, info, size, start, file_size)

                path = f"{prefix}/{name}"
                entries.append(
                    FatFileEntry(
                        path=path,
                        name=name,
                        is_dir=is_dir,
                        status=status,
                        size=size,
                        start_cluster=start,
                        attributes=attr,
                        recovery_quality=quality,
                    )
                )
                if is_dir and status == "active" and start >= 2:
                    subdirs.append((start, path))

            for start, path in subdirs:
                if start in visited_dirs:
                    continue
                visited_dirs.add(start)
                walk(start, path)

        walk(info.root_cluster, "")

    result = [
        e
        for e in entries
        if (include_deleted or e.status != "deleted") and (include_dirs or not e.is_dir)
    ]
    result.sort(key=lambda e: (e.path, 0 if e.status == "active" else 1, e.start_cluster))
    return result


def read_fat32_file(image_path, entry: FatFileEntry, partition_offset: int = 0) -> bytes:
    if entry.is_dir:
        raise ValueError("cannot read a directory as a file")
    info = parse_fat32_info(image_path, partition_offset)
    if entry.size == 0 or entry.start_cluster < 2:
        return b""
    p = Path(image_path)
    file_size = p.stat().st_size
    with open(p, "rb") as f:
        if entry.status == "active":
            data = _read_chain(f, info, entry.start_cluster, file_size, limit=entry.size)
            return data[: entry.size]
        needed = (entry.size + info.cluster_size - 1) // info.cluster_size
        off = _cluster_offset(info, entry.start_cluster)
        if off < 0 or off >= file_size:
            return b""
        length = min(needed * info.cluster_size, file_size - off)
        f.seek(off)
        return f.read(length)[: entry.size]


def _safe_target(root: Path, entry_path: str) -> Path:
    parts = []
    for seg in entry_path.lstrip("/").split("/"):
        seg = seg.replace("\\", "_").replace(":", "_").replace("\x00", "_")
        if seg in ("", ".", ".."):
            seg = "_"
        parts.append(seg)
    target = root.joinpath(*parts)
    root_res = root.resolve()
    try:
        target.resolve().relative_to(root_res)
    except ValueError:
        raise ValueError(f"path escapes output directory: {entry_path}")
    return target


def recover_fat32_files(
    image_path,
    output_dir,
    partition_offset: int = 0,
    deleted_only: bool = False,
    target_path=None,
) -> list:
    out = _check_output_dir(image_path, output_dir)
    entries = list_fat32_entries(
        image_path, partition_offset=partition_offset, include_deleted=True, include_dirs=False
    )
    if deleted_only:
        entries = [e for e in entries if e.status == "deleted"]
    if target_path is not None:
        norm = target_path.replace("\\", "/")
        if not norm.startswith("/"):
            norm = "/" + norm
        norm = norm.lower()
        entries = [e for e in entries if e.path.lower() == norm]
        if not entries:
            raise EntryNotFoundError(f"entry not found: {target_path}")

    out.mkdir(parents=True, exist_ok=True)
    used = set()
    results = []
    for entry in entries:
        target = _safe_target(out, entry.path)
        n = 1
        candidate = target
        while str(candidate).lower() in used:
            n += 1
            stem, ext = os.path.splitext(target.name)
            candidate = target.with_name(f"{stem}_{n}{ext}")
        used.add(str(candidate).lower())
        data = read_fat32_file(image_path, entry, partition_offset)
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_bytes(data)
        quality = entry.recovery_quality if entry.recovery_quality in ("good", "overwritten") else "good"
        results.append(
            RecoveryResult(
                source=entry.path,
                output_path=str(candidate),
                size=len(data),
                sha256=_sha256(data),
                status=entry.status,
                recovery_quality=quality,
            )
        )
    return results


# ---------------------------------------------------------------------------
# File carving
# ---------------------------------------------------------------------------

_SQLITE_MAGIC = b"SQLite format 3\x00"


def _match_at(data, pos: int, ftype: str, size: int, max_file_size: int):
    """Return end offset if a file of ftype starts at pos, else None."""
    limit = min(size, pos + max_file_size)
    if ftype == "png":
        if data[pos : pos + 8] != b"\x89PNG\r\n\x1a\n":
            return None
        fp = data.find(b"\x00\x00\x00\x00IEND\xae\x42\x60\x82", pos + 8, limit)
        return None if fp < 0 else fp + 12
    if ftype == "jpg":
        if data[pos : pos + 3] != b"\xff\xd8\xff":
            return None
        fp = data.find(b"\xff\xd9", pos + 3, limit)
        return None if fp < 0 else fp + 2
    if ftype == "pdf":
        if data[pos : pos + 5] != b"%PDF-":
            return None
        fp = data.find(b"%%EOF", pos + 5, limit)
        return None if fp < 0 else fp + 5
    if ftype == "zip":
        if data[pos : pos + 4] != b"PK\x03\x04":
            return None
        start = pos + 4
        while True:
            ep = data.find(b"PK\x05\x06", start, limit)
            if ep < 0:
                return None
            if ep + 22 <= limit:
                clen = struct.unpack_from("<H", data[ep + 20 : ep + 22], 0)[0]
                if ep + 22 + clen <= limit:
                    return ep + 22 + clen
            start = ep + 1
    if ftype == "sqlite":
        if data[pos : pos + 16] != _SQLITE_MAGIC or size - pos < 100:
            return None
        head = data[pos : pos + 100]
        raw_ps = struct.unpack_from(">H", head, 16)[0]
        page_size = 65536 if raw_ps == 1 else raw_ps
        if not (512 <= page_size <= 65536) or (page_size & (page_size - 1)) != 0:
            return None
        page_count = struct.unpack_from(">I", head, 28)[0]
        if page_count < 1:
            return None
        total = page_size * page_count
        if total <= max_file_size and pos + total <= size:
            return pos + total
        return None
    return None


def carve_files(
    image_path,
    file_types=None,
    max_file_size: int = 16 * 1024 * 1024,
    sector_aligned: bool = True,
    sector_size: int = 512,
) -> list:
    p = _require_file(image_path)
    if max_file_size <= 0 or sector_size <= 0:
        raise ValueError("max_file_size and sector_size must be positive")
    if file_types is None:
        enabled = list(SUPPORTED_CARVE_TYPES)
    else:
        wanted = {str(t).lower() for t in file_types}
        if not wanted or any(t not in SUPPORTED_CARVE_TYPES for t in wanted):
            raise ValueError("invalid carve file types")
        enabled = [t for t in SUPPORTED_CARVE_TYPES if t in wanted]

    step = sector_size if sector_aligned else 1
    carved = []
    with _open_map(p) as data:
        size = len(data)
        pos = 0
        while pos < size:
            hit = None
            for ftype in enabled:
                end = _match_at(data, pos, ftype, size, max_file_size)
                if end is not None and end > pos:
                    hit = (ftype, end)
                    break
            if hit is None:
                pos += step
                continue
            ftype, end = hit
            index = len(carved) + 1
            blob = bytes(data[pos:end])
            carved.append(
                CarvedFile(
                    index=index,
                    file_type=ftype,
                    offset=pos,
                    size=end - pos,
                    sha256=_sha256(blob),
                    suggested_name=f"carved_{index:04d}_0x{pos:08x}.{ftype}",
                )
            )
            if sector_aligned:
                pos = ((end + sector_size - 1) // sector_size) * sector_size
            else:
                pos = end
    carved.sort(key=lambda c: c.offset)
    return carved


def extract_carved_files(
    image_path,
    output_dir,
    carved_files=None,
    file_types=None,
    max_file_size: int = 16 * 1024 * 1024,
    sector_aligned: bool = True,
    sector_size: int = 512,
) -> list:
    p = _require_file(image_path)
    out = _check_output_dir(image_path, output_dir)
    if carved_files is None:
        carved_files = carve_files(
            image_path,
            file_types=file_types,
            max_file_size=max_file_size,
            sector_aligned=sector_aligned,
            sector_size=sector_size,
        )
    out.mkdir(parents=True, exist_ok=True)
    results = []
    with open(p, "rb") as f:
        for c in carved_files:
            f.seek(c.offset)
            data = f.read(c.size)
            target = out / Path(c.suggested_name).name
            target.write_bytes(data)
            results.append(
                RecoveryResult(
                    source=c.suggested_name,
                    output_path=str(target),
                    size=len(data),
                    sha256=_sha256(data),
                    status="carved",
                    recovery_quality="good",
                )
            )
    return results


# ---------------------------------------------------------------------------
# Sector reading and hex dump
# ---------------------------------------------------------------------------

def read_sectors(image_path, start_lba: int, count: int = 1, sector_size: int = 512) -> bytes:
    p = _require_file(image_path)
    if start_lba < 0 or count <= 0 or sector_size <= 0:
        raise ValueError("invalid sector arguments")
    start = start_lba * sector_size
    length = count * sector_size
    if start + length > p.stat().st_size:
        raise ValueError("sector read out of range")
    with open(p, "rb") as f:
        f.seek(start)
        return f.read(length)


def format_hex_dump(data: bytes, base_offset: int = 0, width: int = 16) -> str:
    if base_offset < 0 or width <= 0:
        raise ValueError("invalid hex dump arguments")
    if not data:
        return ""
    lines = []
    for i in range(0, len(data), width):
        chunk = data[i : i + width]
        hex_part = " ".join(f"{b:02X}" for b in chunk)
        ascii_part = "".join(chr(b) if 0x20 <= b <= 0x7E else "." for b in chunk)
        lines.append(f"{base_offset + i:08X}  {hex_part:<{width * 3 - 1}}  |{ascii_part}|")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="disk_recovery", description="Disk data recovery tool")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("info")
    p.add_argument("image")
    p.add_argument("--scan-lost", action="store_true")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("list")
    p.add_argument("image")
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--deleted-only", action="store_true")
    p.add_argument("--include-dirs", action="store_true")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("recover-fat")
    p.add_argument("image")
    p.add_argument("--output", required=True)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--deleted-only", action="store_true")
    p.add_argument("--path", default=None)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("carve")
    p.add_argument("image")
    p.add_argument("--output", default=None)
    p.add_argument("--types", default=None)
    p.add_argument("--max-size", type=int, default=16 * 1024 * 1024)
    p.add_argument("--unaligned", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("hex")
    p.add_argument("image")
    p.add_argument("--lba", type=int, required=True)
    p.add_argument("--count", type=int, default=1)
    p.add_argument("--sector-size", type=int, default=512)
    return parser


def _usage_error(msg: str) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return 2


def _dump_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _cmd_info(args) -> int:
    size = os.path.getsize(args.image)
    try:
        parts = parse_mbr(args.image)
        mbr_valid = True
    except InvalidImageError:
        parts = []
        mbr_valid = False
    lost = scan_lost_partitions(args.image) if args.scan_lost else []
    if args.json:
        _dump_json(
            {
                "image_path": str(args.image),
                "image_size": size,
                "mbr_valid": mbr_valid,
                "partitions": [dataclasses.asdict(x) for x in parts],
                "lost_partitions": [dataclasses.asdict(x) for x in lost],
            }
        )
        return 0
    print(f"Image: {args.image}")
    print(f"Size: {size} bytes")
    print(f"MBR valid: {mbr_valid}")
    for x in parts:
        print(
            f"  #{x.index} {x.type_name} (0x{x.partition_type:02X}) boot={x.bootable} "
            f"start_lba={x.start_lba} sectors={x.sector_count}"
        )
    if args.scan_lost:
        print("Lost partitions:")
        for x in lost:
            print(
                f"  #{x.index} {x.type_name} label={x.volume_label!r} "
                f"start_lba={x.start_lba} sectors={x.sector_count}"
            )
    return 0


def _cmd_list(args) -> int:
    if args.offset < 0:
        return _usage_error("--offset must be >= 0")
    entries = list_fat32_entries(
        args.image,
        partition_offset=args.offset,
        include_deleted=True,
        include_dirs=args.include_dirs,
    )
    if args.deleted_only:
        entries = [e for e in entries if e.status == "deleted"]
    if args.json:
        _dump_json([dataclasses.asdict(e) for e in entries])
    else:
        for e in entries:
            kind = "DIR " if e.is_dir else "FILE"
            print(f"{e.status:<8} {kind} {e.size:>10} {e.recovery_quality:<11} {e.path}")
    return 0


def _cmd_recover_fat(args) -> int:
    if args.offset < 0:
        return _usage_error("--offset must be >= 0")
    results = recover_fat32_files(
        args.image,
        args.output,
        partition_offset=args.offset,
        deleted_only=args.deleted_only,
        target_path=args.path,
    )
    if args.json:
        _dump_json([dataclasses.asdict(r) for r in results])
    else:
        for r in results:
            print(f"{r.source} -> {r.output_path} ({r.size} bytes, {r.recovery_quality})")
    return 0


def _cmd_carve(args) -> int:
    if args.max_size <= 0:
        return _usage_error("--max-size must be positive")
    types = None
    if args.types is not None:
        types = [t.strip().lower() for t in args.types.split(",") if t.strip()]
        if not types or any(t not in SUPPORTED_CARVE_TYPES for t in types):
            return _usage_error("invalid --types, supported: " + ",".join(SUPPORTED_CARVE_TYPES))
    if not args.dry_run and not args.output:
        return _usage_error("--output is required unless --dry-run is given")
    aligned = not args.unaligned
    if args.dry_run:
        carved = carve_files(
            args.image, file_types=types, max_file_size=args.max_size, sector_aligned=aligned
        )
        if args.json:
            _dump_json([dataclasses.asdict(c) for c in carved])
        else:
            for c in carved:
                print(f"{c.index:04d} {c.file_type:<6} offset=0x{c.offset:08x} size={c.size} sha256={c.sha256}")
        return 0
    results = extract_carved_files(
        args.image,
        args.output,
        file_types=types,
        max_file_size=args.max_size,
        sector_aligned=aligned,
    )
    if args.json:
        _dump_json([dataclasses.asdict(r) for r in results])
    else:
        for r in results:
            print(f"{r.source} -> {r.output_path} ({r.size} bytes)")
    return 0


def _cmd_hex(args) -> int:
    if args.lba < 0 or args.count <= 0 or args.sector_size <= 0:
        return _usage_error("--lba must be >= 0; --count and --sector-size must be positive")
    data = read_sectors(args.image, args.lba, args.count, args.sector_size)
    print(format_hex_dump(data, base_offset=args.lba * args.sector_size))
    return 0


def main(argv=None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    handlers = {
        "info": _cmd_info,
        "list": _cmd_list,
        "recover-fat": _cmd_recover_fat,
        "carve": _cmd_carve,
        "hex": _cmd_hex,
    }
    try:
        return handlers[args.command](args)
    except (DiskRecoveryError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
