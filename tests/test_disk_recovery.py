import contextlib
import hashlib
import io
import json
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from diskrecovery.engine import disk_recovery


SECTOR_SIZE = 512


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fat_short_name_checksum(short_11: bytes) -> int:
    assert len(short_11) == 11
    s = 0
    for b in short_11:
        s = (((s & 1) << 7) + (s >> 1) + b) & 0xFF
    return s


def build_mbr(entries: list[tuple[bool, int, int, int]]) -> bytes:
    """Build a 512-byte MBR with up to 4 (bootable, ptype, start_lba, sector_count) entries."""
    buf = bytearray(SECTOR_SIZE)
    for i, (bootable, ptype, start_lba, sector_count) in enumerate(entries[:4]):
        off = 446 + i * 16
        buf[off] = 0x80 if bootable else 0x00
        buf[off + 4] = ptype & 0xFF
        struct.pack_into("<I", buf, off + 8, start_lba)
        struct.pack_into("<I", buf, off + 12, sector_count)
    buf[510:512] = b"\x55\xaa"
    return bytes(buf)


def encode_lfn_entries(long_name: str, short_11: bytes, deleted: bool = False) -> bytes:
    checksum = fat_short_name_checksum(short_11)
    chunks = [long_name[i : i + 13] for i in range(0, len(long_name), 13)]
    out = bytearray()
    total = len(chunks)
    for idx in range(total, 0, -1):
        text = chunks[idx - 1]
        code_units = [ord(ch) for ch in text]
        if len(code_units) < 13:
            code_units.append(0x0000)
            while len(code_units) < 13:
                code_units.append(0xFFFF)
        entry = bytearray(32)
        if deleted:
            entry[0] = 0xE5
        else:
            entry[0] = idx | (0x40 if idx == total else 0x00)
        entry[11] = 0x0F
        entry[12] = 0x00
        entry[13] = checksum
        entry[26:28] = b"\x00\x00"
        struct.pack_into("<5H", entry, 1, *code_units[0:5])
        struct.pack_into("<6H", entry, 14, *code_units[5:11])
        struct.pack_into("<2H", entry, 28, *code_units[11:13])
        out.extend(entry)
    return bytes(out)


def encode_dir_entry(
    short_11: bytes,
    attr: int,
    start_cluster: int,
    file_size: int,
    deleted: bool = False,
) -> bytes:
    assert len(short_11) == 11
    entry = bytearray(32)
    entry[0:11] = short_11
    if deleted:
        entry[0] = 0xE5
    entry[11] = attr & 0xFF
    struct.pack_into("<H", entry, 20, (start_cluster >> 16) & 0xFFFF)
    struct.pack_into("<H", entry, 26, start_cluster & 0xFFFF)
    struct.pack_into("<I", entry, 28, file_size)
    return bytes(entry)


