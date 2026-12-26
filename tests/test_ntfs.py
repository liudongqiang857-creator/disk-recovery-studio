import contextlib
import importlib
import io
import json
import os
import struct
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock


ntfs = importlib.import_module("diskrecovery.engine.ntfs")


def boot_sector(**overrides):
    values = {
        "bps": 512,
        "spc": 1,
        "total": 128,
        "mft": 4,
        "mirror": 8,
        "mft_cpr": -10,
        "index_cpr": 1,
        "serial": 0x1122334455667788,
    }
    values.update(overrides)
    data = bytearray(512)
    data[3:11] = b"NTFS    "
    struct.pack_into("<H", data, 0x0B, values["bps"])
    data[0x0D] = values["spc"]
    struct.pack_into("<Q", data, 0x28, values["total"])
    struct.pack_into("<Q", data, 0x30, values["mft"])
    struct.pack_into("<Q", data, 0x38, values["mirror"])
    struct.pack_into("<b", data, 0x40, values["mft_cpr"])
    struct.pack_into("<b", data, 0x44, values["index_cpr"])
    struct.pack_into("<Q", data, 0x48, values["serial"])
    data[0x1FE:0x200] = b"\x55\xaa"
    return bytes(data)


class ReaderTests(unittest.TestCase):
    def test_bytes_reader_copy_and_bounds(self):
        source = bytearray(b"abcdef")
        reader = ntfs.BytesReader(source)
        source[0] = ord("z")
        self.assertEqual(reader.size, 6)
        self.assertEqual(reader.read(1, 99), b"bcdef")
        self.assertEqual(reader.read(6, 1), b"")
        self.assertEqual(reader.read(0, 0), b"")
        with self.assertRaises(ValueError):
            reader.read(-1, 1)
        with self.assertRaises(ValueError):
            reader.read(0, -1)

    def test_file_reader_read_only_context_and_device_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "image.bin"
            path.write_bytes(b"012345")
            with ntfs.FileReader(path) as reader:
                self.assertEqual(reader.size, 6)
                self.assertEqual(reader.read(4, 9), b"45")
            with self.assertRaises(ValueError):
                ntfs.FileReader(r"\\.\PhysicalDrive0")
            with self.assertRaises(ValueError):
                ntfs.FileReader(r"\\?\C:\image.bin")


class BootSectorTests(unittest.TestCase):
    def test_valid_boot_sector_positive_and_power_of_two_record_sizes(self):
        boot = ntfs.parse_boot_sector(boot_sector(mft_cpr=2, index_cpr=-9))
        self.assertEqual(boot.oem_id, b"NTFS    ")
        self.assertEqual(boot.cluster_size, 512)
        self.assertEqual(boot.total_clusters, 128)
        self.assertEqual(boot.mft_record_size, 1024)
        self.assertEqual(boot.index_block_size, 512)

    def test_valid_boot_sector_negative_record_encoding(self):
        boot = ntfs.parse_boot_sector(boot_sector(mft_cpr=-10, index_cpr=-12))
        self.assertEqual(boot.mft_record_size, 1024)
        self.assertEqual(boot.index_block_size, 4096)

    def test_boot_sector_rejects_short_bad_signature_and_invalid_fields(self):
        cases = [b"x" * 511, boot_sector()[:0x03] + b"BAD     " + boot_sector()[0x0B:]]
        for data in cases:
            with self.assertRaises(ntfs.NtfsFormatError):
                ntfs.parse_boot_sector(data)
        for kwargs in (
            {"bps": 513}, {"bps": 256}, {"spc": 3}, {"total": 1},
            {"mft": 128}, {"mft_cpr": 0}, {"mft_cpr": -17},
            # 规格 6.1：记录大小须在 [512, 65536]。原用例 1 簇×512=512 是合法值，
            # 改为正数编码确实超上限的 127 簇×1024=130048。
            {"mft_cpr": 127, "spc": 2},
        ):
            data = bytearray(boot_sector(**kwargs))
            with self.assertRaises(ntfs.NtfsFormatError):
                ntfs.parse_boot_sector(bytes(data))

    def test_boot_sector_rejects_bad_end_marker_and_index_size(self):
        data = bytearray(boot_sector())
        data[0x1FE:0x200] = b"\x00\x00"
        with self.assertRaises(ntfs.NtfsFormatError):
            ntfs.parse_boot_sector(bytes(data))
        for value in (0, -17):
            with self.assertRaises(ntfs.NtfsFormatError):
                ntfs.parse_boot_sector(boot_sector(index_cpr=value))


