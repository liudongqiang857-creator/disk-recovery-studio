import importlib
import os
import struct
import tempfile
import unittest

from diskrecovery.engine import disk_recovery
from diskrecovery.engine import exfat_gpt
from diskrecovery.engine import partition_edit


formatter = importlib.import_module("diskrecovery.engine.formatter")


class Writer(partition_edit.MemoryWriter):
    def __init__(self, size):
        super().__init__(size)
        self.data = self._data
        self.writes = []
        self.flushed = False
    def read(self, offset, length): return bytes(self.data[offset:offset + length])
    def write(self, offset, data):
        if offset < 0 or offset + len(data) > self.size: raise ValueError("bounds")
        self.writes.append((offset, bytes(data)))
        self.data[offset:offset + len(data)] = data
    def flush(self): self.flushed = True


class FormatterContractTests(unittest.TestCase):
    def test_fat32_writes_real_bpb_fat_and_root_cluster(self):
        w = Writer(40 * 1024 * 1024)
        r = formatter.format_partition(w, 1, 81919, "fat32", volume_label="TEST")
        boot = w.data[512:1024]
        self.assertEqual(boot[3:11], b"MSWIN4.1")
        self.assertEqual(struct.unpack_from("<H", boot, 0x0B)[0], 512)
        self.assertEqual(boot[0x52:0x5A], b"FAT32   ")
        self.assertEqual(boot[510:512], b"\x55\xaa")
        self.assertEqual(r.filesystem, "fat32")
        self.assertTrue(w.flushed)
        self.assertEqual(w.data[:512], bytes(512))  # 分区外扇区不得被改动

    def test_exfat_has_matching_main_backup_boot_regions_and_checksum(self):
        w = Writer(16 * 1024 * 1024)
        formatter.format_partition(w, 0, 32768, "exfat", volume_label="EXTEST")
        main, backup = w.data[:12 * 512], w.data[12 * 512:24 * 512]
        self.assertEqual(main, backup)
        self.assertEqual(main[3:11], b"EXFAT   ")
        self.assertEqual(main[510:512], b"\x55\xaa")
        self.assertNotEqual(main[11 * 512:12 * 512], bytes(512))

    def test_ntfs_and_invalid_inputs_are_rejected_before_write(self):
        w = Writer(4 * 1024 * 1024)
        for fs in ("ntfs", "ext4"):
            with self.assertRaises(formatter.UnsupportedFormatError):
                formatter.format_partition(w, 0, 4096, fs)
        self.assertEqual(w.writes, [])
        with self.assertRaises(ValueError): formatter.format_partition(w, 0, 0, "fat32")
        self.assertEqual(w.writes, [])

    def test_fat32_round_trip_through_file_writer_and_disk_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "fat.img")
            with open(path, "w+b") as handle:
                handle.truncate(40 * 1024 * 1024)
                w = partition_edit.FileImageWriter(handle)
                r = formatter.format_partition(w, 2048, 79872, "fat32", volume_label="ROUND")
            info = disk_recovery.parse_fat32_info(path, 2048 * 512)
            self.assertEqual((info.total_sectors, info.root_cluster, info.volume_label),
                             (79872, 2, "ROUND"))
            self.assertGreaterEqual(
                (info.total_sectors - info.reserved_sectors
                 - info.num_fats * info.sectors_per_fat) // info.sectors_per_cluster, 65525)
            self.assertEqual(disk_recovery.list_fat32_entries(path, 2048 * 512), [])
            with open(path, "rb") as handle:
                image = handle.read()
            for fat in range(2):
                self.assertEqual(
                    struct.unpack_from("<4I", image, info.fat_offset + fat * info.sectors_per_fat * 512),
                    (0x0FFFFFF8, 0x0FFFFFFF, 0x0FFFFFFF, 0))
            base = 2048 * 512
            self.assertEqual(image[base:base + 1536], image[base + 6 * 512:base + 9 * 512])
            self.assertEqual(image[:base], bytes(base))
            for offset, length in r.written_ranges:
                self.assertTrue(base <= offset and offset + length <= len(image))

    def test_exfat_round_trip_through_exfat_reader(self):
        for sector_size in (512, 4096):
            w = Writer(16 * 1024 * 1024)
            formatter.format_partition(w, 8, 16 * 1024 * 1024 // sector_size - 8, "exfat",
                                       sector_size=sector_size, volume_label="卷标A",
                                       volume_serial=0x1234ABCD)
            part = exfat_gpt.BytesReader(bytes(w.data[8 * sector_size:]))
            volume = exfat_gpt.ExFatVolume(part)
            boot = volume.boot
            self.assertEqual((volume.volume_label, boot.volume_serial, boot.partition_offset),
                             ("卷标A", 0x1234ABCD, 8))
            self.assertTrue(volume.has_bitmap)
            self.assertEqual(list(volume.list_entries()), [])
            self.assertTrue(volume.is_cluster_allocated(boot.root_dir_cluster))
            self.assertFalse(volume.is_cluster_allocated(boot.root_dir_cluster + 1))
            region = part.read(0, 12 * sector_size)
            checksum = 0
            for i, byte in enumerate(region[:11 * sector_size]):
                if i not in (106, 107, 112):
                    checksum = ((checksum >> 1) | (checksum << 31) & 0xFFFFFFFF) + byte & 0xFFFFFFFF
            self.assertEqual(region[11 * sector_size:], struct.pack("<I", checksum) * (sector_size // 4))

    def test_nonempty_small_unauthenticated_and_bad_label_are_rejected(self):
        w = Writer(40 * 1024 * 1024)
        w.data[-1] = 1
        for args, kwargs in (((0, 81920, "fat32"), {}), ((0, 81920, "exfat"), {}),
                             ((0, 8192, "fat32"), {}), ((0, 81921, "exfat"), {}),
                             ((0, 8192, "exfat"), {"volume_label": "x" * 12})):
            with self.assertRaises(ValueError):
                formatter.format_partition(w, *args, **kwargs)
        with self.assertRaises(TypeError):
            formatter.format_partition(object(), 0, 8192, "exfat")
        self.assertEqual(w.writes, [])


if __name__ == "__main__": unittest.main()