def build_synthetic_fat32_partition(volume_label: str = "RECOVERYVOL") -> tuple[bytearray, dict[str, bytes]]:
    """Construct a deterministic 256-sector (128 KiB) FAT32 partition with rich test scenarios."""
    bytes_per_sector = 512
    sectors_per_cluster = 2
    cluster_size = bytes_per_sector * sectors_per_cluster  # 1024
    reserved_sectors = 32
    num_fats = 2
    sectors_per_fat = 8
    total_sectors = 256
    root_cluster = 2

    fat1_offset = reserved_sectors * bytes_per_sector
    fat2_offset = (reserved_sectors + sectors_per_fat) * bytes_per_sector
    data_offset = (reserved_sectors + num_fats * sectors_per_fat) * bytes_per_sector

    img = bytearray(total_sectors * bytes_per_sector)

    # Boot sector (VBR)
    img[0:3] = b"\xeb\x58\x90"
    img[3:11] = b"MSDOS5.0"
    struct.pack_into("<H", img, 0x0B, bytes_per_sector)
    img[0x0D] = sectors_per_cluster
    struct.pack_into("<H", img, 0x0E, reserved_sectors)
    img[0x10] = num_fats
    img[0x15] = 0xF8
    struct.pack_into("<I", img, 0x20, total_sectors)
    struct.pack_into("<I", img, 0x24, sectors_per_fat)
    struct.pack_into("<I", img, 0x2C, root_cluster)
    struct.pack_into("<H", img, 0x30, 1)
    struct.pack_into("<H", img, 0x32, 6)
    img[0x42] = 0x29
    label_bytes = volume_label.encode("ascii").ljust(11, b" ")[:11]
    img[0x47:0x52] = label_bytes
    img[0x52:0x5A] = b"FAT32   "
    img[510:512] = b"\x55\xaa"

    # Copy VBR to backup boot sector (sector 6) to ensure lost partition scan doesn't double-report it
    img[6 * bytes_per_sector : 7 * bytes_per_sector] = img[0:bytes_per_sector]

    def set_fat(cluster: int, value: int) -> None:
        struct.pack_into("<I", img, fat1_offset + cluster * 4, value)
        struct.pack_into("<I", img, fat2_offset + cluster * 4, value)

    def write_cluster(cluster: int, data: bytes) -> None:
        assert len(data) <= cluster_size
        start = data_offset + (cluster - 2) * cluster_size
        img[start : start + len(data)] = data

    # Reserved FAT entries
    set_fat(0, 0x0FFFFFF8)
    set_fat(1, 0x0FFFFFFF)
    set_fat(2, 0x0FFFFFFF)  # root dir
    set_fat(3, 0x0FFFFFFF)  # /DOCS dir

    payloads: dict[str, bytes] = {}

    # 1. Active file in root: /README.TXT (cluster 5)
    readme_data = b"Hello Disk Recovery!\n"
    payloads["/README.TXT"] = readme_data
    set_fat(5, 0x0FFFFFFF)
    write_cluster(5, readme_data)

    # 2. Active empty file in root: /EMPTY.TXT (cluster 0, size 0)
    payloads["/EMPTY.TXT"] = b""

    # 3. Active fragmented LFN file in /DOCS: /DOCS/Fragmented Report Long Name.txt (clusters 4 -> 7)
    frag_data = b"FIRST_CLUSTER_" * 73 + b"01" + b"SECOND_CLUSTER_" * 31 + b"XYZ!!"
    assert len(frag_data) == 1024 + 470
    payloads["/DOCS/Fragmented Report Long Name.txt"] = frag_data
    set_fat(4, 7)
    set_fat(7, 0x0FFFFFFF)
    write_cluster(4, frag_data[:1024])
    write_cluster(7, frag_data[1024:])

    # 4. Deleted intact multi-cluster file in root: REPORT.TXT -> /_EPORT.TXT (clusters 10, 11; FAT zeroed)
    deleted_good_data = b"A" * 1024 + b"B" * 376
    payloads["/_EPORT.TXT"] = deleted_good_data
    set_fat(10, 0)
    set_fat(11, 0)
    write_cluster(10, deleted_good_data[:1024])
    write_cluster(11, deleted_good_data[1024:])

    # 5. Deleted partially overwritten file in root: PARTIAL.BIN -> /_ARTIAL.BIN (clusters 15, 16)
    # Cluster 15 is free (FAT=0), cluster 16 is reused by active file /REUSED.BIN (FAT=EOC)
    reused_data = b"NEW_ACTIVE_DATA_OVERWROTE_CLUSTER_16"
    payloads["/REUSED.BIN"] = reused_data
    set_fat(15, 0)
    set_fat(16, 0x0FFFFFFF)
    partial_c15 = b"P" * 1024
    write_cluster(15, partial_c15)
    write_cluster(16, reused_data)
    # Expected raw contiguous bytes read for /_ARTIAL.BIN (size 1500):
    expected_partial = partial_c15 + reused_data + b"\x00" * (476 - len(reused_data))
    payloads["/_ARTIAL.BIN"] = expected_partial

    # 6. Deleted file inside /DOCS: SECRET.DAT -> /DOCS/_ECRET.DAT (cluster 20; FAT zeroed)
    secret_data = b"TOP-SECRET-RECOVERED-BYTES-0123456789"
    payloads["/DOCS/_ECRET.DAT"] = secret_data
    set_fat(20, 0)
    write_cluster(20, secret_data)

    # 7. Two deleted files in root colliding on /_UP.TXT (clusters 22 and 23)
    dup1_data = b"DUP_ONE_10"
    dup2_data = b"DUP_TWO_1234"
    payloads["/_UP.TXT#22"] = dup1_data
    payloads["/_UP.TXT#23"] = dup2_data
    set_fat(22, 0)
    set_fat(23, 0)
    write_cluster(22, dup1_data)
    write_cluster(23, dup2_data)

    # 8. Deleted directory /_LDDIR (cluster 25) containing a file that MUST NOT be recursed into
    set_fat(25, 0)
    write_cluster(25, encode_dir_entry(b"HIDDEN  TXT", 0x20, 26, 5, deleted=False))

    # Populate root directory (cluster 2)
    root_entries = bytearray()
    # Volume label entry (should be ignored)
    root_entries.extend(encode_dir_entry(label_bytes, 0x08, 0, 0, deleted=False))
    root_entries.extend(encode_dir_entry(b"README  TXT", 0x20, 5, len(readme_data), deleted=False))
    root_entries.extend(encode_dir_entry(b"EMPTY   TXT", 0x20, 0, 0, deleted=False))
    root_entries.extend(encode_dir_entry(b"DOCS       ", 0x10, 3, 0, deleted=False))
    root_entries.extend(encode_dir_entry(b"REUSED  BIN", 0x20, 16, len(reused_data), deleted=False))
    # Deleted LFN + deleted 8.3 entry for REPORT.TXT
    root_entries.extend(encode_lfn_entries("Report_Long_Name.txt", b"REPORT  TXT", deleted=True))
    root_entries.extend(encode_dir_entry(b"REPORT  TXT", 0x20, 10, len(deleted_good_data), deleted=True))
    root_entries.extend(encode_dir_entry(b"PARTIAL BIN", 0x20, 15, 1500, deleted=True))
    root_entries.extend(encode_dir_entry(b"DUP     TXT", 0x20, 22, len(dup1_data), deleted=True))
    root_entries.extend(encode_dir_entry(b"DUP     TXT", 0x20, 23, len(dup2_data), deleted=True))
    root_entries.extend(encode_dir_entry(b"OLDDIR     ", 0x10, 25, 0, deleted=True))
    write_cluster(2, bytes(root_entries))

    # Populate /DOCS directory (cluster 3)
    docs_entries = bytearray()
    docs_entries.extend(encode_dir_entry(b".          ", 0x10, 3, 0, deleted=False))
    docs_entries.extend(encode_dir_entry(b"..         ", 0x10, 2, 0, deleted=False))
    docs_entries.extend(encode_lfn_entries("Fragmented Report Long Name.txt", b"FRAGME~1TXT", deleted=False))
    docs_entries.extend(encode_dir_entry(b"FRAGME~1TXT", 0x20, 4, len(frag_data), deleted=False))
    docs_entries.extend(encode_dir_entry(b"SECRET  DAT", 0x20, 20, len(secret_data), deleted=True))
    write_cluster(3, bytes(docs_entries))

    return img, payloads