class FixupAndRunTests(unittest.TestCase):
    def test_apply_fixup_returns_copy_and_restores_sector_tails(self):
        record = bytearray(b"FILE" + b"\x00" * 1020)
        struct.pack_into("<HH", record, 4, 48, 3)
        record[48:54] = b"USN1AA"
        record[510:512] = b"US"
        record[1022:1024] = b"US"
        fixed = ntfs.apply_fixup(record, 512)
        self.assertIsInstance(fixed, bytes)
        # 规格 6.2：第 i 扇区尾部取 usa_offset+2i 起两字节；USA="US","N1","AA"。
        self.assertEqual(fixed[510:512], b"N1")
        self.assertEqual(fixed[1022:1024], b"AA")
        self.assertEqual(record[510:512], b"US")

    def test_apply_fixup_rejects_invalid_headers_and_mismatched_usn(self):
        for data in (b"x" * 47, b"BAAD" + b"\x00" * 100):
            with self.assertRaises(ntfs.NtfsFormatError):
                ntfs.apply_fixup(data)
        record = bytearray(b"FILE" + b"\x00" * 508)
        struct.pack_into("<HH", record, 4, 48, 2)
        record[510:512] = b"NO"
        with self.assertRaises(ntfs.NtfsFormatError):
            ntfs.apply_fixup(record)
        with self.assertRaises(ValueError):
            ntfs.apply_fixup(record, 1)

    def test_parse_data_runs_signed_delta_sparse_and_termination(self):
        # 规格 6.7：2 字节有符号 -2 为 FE FF（FE 00 是 +254）；稀疏段 off_size=0，
        # 头字节高半字节须为 0（0x02：2 字节长度、无偏移），0x12 会带 1 字节偏移。
        encoded = bytes((0x11, 3, 0x0A, 0x21, 2, 0xFE, 0xFF, 0x02, 4, 0x00, 0x00))
        runs = ntfs.parse_data_runs(encoded)
        self.assertEqual(runs, [ntfs.DataRun(10, 3), ntfs.DataRun(8, 2), ntfs.DataRun(None, 4)])

    def test_parse_data_runs_rejects_malformed_and_negative_lcn(self):
        for data in (b"\x01", b"\x10\x01", b"\x91\x01", b"\x11\x00\x01", b"\x11\x01\xff"):  # 末例 delta=-1 才是负 LCN（01 是合法的 LCN 1）
            with self.assertRaises(ntfs.NtfsFormatError):
                ntfs.parse_data_runs(data)


class AttributeAndPathTests(unittest.TestCase):
    def test_filetime_and_standard_information(self):
        self.assertIsNone(ntfs.filetime_to_datetime(0))
        self.assertEqual(ntfs.filetime_to_datetime(10_000_000), datetime(1601, 1, 1, 0, 0, 1, tzinfo=timezone.utc))
        data = struct.pack("<QQQQI", 10_000_000, 20_000_000, 0, 0, 0x20) + b"\x00" * 12
        info = ntfs.parse_standard_information(data)
        self.assertEqual(info.file_attributes, 0x20)
        self.assertIsNone(info.mft_modified_time)
        with self.assertRaises(ntfs.NtfsFormatError):
            ntfs.parse_standard_information(b"x" * 47)

    def test_file_name_parsing_parent_sequence_namespace_and_unicode(self):
        data = bytearray(66 + 4)
        struct.pack_into("<Q", data, 0, (0x1234 << 48) | 7)
        data[0x40:0x42] = bytes((2, 1))
        data[66:] = "文.txt".encode("utf-16-le")[:4]
        info = ntfs.parse_file_name(bytes(data))
        self.assertEqual((info.parent_record_number, info.parent_sequence_number), (7, 0x1234))
        self.assertEqual(info.namespace, 1)
        with self.assertRaises(ntfs.NtfsFormatError):
            ntfs.parse_file_name(b"x" * 65)
        bad = bytearray(66)
        bad[0x40] = 2
        with self.assertRaises(ntfs.NtfsFormatError):
            ntfs.parse_file_name(bytes(bad))

    def test_sanitize_path_components(self):
        self.assertEqual(ntfs.sanitize_path_component("a/b\\c:*?\"<>|\x01. "), "a_b_c________")
        self.assertEqual(ntfs.sanitize_path_component("."), "_")
        self.assertEqual(ntfs.sanitize_path_component(".."), "_")
        self.assertEqual(ntfs.sanitize_path_component("CON.txt"), "_CON.txt")
        self.assertEqual(ntfs.sanitize_path_component("LPT9"), "_LPT9")
        self.assertEqual(ntfs.sanitize_path_component("normal"), "normal")


