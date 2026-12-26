"""测试公用的合成镜像与内存假“物理磁盘”。绝不打开任何真实设备。"""

import struct

import test_disk_recovery as core
import test_exfat_gpt as xt
import test_ntfs as nt

from diskrecovery.engine import rawdisk

SECTOR = 512
MIB = 2048  # 扇区


class FakeBackend:
    """内存中的“物理磁盘”。dest_disks 表示保存目标所在的磁盘号。"""

    def __init__(self, data: bytes, admin=True, dest_disks=(0,), bad=()):
        self.data, self.admin, self.dest_disks, self.bad = data, admin, set(dest_disks), set(bad)
        self.opened, self.closed = [], 0

    def is_admin(self):
        return self.admin

    def open_device(self, path):
        self.opened.append(path)
        return 1

    def close_device(self, handle):
        self.closed += 1

    def get_device_geometry(self, handle):
        return len(self.data), SECTOR

    def read_aligned(self, handle, offset, length):
        if any(offset <= s * SECTOR < offset + length for s in self.bad):
            raise OSError("模拟坏扇区")
        return self.data[offset:offset + length]

    def list_disks(self):
        return [rawdisk.DiskInfo(number=7, device_path="\\\\.\\PhysicalDrive7", model="假 U 盘",
                                 size=len(self.data), sector_size=SECTOR, bus_type="USB", volumes=("Z:",))]

    def get_volume_disk_numbers(self, volume):
        return self.dest_disks

    def get_path_volume(self, path):
        return "C:"


def exfat_bytes() -> bytes:
    return bytes(xt.exfat_image())


def exfat_in_mbr() -> bytes:
    volume = exfat_bytes()
    disk = bytearray(8 * SECTOR)
    disk[510:512] = b"\x55\xaa"
    xt.mbr_entry(disk, 0, 0x07, 8, len(volume) // SECTOR)
    return bytes(disk) + volume


def ntfs_in_gpt() -> bytes:
    volume = nt.build_volume()
    sectors, first = len(volume) // SECTOR, 34
    total = first + sectors + 40
    disk = bytearray(total * SECTOR)
    disk[510:512] = b"\x55\xaa"
    xt.mbr_entry(disk, 0, 0xEE, 1, total - 1)
    entry = bytearray(128)
    entry[:16] = bytes(range(1, 17))
    entry[16:32] = bytes(range(17, 33))
    struct.pack_into("<QQ", entry, 32, first, first + sectors - 1)
    entries = bytes(entry)
    disk[2 * SECTOR:2 * SECTOR + 128] = entries
    backup_entries = total - 33
    disk[backup_entries * SECTOR:backup_entries * SECTOR + 128] = entries
    last = backup_entries - 1
    xt.gpt_header(disk, 1, total - 1, first, last, 2, entries)
    xt.gpt_header(disk, total - 1, 1, first, last, backup_entries, entries)
    disk[first * SECTOR:(first + sectors) * SECTOR] = volume
    return bytes(disk)


def gap_image() -> bytes:
    """8 MiB：空闲、exFAT 分区、空闲（内有一张 PNG）、exFAT 分区、空闲。"""
    volume = exfat_bytes()
    count = len(volume) // SECTOR
    disk = bytearray(8 * MIB * SECTOR)
    disk[510:512] = b"\x55\xaa"
    for slot, start in enumerate((2 * MIB, 5 * MIB)):
        xt.mbr_entry(disk, slot, 0x07, start, count)
        disk[start * SECTOR:start * SECTOR + len(volume)] = volume
    png = core.make_sample_png()
    disk[4 * MIB * SECTOR:4 * MIB * SECTOR + len(png)] = png
    return bytes(disk)


def in_mbr(volume: bytes, kind: int, start: int = 8) -> bytes:
    disk = bytearray(start * SECTOR)
    disk[510:512] = b"\x55\xaa"
    xt.mbr_entry(disk, 0, kind, start, len(volume) // SECTOR)
    return bytes(disk) + volume


def raid5_members(data: bytes, unit: int = 512, disks: int = 3) -> list[bytes]:
    """left-symmetric RAID5 成员。"""
    stripe = unit * (disks - 1)
    data = data.ljust((len(data) + stripe - 1) // stripe * stripe, b"\0")
    members = [bytearray() for _ in range(disks)]
    for row in range(len(data) // stripe):
        chunks = [data[row * stripe + i * unit:row * stripe + (i + 1) * unit] for i in range(disks - 1)]
        parity = disks - 1 - row % disks
        value = 0
        for chunk in chunks:
            value ^= int.from_bytes(chunk, "little")
        row_data = [b""] * disks
        row_data[parity] = value.to_bytes(unit, "little")
        for i, chunk in enumerate(chunks):
            row_data[(parity + 1 + i) % disks] = chunk
        for member, piece in zip(members, row_data):
            member += piece
    return [bytes(m) for m in members]