def make_sample_png() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + b"\x11" * 17 + b"\x00\x00\x00\x00IEND\xae\x42\x60\x82"


def make_sample_jpg() -> bytes:
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00" + b"JPEG_BODY_BYTES" + b"\xff\xd9"


def make_sample_pdf() -> bytes:
    return b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF"


def make_sample_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("hello.txt", "recovered from zip!")
        zf.writestr("sub/data.bin", b"\x01\x02\x03\x04" * 20)
        zf.comment = b"test-zip-comment"
    return buf.getvalue()


def make_sample_sqlite(tmp_dir: Path) -> bytes:
    db_path = tmp_dir / "fixture.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA page_size = 4096")
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        conn.execute("INSERT INTO notes (body) VALUES ('sqlite-recovered-ok')")
        conn.commit()
    finally:
        conn.close()
    raw = db_path.read_bytes()
    db_path.unlink()
    return raw


class TestMbrAndLostPartitions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parse_mbr_valid_and_type_mapping(self) -> None:
        mbr = build_mbr(
            [
                (True, 0x0C, 2048, 4096),
                (False, 0x00, 0, 0),  # empty slot 2
                (False, 0x83, 6144, 1024),
                (False, 0xA5, 8192, 512),  # unknown type
            ]
        )
        img_path = self.tmp_dir / "mbr.img"
        img_path.write_bytes(mbr + b"\x00" * 1024)

        parts = disk_recovery.parse_mbr(img_path)
        self.assertEqual(len(parts), 3)

        self.assertEqual(parts[0].index, 1)
        self.assertTrue(parts[0].bootable)
        self.assertEqual(parts[0].partition_type, 0x0C)
        self.assertEqual(parts[0].type_name, "FAT32")
        self.assertEqual(parts[0].start_lba, 2048)
        self.assertEqual(parts[0].sector_count, 4096)
        self.assertEqual(parts[0].offset_bytes, 2048 * 512)
        self.assertEqual(parts[0].size_bytes, 4096 * 512)
        self.assertEqual(parts[0].volume_label, "")

        self.assertEqual(parts[1].index, 3)
        self.assertFalse(parts[1].bootable)
        self.assertEqual(parts[1].type_name, "Linux")

        self.assertEqual(parts[2].index, 4)
        self.assertEqual(parts[2].type_name, "UNKNOWN(0xA5)")

    def test_parse_mbr_errors(self) -> None:
        with self.assertRaises(FileNotFoundError):
            disk_recovery.parse_mbr(self.tmp_dir / "missing.img")

        short_img = self.tmp_dir / "short.img"
        short_img.write_bytes(b"\x00" * 100)
        with self.assertRaises(disk_recovery.InvalidImageError):
            disk_recovery.parse_mbr(short_img)

        bad_sig = self.tmp_dir / "badsig.img"
        bad_sig.write_bytes(b"\x00" * 512)
        with self.assertRaises(disk_recovery.InvalidImageError):
            disk_recovery.parse_mbr(bad_sig)

    def test_scan_lost_partitions_finds_two_fat32_and_skips_backup_vbr(self) -> None:
        p1, _ = build_synthetic_fat32_partition("PARTONE")
        p2, _ = build_synthetic_fat32_partition("PARTTWO")
        # Wiped MBR (all zeros) + gap + p1 at LBA 10 + gap + p2 at LBA 300
        disk = bytearray(600 * SECTOR_SIZE)
        disk[10 * SECTOR_SIZE : 10 * SECTOR_SIZE + len(p1)] = p1
        disk[300 * SECTOR_SIZE : 300 * SECTOR_SIZE + len(p2)] = p2

        img_path = self.tmp_dir / "wiped_mbr.img"
        img_path.write_bytes(disk)

        found = disk_recovery.scan_lost_partitions(img_path)
        self.assertEqual(len(found), 2)

        self.assertEqual(found[0].index, 1)
        self.assertEqual(found[0].start_lba, 10)
        self.assertEqual(found[0].sector_count, 256)
        self.assertEqual(found[0].offset_bytes, 10 * SECTOR_SIZE)
        self.assertEqual(found[0].size_bytes, 256 * SECTOR_SIZE)
        self.assertEqual(found[0].partition_type, 0x0C)
        self.assertEqual(found[0].type_name, "FAT32")
        self.assertEqual(found[0].volume_label, "PARTONE")

        self.assertEqual(found[1].index, 2)
        self.assertEqual(found[1].start_lba, 300)
        self.assertEqual(found[1].volume_label, "PARTTWO")

    def test_scan_lost_partitions_validation(self) -> None:
        img_path = self.tmp_dir / "empty.img"
        img_path.write_bytes(b"\x00" * 1024)
        with self.assertRaises(ValueError):
            disk_recovery.scan_lost_partitions(img_path, sector_size=0)