class ContractTests(unittest.TestCase):
    def test_public_constants_and_enum_values(self):
        self.assertEqual(ntfs.LOST_DIR_NAME, "丢失目录")
        self.assertEqual((ntfs.MFT_RECORD_NUMBER, ntfs.ROOT_RECORD_NUMBER, ntfs.BITMAP_RECORD_NUMBER), (0, 5, 6))
        self.assertEqual(ntfs.RecoveryQuality.GOOD.value, "良好")
        self.assertEqual(ntfs.RecoveryQuality.UNKNOWN.value, "未知")

    def test_exception_hierarchy(self):
        for child in (ntfs.NtfsFormatError, ntfs.NtfsUnsupportedError, ntfs.NtfsNotFoundError, ntfs.NtfsPathError):
            self.assertTrue(issubclass(child, ntfs.NtfsError))


# ---------------------------------------------------------------- 合成 NTFS 卷
# 布局：512 字节扇区/簇、1024 字节 MFT 记录、256 簇。$MFT 分两段：
# LCN 100 起 41 簇 + LCN 4 起 23 簇（负偏移；记录 20 跨两段）。

CS, RS, CLUSTERS, MFT_RECORDS = 512, 1024, 256, 32
MFT_RUNS = [(100, 41), (4, 23)]
FILETIME = 133_000_000_000_000_000


def ref(number, sequence):
    return (sequence << 48) | number


def align8(data):
    return data + bytes(-len(data) % 8)