class TestFat32Recovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.part_bytes, self.payloads = build_synthetic_fat32_partition("TESTDISK")
        # Wrap inside a full disk image with MBR at LBA 0 and FAT32 partition at LBA 16
        self.part_lba = 16
        self.part_offset = self.part_lba * SECTOR_SIZE
        mbr = build_mbr([(True, 0x0C, self.part_lba, 256)])
        disk = bytearray(self.part_offset) + self.part_bytes
        disk[0:SECTOR_SIZE] = mbr
        self.img_path = self.tmp_dir / "fat32_disk.img"
        self.img_path.write_bytes(disk)
        self.orig_hash = sha256_bytes(bytes(disk))

    def tearDown(self) -> None:
        # Verify source image is NEVER modified by any test operation
        self.assertEqual(sha256_bytes(self.img_path.read_bytes()), self.orig_hash)
        self._tmp.cleanup()

    def test_parse_fat32_info_and_errors(self) -> None:
        info = disk_recovery.parse_fat32_info(self.img_path, partition_offset=self.part_offset)
        self.assertEqual(info.partition_offset, self.part_offset)
        self.assertEqual(info.bytes_per_sector, 512)
        self.assertEqual(info.sectors_per_cluster, 2)
        self.assertEqual(info.cluster_size, 1024)
        self.assertEqual(info.reserved_sectors, 32)
        self.assertEqual(info.num_fats, 2)
        self.assertEqual(info.total_sectors, 256)
        self.assertEqual(info.sectors_per_fat, 8)
        self.assertEqual(info.root_cluster, 2)
        self.assertEqual(info.fat_offset, self.part_offset + 32 * 512)
        self.assertEqual(info.data_offset, self.part_offset + 48 * 512)
        self.assertEqual(info.volume_label, "TESTDISK")

        # Offset 0 is MBR, not FAT32 VBR
        with self.assertRaises(disk_recovery.InvalidImageError):
            disk_recovery.parse_fat32_info(self.img_path, partition_offset=0)

        with self.assertRaises(ValueError):
            disk_recovery.parse_fat32_info(self.img_path, partition_offset=-512)

    def test_list_fat32_entries_active_deleted_lfn_and_quality(self) -> None:
        entries = disk_recovery.list_fat32_entries(
            self.img_path, partition_offset=self.part_offset, include_deleted=True, include_dirs=False
        )
        by_key = {(e.path, e.start_cluster): e for e in entries}

        # Verify sorting order
        sort_keys = [(e.path, 0 if e.status == "active" else 1, e.start_cluster) for e in entries]
        self.assertEqual(sort_keys, sorted(sort_keys))

        # Active files
        self.assertIn(("/README.TXT", 5), by_key)
        self.assertEqual(by_key[("/README.TXT", 5)].status, "active")
        self.assertEqual(by_key[("/README.TXT", 5)].recovery_quality, "good")

        self.assertIn(("/EMPTY.TXT", 0), by_key)
        self.assertEqual(by_key[("/EMPTY.TXT", 0)].size, 0)

        # LFN + subdirectory
        lfn_key = ("/DOCS/Fragmented Report Long Name.txt", 4)
        self.assertIn(lfn_key, by_key)
        self.assertEqual(by_key[lfn_key].name, "Fragmented Report Long Name.txt")
        self.assertEqual(by_key[lfn_key].size, len(self.payloads["/DOCS/Fragmented Report Long Name.txt"]))

        # Deleted intact multi-cluster file
        del_good = by_key[("/_EPORT.TXT", 10)]
        self.assertEqual(del_good.status, "deleted")
        self.assertEqual(del_good.recovery_quality, "good")
        self.assertEqual(del_good.size, len(self.payloads["/_EPORT.TXT"]))

        # Deleted partially overwritten file
        del_over = by_key[("/_ARTIAL.BIN", 15)]
        self.assertEqual(del_over.status, "deleted")
        self.assertEqual(del_over.recovery_quality, "overwritten")
        self.assertEqual(del_over.size, 1500)

        # Deleted file inside subdirectory
        self.assertIn(("/DOCS/_ECRET.DAT", 20), by_key)
        self.assertEqual(by_key[("/DOCS/_ECRET.DAT", 20)].recovery_quality, "good")

        # Deleted directory must NOT be recursed into (HIDDEN.TXT must not appear)
        self.assertFalse(any("HIDDEN" in e.path for e in entries))

        # include_deleted=False excludes all deleted entries
        active_only = disk_recovery.list_fat32_entries(
            self.img_path, partition_offset=self.part_offset, include_deleted=False, include_dirs=False
        )
        self.assertTrue(all(e.status == "active" for e in active_only))
        self.assertEqual(len(active_only), 4)

        # include_dirs=True includes active and deleted dirs with recovery_quality="n/a"
        with_dirs = disk_recovery.list_fat32_entries(
            self.img_path, partition_offset=self.part_offset, include_deleted=True, include_dirs=True
        )
        dir_map = {e.path: e for e in with_dirs if e.is_dir}
        self.assertIn("/DOCS", dir_map)
        self.assertEqual(dir_map["/DOCS"].status, "active")
        self.assertEqual(dir_map["/DOCS"].recovery_quality, "n/a")
        self.assertIn("/_LDDIR", dir_map)
        self.assertEqual(dir_map["/_LDDIR"].status, "deleted")
        self.assertEqual(dir_map["/_LDDIR"].recovery_quality, "n/a")

    def test_read_fat32_file_active_fragmented_deleted_and_dir_error(self) -> None:
        entries = disk_recovery.list_fat32_entries(
            self.img_path, partition_offset=self.part_offset, include_deleted=True, include_dirs=True
        )
        by_key = {(e.path, e.start_cluster): e for e in entries}

        # Active fragmented LFN file
        frag_data = disk_recovery.read_fat32_file(
            self.img_path, by_key[("/DOCS/Fragmented Report Long Name.txt", 4)], partition_offset=self.part_offset
        )
        self.assertEqual(frag_data, self.payloads["/DOCS/Fragmented Report Long Name.txt"])

        # Empty file
        empty_data = disk_recovery.read_fat32_file(
            self.img_path, by_key[("/EMPTY.TXT", 0)], partition_offset=self.part_offset
        )
        self.assertEqual(empty_data, b"")

        # Deleted intact multi-cluster file
        del_good = disk_recovery.read_fat32_file(
            self.img_path, by_key[("/_EPORT.TXT", 10)], partition_offset=self.part_offset
        )
        self.assertEqual(del_good, self.payloads["/_EPORT.TXT"])

        # Deleted overwritten file reads contiguous bytes
        del_over = disk_recovery.read_fat32_file(
            self.img_path, by_key[("/_ARTIAL.BIN", 15)], partition_offset=self.part_offset
        )
        self.assertEqual(del_over, self.payloads["/_ARTIAL.BIN"])

        # Reading a directory raises ValueError
        with self.assertRaises(ValueError):
            disk_recovery.read_fat32_file(
                self.img_path, by_key[("/DOCS", 3)], partition_offset=self.part_offset
            )

    def test_recover_fat32_files_deleted_only_duplicates_and_target_path(self) -> None:
        out_dir = self.tmp_dir / "recovered_deleted"
        results = disk_recovery.recover_fat32_files(
            self.img_path, out_dir, partition_offset=self.part_offset, deleted_only=True
        )
        # 5 deleted files: /DOCS/_ECRET.DAT, /_ARTIAL.BIN, /_EPORT.TXT, /_UP.TXT (x2)
        self.assertEqual(len(results), 5)
        self.assertTrue(all(r.status == "deleted" for r in results))

        # Check duplicate collision handling for /_UP.TXT
        dup_results = [r for r in results if r.source == "/_UP.TXT"]
        self.assertEqual(len(dup_results), 2)
        dup_names = [Path(r.output_path).name for r in dup_results]
        self.assertEqual(dup_names, ["_UP.TXT", "_UP_2.TXT"])
        self.assertEqual(Path(dup_results[0].output_path).read_bytes(), self.payloads["/_UP.TXT#22"])
        self.assertEqual(Path(dup_results[1].output_path).read_bytes(), self.payloads["/_UP.TXT#23"])

        # Check subdirectory preservation and hash verification
        secret_res = [r for r in results if r.source == "/DOCS/_ECRET.DAT"][0]
        secret_path = Path(secret_res.output_path)
        self.assertEqual(secret_path, out_dir / "DOCS" / "_ECRET.DAT")
        self.assertEqual(secret_path.read_bytes(), self.payloads["/DOCS/_ECRET.DAT"])
        self.assertEqual(secret_res.sha256, sha256_bytes(self.payloads["/DOCS/_ECRET.DAT"]))

        # Single target path recovery (case-insensitive, without leading slash)
        single_dir = self.tmp_dir / "single_out"
        single_res = disk_recovery.recover_fat32_files(
            self.img_path,
            single_dir,
            partition_offset=self.part_offset,
            target_path="docs/fragmented report long name.txt",
        )
        self.assertEqual(len(single_res), 1)
        self.assertEqual(
            Path(single_res[0].output_path).read_bytes(),
            self.payloads["/DOCS/Fragmented Report Long Name.txt"],
        )

        # Missing target path raises EntryNotFoundError
        with self.assertRaises(disk_recovery.EntryNotFoundError):
            disk_recovery.recover_fat32_files(
                self.img_path, single_dir, partition_offset=self.part_offset, target_path="/NO_SUCH_FILE.TXT"
            )

        # Output dir pointing to existing regular file raises ValueError
        bad_out = self.tmp_dir / "not_a_dir"
        bad_out.write_bytes(b"occupied")
        with self.assertRaises(ValueError):
            disk_recovery.recover_fat32_files(self.img_path, bad_out, partition_offset=self.part_offset)