def encode_runs(runs):
    out, previous = bytearray(), 0
    for lcn, length in runs:
        len_bytes = length.to_bytes((length.bit_length() + 8) // 8, "little")
        if lcn is None:
            out += bytes((len(len_bytes),)) + len_bytes
            continue
        delta, previous = lcn - previous, lcn
        size = 1
        while not -(1 << (8 * size - 1)) <= delta < 1 << (8 * size - 1):
            size += 1
        out += bytes(((size << 4) | len(len_bytes),)) + len_bytes
        out += delta.to_bytes(size, "little", signed=True)
    return bytes(out) + b"\x00"


def resident(kind, value):
    body = align8(value)
    return struct.pack("<IIBBHHHIHBB", kind, 24 + len(body), 0, 0, 24, 0, 0, len(value), 24, 0, 0) + body


def non_resident(runs, real, initialized=None, flags=0, unit=0):
    clusters = sum(length for _, length in runs)
    extra = struct.pack("<Q", sum(n for lcn, n in runs if lcn is not None) * CS) if unit else b""
    runs_offset = 64 + len(extra)
    body = align8(encode_runs(runs))
    header = struct.pack("<IIBBHHHQQHHIQQQ", 0x80, runs_offset + len(body), 1, 0, runs_offset, flags, 0,
                         0, clusters - 1, runs_offset, unit, 0, clusters * CS, real,
                         real if initialized is None else initialized)
    return header + extra + body


def standard_info(attributes=0x20):
    return resident(0x10, struct.pack("<QQQQI", *[FILETIME] * 4, attributes) + bytes(12))


def file_name(name, parent, namespace=1, real=0):
    value = struct.pack("<QQQQQQQII", parent, *[FILETIME] * 4, real, real, 0x20, 0)
    return resident(0x30, value + bytes((len(name), namespace)) + name.encode("utf-16-le"))


def mft_record(number, attributes, flags=1, sequence=1, base=0):
    body = b"".join(attributes) + struct.pack("<II", 0xFFFFFFFF, 0)
    record = bytearray(RS)
    struct.pack_into("<4sHHQHHHHIIQHHI", record, 0, b"FILE", 48, 3, 0, sequence, 1, 56, flags,
                     56 + len(body), RS, base, 8, 0, number)
    assert 56 + len(body) <= RS
    record[56:56 + len(body)] = body
    usn = b"\x07\x00"
    record[48:50] = usn
    for i, end in enumerate((510, 1022), 1):
        record[48 + 2 * i:50 + 2 * i] = record[end:end + 2]
        record[end:end + 2] = usn
    return bytes(record)


def pattern(tag, size):
    return bytes((tag + i * 7) % 251 for i in range(size))


NOTE = "常驻内容".encode("utf-8")
GONE_NOTE = pattern(3, 600)  # 跨越记录内第 510 字节，须经 fixup 还原
BIG = pattern(11, 2500)
SPARSE_HEAD, SPARSE_TAIL = pattern(23, CS), pattern(29, CS)
SPARSE = SPARSE_HEAD + bytes(3 * CS) + SPARSE_TAIL
GONE = pattern(31, 900)
PARTIAL = pattern(37, 2 * CS)
OVER = pattern(41, 2 * CS)
INIT = pattern(43, 700)


def build_volume():
    image = bytearray(CLUSTERS * CS)
    image[:512] = boot_sector(total=CLUSTERS, mft=100, mirror=4)

    def put(lcn, data):
        image[lcn * CS:lcn * CS + len(data)] = data

    put(150, BIG[:3 * CS])
    put(145, BIG[3 * CS:])
    put(160, SPARSE_HEAD)
    put(161, SPARSE_TAIL)
    put(170, GONE)
    put(172, PARTIAL)
    put(174, OVER)
    put(176, INIT + b"\xee" * (2 * CS - len(INIT)))  # initialized_size 之后是磁盘残留

    used = {0, 30, 145, 146, 150, 151, 152, 160, 161, 172, 174, 175, 180}
    for lcn, length in MFT_RUNS:
        used.update(range(lcn, lcn + length))
    bitmap = bytearray(CLUSTERS // 8)
    for lcn in used:
        bitmap[lcn // 8] |= 1 << (lcn % 8)
    put(30, bitmap)

    records = {}

    def add(number, name, parent, *attributes, flags=1, sequence=1, si=0x20, base=0):
        records[number] = mft_record(number, [standard_info(si), file_name(name, parent), *attributes],
                                     flags, sequence, base)

    root, docs, old = ref(5, 5), ref(16, 1), ref(21, 2)
    add(0, "$MFT", root, non_resident(MFT_RUNS, MFT_RECORDS * RS))
    add(5, ".", root, flags=3, sequence=5)
    add(6, "$Bitmap", root, non_resident([(30, 1)], len(bitmap)))
    add(16, "文档", root, flags=3)
    records[17] = mft_record(17, [standard_info(), file_name("NOTE~1.TXT", docs, namespace=2),
                                  file_name("说明 note.txt", docs), resident(0x80, NOTE)])
    add(18, "big.bin", docs, non_resident([(150, 3), (145, 2)], len(BIG)))
    add(19, "sparse.bin", docs, non_resident([(160, 1), (None, 3), (161, 1)], len(SPARSE), flags=0x8000),
        si=0x220)
    add(20, "删除.txt", docs, resident(0x80, GONE_NOTE), flags=0, sequence=2)
    add(21, "old", root, flags=2, sequence=3)  # 删除后序列号 2 -> 3
    add(22, "gone.bin", old, non_resident([(170, 2)], len(GONE)), flags=0, sequence=2)
    add(23, "partial.bin", docs, non_resident([(172, 2)], len(PARTIAL)), flags=0)
    add(24, "over.bin", docs, non_resident([(174, 2)], len(OVER)), flags=0)

    add(25, "torn.txt", docs, resident(0x80, b"x"))
    records[25] = records[25][:1022] + b"\xde\xad" + records[25][1024:]  # 撕裂写
    add(26, "zerolen.txt", docs, struct.pack("<IIQ", 0x80, 0, 0))  # 属性长度 0
    records[27] = b"BAAD" + bytes(RS - 4)
    add(28, "orphan.txt", ref(16, 9), resident(0x80, b"orphan"), flags=0)
    add(29, "init.bin", docs, non_resident([(176, 2)], 2 * CS, initialized=len(INIT)), flags=0)
    add(30, "packed.bin", docs, non_resident([(180, 1), (None, 15)], 16 * CS, flags=1, unit=4), si=0x820)
    add(31, "outside.bin", docs, non_resident([(5000, 2)], 2 * CS), flags=0)

    mft = b"".join(records.get(i, bytes(RS)) for i in range(MFT_RECORDS))
    position = 0
    for lcn, length in MFT_RUNS:
        put(lcn, mft[position:position + length * CS])
        position += length * CS
    return bytes(image)


class LoggingReader:
    def __init__(self, data):
        self._inner = ntfs.BytesReader(data)
        self.size = self._inner.size
        self.lengths = []

    def read(self, offset, length):
        self.lengths.append(length)
        return self._inner.read(offset, length)


class VolumeEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.image = build_volume()

    def setUp(self):
        self.volume = ntfs.NtfsVolume(ntfs.BytesReader(self.image))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_lists_normal_and_deleted_entries_with_full_paths(self):
        self.assertEqual(self.volume.mft_record_count, MFT_RECORDS)
        self.assertEqual(self.volume.mft_runs, (ntfs.DataRun(100, 41), ntfs.DataRun(4, 23)))
        listed = {e.record_number: (e.path, e.is_deleted, e.is_directory) for e in self.volume.list_entries()}
        self.assertEqual(listed, {
            16: ("/文档", False, True),
            17: ("/文档/说明 note.txt", False, False),
            18: ("/文档/big.bin", False, False),
            19: ("/文档/sparse.bin", False, False),
            20: ("/文档/删除.txt", True, False),
            21: ("/old", True, True),
            22: ("/old/gone.bin", True, False),
            23: ("/文档/partial.bin", True, False),
            24: ("/文档/over.bin", True, False),
            26: ("/文档/zerolen.txt", False, False),
            28: ("/丢失目录/orphan.txt", True, False),
            29: ("/文档/init.bin", True, False),
            30: ("/文档/packed.bin", False, False),
            31: ("/文档/outside.bin", True, False),
        })
        deleted = self.volume.list_entries(include_normal=False, include_dirs=False)
        self.assertEqual([e.record_number for e in deleted], [20, 22, 23, 24, 28, 29, 31])
        system = self.volume.list_entries(include_system=True)
        self.assertEqual([e.path for e in system[:3]], ["/$MFT", "/", "/$Bitmap"])

    def test_reads_resident_non_resident_and_sparse_content(self):
        reader = LoggingReader(self.image)
        volume = ntfs.NtfsVolume(reader)
        expected = {17: NOTE, 18: BIG, 19: SPARSE, 20: GONE_NOTE, 22: GONE,
                    29: INIT + bytes(2 * CS - len(INIT))}
        for number, content in expected.items():
            entry = volume.get_entry(number)
            self.assertEqual(entry.size, len(content))
            for chunk_size in (100, 65536):
                with self.subTest(number=number, chunk_size=chunk_size):
                    reader.lengths.clear()
                    chunks = list(volume.iter_file_chunks(number, chunk_size))
                    self.assertTrue(all(0 < len(c) <= chunk_size for c in chunks))
                    self.assertTrue(all(n <= max(chunk_size, CS) for n in reader.lengths))
                    self.assertEqual(b"".join(chunks), content)
        self.assertTrue(volume.get_entry(17).is_resident)
        self.assertFalse(volume.get_entry(18).is_resident)
        self.assertTrue(volume.get_entry(19).is_sparse)
        self.assertFalse(volume.get_entry(19).is_compressed)

    def test_deleted_file_quality_from_bitmap(self):
        quality = {e.record_number: e.quality for e in self.volume.list_entries()}
        good, q = ntfs.RecoveryQuality.GOOD, ntfs.RecoveryQuality
        self.assertEqual(quality, {
            16: None, 17: good, 18: good, 19: good, 20: good, 21: None, 22: good,
            23: q.PARTIAL, 24: q.OVERWRITTEN, 26: good, 28: good, 29: good,
            30: q.UNSUPPORTED, 31: q.OVERWRITTEN,
        })

    def test_recover_preserves_path_and_never_overwrites(self):
        first = self.volume.recover_file(22, self.tmp)
        self.assertEqual(first, self.tmp.resolve() / "old" / "gone.bin")
        self.assertEqual(first.read_bytes(), GONE)
        first.write_bytes(b"keep me")
        with self.assertRaises(FileExistsError):
            self.volume.recover_file(22, self.tmp)
        second = self.volume.recover_file(22, self.tmp, on_conflict="rename")
        self.assertEqual(second.name, "gone_1.bin")
        self.assertEqual(second.read_bytes(), GONE)
        self.assertEqual(first.read_bytes(), b"keep me")
        flat = self.volume.recover_file(19, self.tmp, preserve_path=False, chunk_size=300)
        self.assertEqual(flat, self.tmp.resolve() / "sparse.bin")
        self.assertEqual(flat.read_bytes(), SPARSE)

    def test_corrupt_records_and_bad_reads_do_not_crash(self):
        for number in (1, 25, 27, 99, -1):
            self.assertIsNone(self.volume.get_entry(number))
            with self.assertRaises(ntfs.NtfsNotFoundError):
                self.volume.read_file(number)
        self.assertEqual(self.volume.read_file(26), b"")
        for number in (16, 30):
            with self.assertRaises(ntfs.NtfsUnsupportedError):
                self.volume.recover_file(number, self.tmp)
        with self.assertRaises(ntfs.NtfsFormatError):
            self.volume.recover_file(31, self.tmp)
        self.assertEqual([p for p in self.tmp.rglob("*") if p.is_file()], [])
        truncated = ntfs.NtfsVolume(ntfs.BytesReader(self.image[:142 * CS]))
        self.assertIn(17, [e.record_number for e in truncated.list_entries()])
        with self.assertRaises(ntfs.NtfsFormatError):
            truncated.read_file(18)

    def test_read_file_limit_is_independent_of_image_size(self):
        # 镜像大于上限时仍须拒绝整体载入；分块读取与恢复不受限。
        with mock.patch.object(ntfs, "_READ_FILE_LIMIT", len(BIG) - 1):
            self.assertGreater(len(self.image), len(BIG))
            with self.assertRaises(ntfs.NtfsUnsupportedError):
                self.volume.read_file(18)
            self.assertEqual(b"".join(self.volume.iter_file_chunks(18, 512)), BIG)
            self.assertEqual(self.volume.recover_file(18, self.tmp, chunk_size=512).read_bytes(), BIG)
        with mock.patch.object(ntfs, "_READ_FILE_LIMIT", len(BIG)):
            self.assertEqual(self.volume.read_file(18), BIG)

    def test_cli_list_and_recover_leave_image_unchanged(self):
        path = self.tmp / "volume.img"
        path.write_bytes(self.image)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ntfs.main(["list", str(path), "--deleted-only", "--json"]), 0)
        self.assertIn("/old/gone.bin", [e["path"] for e in json.loads(out.getvalue())])
        args = ["recover", str(path), "--record", "20", "--output", str(self.tmp / "out")]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ntfs.main(args), 0)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(ntfs.main(args), 1)
        self.assertEqual((self.tmp / "out" / "文档" / "删除.txt").read_bytes(), GONE_NOTE)
        self.assertEqual(path.read_bytes(), self.image)


if __name__ == "__main__":
    unittest.main()