class TestFileCarving(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

        self.png_bytes = make_sample_png()
        self.jpg_bytes = make_sample_jpg()
        self.pdf_bytes = make_sample_pdf()
        self.zip_bytes = make_sample_zip()
        self.sqlite_bytes = make_sample_sqlite(self.tmp_dir)

        # Build raw disk image with sector-aligned files, one unaligned JPG, and one truncated PNG
        raw = bytearray(64 * SECTOR_SIZE)
        # Sector 1 (0x200): PNG
        raw[1 * SECTOR_SIZE : 1 * SECTOR_SIZE + len(self.png_bytes)] = self.png_bytes
        # Sector 2 (0x400): Truncated PNG header without IEND (must be ignored)
        raw[2 * SECTOR_SIZE : 2 * SECTOR_SIZE + 12] = b"\x89PNG\r\n\x1a\nxxxx"
        # Sector 4 (0x800): PDF
        raw[4 * SECTOR_SIZE : 4 * SECTOR_SIZE + len(self.pdf_bytes)] = self.pdf_bytes
        # Sector 5 + 37 bytes (unaligned): JPG
        self.unaligned_jpg_offset = 5 * SECTOR_SIZE + 37
        raw[self.unaligned_jpg_offset : self.unaligned_jpg_offset + len(self.jpg_bytes)] = self.jpg_bytes
        # Sector 8 (0x1000): real multi-entry ZIP
        raw[8 * SECTOR_SIZE : 8 * SECTOR_SIZE + len(self.zip_bytes)] = self.zip_bytes
        # Sector 16 (0x2000): real SQLite 3 database
        raw[16 * SECTOR_SIZE : 16 * SECTOR_SIZE + len(self.sqlite_bytes)] = self.sqlite_bytes

        self.img_path = self.tmp_dir / "raw_carve.img"
        self.img_path.write_bytes(raw)
        self.orig_hash = sha256_bytes(bytes(raw))

    def tearDown(self) -> None:
        self.assertEqual(sha256_bytes(self.img_path.read_bytes()), self.orig_hash)
        self._tmp.cleanup()

    def test_carve_sector_aligned_all_types_and_extract(self) -> None:
        carved = disk_recovery.carve_files(self.img_path, sector_aligned=True)
        # Unaligned JPG and truncated PNG must NOT be included
        self.assertEqual([c.file_type for c in carved], ["png", "pdf", "zip", "sqlite"])
        self.assertEqual([c.index for c in carved], [1, 2, 3, 4])
        self.assertEqual(carved[0].offset, 1 * SECTOR_SIZE)
        self.assertEqual(carved[0].size, len(self.png_bytes))
        self.assertEqual(carved[0].sha256, sha256_bytes(self.png_bytes))
        self.assertEqual(carved[0].suggested_name, "carved_0001_0x00000200.png")

        self.assertEqual(carved[1].offset, 4 * SECTOR_SIZE)
        self.assertEqual(carved[1].size, len(self.pdf_bytes))

        self.assertEqual(carved[2].offset, 8 * SECTOR_SIZE)
        self.assertEqual(carved[2].size, len(self.zip_bytes))

        self.assertEqual(carved[3].offset, 16 * SECTOR_SIZE)
        self.assertEqual(carved[3].size, len(self.sqlite_bytes))

        # Extract and validate real ZIP and SQLite integrity
        out_dir = self.tmp_dir / "carved_out"
        results = disk_recovery.extract_carved_files(self.img_path, out_dir, carved_files=carved)
        self.assertEqual(len(results), 4)

        zip_out = Path(results[2].output_path)
        with zipfile.ZipFile(zip_out, "r") as zf:
            self.assertEqual(zf.read("hello.txt"), b"recovered from zip!")
            self.assertEqual(zf.comment, b"test-zip-comment")

        sqlite_out = Path(results[3].output_path)
        conn = sqlite3.connect(sqlite_out)
        try:
            rows = conn.execute("SELECT body FROM notes").fetchall()
        finally:
            conn.close()
        self.assertEqual(rows, [("sqlite-recovered-ok",)])

    def test_carve_unaligned_and_type_filter_and_max_size(self) -> None:
        jpgs = disk_recovery.carve_files(self.img_path, file_types=["JPG"], sector_aligned=False)
        self.assertEqual(len(jpgs), 1)
        self.assertEqual(jpgs[0].offset, self.unaligned_jpg_offset)
        self.assertEqual(jpgs[0].size, len(self.jpg_bytes))
        self.assertEqual(jpgs[0].sha256, sha256_bytes(self.jpg_bytes))

        # max_file_size smaller than SQLite DB should skip SQLite
        small_limit = disk_recovery.carve_files(
            self.img_path, file_types=["sqlite"], max_file_size=1024, sector_aligned=True
        )
        self.assertEqual(small_limit, [])

    def test_carve_avoids_nested_duplicate_hits(self) -> None:
        # Embed a PNG inside a PDF body; carving PDF+PNG must produce ONLY the outer PDF
        nested_pdf = b"%PDF-1.7\n" + self.png_bytes + b"\n%%EOF"
        img_path = self.tmp_dir / "nested.img"
        img_path.write_bytes(nested_pdf + b"\x00" * 512)

        carved = disk_recovery.carve_files(img_path, file_types=["pdf", "png"], sector_aligned=False)
        self.assertEqual(len(carved), 1)
        self.assertEqual(carved[0].file_type, "pdf")
        self.assertEqual(carved[0].size, len(nested_pdf))

    def test_carve_validation_errors(self) -> None:
        with self.assertRaises(ValueError):
            disk_recovery.carve_files(self.img_path, file_types=["bmp"])
        with self.assertRaises(ValueError):
            disk_recovery.carve_files(self.img_path, file_types=[])
        with self.assertRaises(ValueError):
            disk_recovery.carve_files(self.img_path, max_file_size=0)
        with self.assertRaises(ValueError):
            disk_recovery.carve_files(self.img_path, sector_size=-1)


class TestHexInspector(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_read_sectors_and_bounds(self) -> None:
        img_path = self.tmp_dir / "sectors.img"
        img_path.write_bytes(b"A" * 512 + b"B" * 512)

        self.assertEqual(disk_recovery.read_sectors(img_path, start_lba=1, count=1), b"B" * 512)
        self.assertEqual(disk_recovery.read_sectors(img_path, start_lba=0, count=2), b"A" * 512 + b"B" * 512)

        with self.assertRaises(ValueError):
            disk_recovery.read_sectors(img_path, start_lba=2, count=1)
        with self.assertRaises(ValueError):
            disk_recovery.read_sectors(img_path, start_lba=-1, count=1)
        with self.assertRaises(ValueError):
            disk_recovery.read_sectors(img_path, start_lba=0, count=0)

    def test_format_hex_dump_exact_format(self) -> None:
        self.assertEqual(disk_recovery.format_hex_dump(b""), "")

        data = b"ABC \x00\x7e\x7f"
        out = disk_recovery.format_hex_dump(data, base_offset=0x200, width=16)
        expected_hex = "41 42 43 20 00 7E 7F".ljust(47)
        self.assertEqual(out, f"00000200  {expected_hex}  |ABC .~.|")

        # Multi-line with custom width=4
        out_multi = disk_recovery.format_hex_dump(b"012345", base_offset=0, width=4)
        lines = out_multi.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "00000000  30 31 32 33  |0123|")
        self.assertEqual(lines[1], "00000004  34 35        |45|")

        with self.assertRaises(ValueError):
            disk_recovery.format_hex_dump(b"x", base_offset=-1)
        with self.assertRaises(ValueError):
            disk_recovery.format_hex_dump(b"x", width=0)


class TestCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

        part_bytes, self.payloads = build_synthetic_fat32_partition("CLIVOL")
        self.part_offset = 4 * SECTOR_SIZE
        # Wiped MBR so we can test info --scan-lost
        disk = bytearray(self.part_offset) + part_bytes
        # Embed a PNG at the end of disk for CLI carve test
        self.png_bytes = make_sample_png()
        disk.extend(self.png_bytes.ljust(SECTOR_SIZE, b"\x00"))
        self.img_path = self.tmp_dir / "cli_disk.img"
        self.img_path.write_bytes(disk)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            try:
                code = disk_recovery.main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out_buf.getvalue(), err_buf.getvalue()

    def test_cli_info_list_recover_carve_and_hex(self) -> None:
        # 1. info --scan-lost --json on wiped MBR succeeds with mbr_valid=False
        code, out, err = self.run_cli(["info", str(self.img_path), "--scan-lost", "--json"])
        self.assertEqual(code, 0, err)
        info_data = json.loads(out)
        self.assertFalse(info_data["mbr_valid"])
        self.assertEqual(info_data["partitions"], [])
        self.assertEqual(len(info_data["lost_partitions"]), 1)
        self.assertEqual(info_data["lost_partitions"][0]["start_lba"], 4)
        self.assertEqual(info_data["lost_partitions"][0]["volume_label"], "CLIVOL")

        # 2. list --deleted-only --json
        code, out, err = self.run_cli(
            ["list", str(self.img_path), "--offset", str(self.part_offset), "--deleted-only", "--json"]
        )
        self.assertEqual(code, 0, err)
        listed = json.loads(out)
        self.assertEqual(len(listed), 5)
        self.assertTrue(all(item["status"] == "deleted" for item in listed))

        # 3. recover-fat --path --json
        fat_out = self.tmp_dir / "cli_fat_out"
        code, out, err = self.run_cli(
            [
                "recover-fat",
                str(self.img_path),
                "--offset",
                str(self.part_offset),
                "--output",
                str(fat_out),
                "--path",
                "/_EPORT.TXT",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        rec = json.loads(out)
        self.assertEqual(len(rec), 1)
        self.assertEqual(Path(rec[0]["output_path"]).read_bytes(), self.payloads["/_EPORT.TXT"])

        # 4. carve --dry-run --json
        code, out, err = self.run_cli(["carve", str(self.img_path), "--types", "png", "--dry-run", "--json"])
        self.assertEqual(code, 0, err)
        carved = json.loads(out)
        self.assertEqual(len(carved), 1)
        self.assertEqual(carved[0]["sha256"], sha256_bytes(self.png_bytes))

        # 5. carve without --output and without --dry-run -> exit code 2
        code, _, _ = self.run_cli(["carve", str(self.img_path), "--types", "png"])
        self.assertEqual(code, 2)

        # 6. carve with --output --json
        carve_out = self.tmp_dir / "cli_carve_out"
        code, out, err = self.run_cli(
            ["carve", str(self.img_path), "--types", "png", "--output", str(carve_out), "--json"]
        )
        self.assertEqual(code, 0, err)
        carved_res = json.loads(out)
        self.assertEqual(len(carved_res), 1)
        self.assertEqual(Path(carved_res[0]["output_path"]).read_bytes(), self.png_bytes)

        # 7. hex subcommand
        code, out, err = self.run_cli(["hex", str(self.img_path), "--lba", "4", "--count", "1"])
        self.assertEqual(code, 0, err)
        self.assertIn("00000800  EB 58 90", out)
        self.assertIn("FAT32", out)

        # 8. Runtime error (missing file) -> exit code 1
        code, _, _ = self.run_cli(["info", str(self.tmp_dir / "nope.img")])
        self.assertEqual(code, 1)

    def test_cli_script_entrypoint(self) -> None:
        script_path = Path(disk_recovery.__file__).resolve()
        proc = subprocess.run(
            [sys.executable, str(script_path), "info", str(self.img_path), "--scan-lost", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(len(data["lost_partitions"]), 1)


if __name__ == "__main__":
    unittest.main()
