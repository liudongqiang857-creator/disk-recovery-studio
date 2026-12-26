"""ext4.py 合同测试；实现缺失时应明确失败，不在测试中补实现。"""
import struct
import tempfile
import unittest
from pathlib import Path

BS = 1024
BLOCKS = 512
INODES = 32
ISIZE = 256
FL_EXTENTS = 0x80000


class MemoryReader:
    def __init__(self, data):
        self.data = bytes(data)
        self.size = len(self.data)
        self.max_read = 0

    def read(self, offset, length):
        assert offset >= 0 and length >= 0
        self.max_read = max(self.max_read, length)
        return self.data[offset:offset + length]


def _put(image, block, data, offset=0):
    start = block * BS + offset
    image[start:start + len(data)] = data


def _dirent(inode, name, rec_len, file_type):
    raw = struct.pack("<IHBB", inode, rec_len, len(name), file_type) + name
    return raw.ljust((8 + len(name) + 3) & ~3, b"\0")


def _extent_root(*extents):
    raw = struct.pack("<HHHHI", 0xF30A, len(extents), 4, 0, 0)
    for logical, length, physical in extents:
        raw += struct.pack("<IHHI", logical, length, 0, physical)
    return raw.ljust(60, b"\0")


def _inode(image, number, mode, size, i_block, *, flags=0, links=1, dtime=0):
    raw = bytearray(ISIZE)
    struct.pack_into("<HHIIIIIHHII", raw, 0, mode, 0, size, 1, 2, 3, dtime, 0, links, 2, flags)
    raw[0x28:0x64] = i_block
    struct.pack_into("<H", raw, 0x80, 32)
    _put(image, 5, raw, (number - 1) * ISIZE)


EXTENT_DATA = bytes(range(256)) * 8 + b"tail"                      # 2052 字节，3 块
LEGACY_DATA = b"".join(bytes([i + 1]) * BS for i in range(14))     # 12 直接块 + 2 个一级间接
DELETED_DATA = b"deleted but still mapped\n"


def build_image():
    """单块组、1 KiB 块、64bit 描述符的 ext4 镜像。"""
    image = bytearray(BLOCKS * BS)
    sb = bytearray(1024)
    struct.pack_into("<II", sb, 0, INODES, BLOCKS)
    struct.pack_into("<II", sb, 0x14, 1, 0)                  # first_data_block, log_block_size
    struct.pack_into("<I", sb, 0x20, 8192)
    struct.pack_into("<I", sb, 0x28, INODES)
    struct.pack_into("<H", sb, 0x38, 0xEF53)
    struct.pack_into("<I", sb, 0x4C, 1)
    struct.pack_into("<IH", sb, 0x54, 11, 0)
    struct.pack_into("<H", sb, 0x58, ISIZE)
    struct.pack_into("<III", sb, 0x5C, 0, 0x2 | 0x40 | 0x80, 0x1)
    struct.pack_into("<H", sb, 0xFE, 64)
    _put(image, 1, sb)

    gdt = bytearray(64)
    struct.pack_into("<III", gdt, 0, 3, 4, 5)                # 位图、位图、inode 表 (5..12)
    _put(image, 2, gdt)

    used_blocks = [*range(1, 14), 20, 21, 22, *range(30, 45)]  # 60 是已释放的删除文件
    bitmap = bytearray(BS)
    for block in used_blocks:
        bit = block - 1
        bitmap[bit // 8] |= 1 << (bit % 8)
    _put(image, 3, bitmap)
    ibitmap = bytearray(BS)
    for number in [*range(1, 11), 11, 12]:                   # inode 13 空闲
        ibitmap[(number - 1) // 8] |= 1 << ((number - 1) % 8)
    _put(image, 4, ibitmap)

    _inode(image, 2, 0o040755, BS, _extent_root((0, 1, 13)), flags=FL_EXTENTS, links=2)
    _inode(image, 11, 0o100644, len(EXTENT_DATA), _extent_root((0, 3, 20)), flags=FL_EXTENTS)
    legacy = [*range(30, 42), 42, 0, 0]
    _inode(image, 12, 0o100644, len(LEGACY_DATA), struct.pack("<15I", *legacy))
    _put(image, 42, struct.pack("<II", 43, 44))
    _inode(image, 13, 0o100644, len(DELETED_DATA), _extent_root((0, 1, 60)),
           flags=FL_EXTENTS, links=0, dtime=1000)

    _put(image, 20, EXTENT_DATA)
    for i in range(14):
        physical = 30 + i if i < 12 else 43 + i - 12
        _put(image, physical, LEGACY_DATA[i * BS:(i + 1) * BS])
    _put(image, 60, DELETED_DATA)

    # legacy.bin 的 rec_len 吞并了紧随其后的 gone.txt（真实的删除形态）
    directory = (_dirent(2, b".", 12, 2) + _dirent(2, b"..", 12, 2)
                 + _dirent(11, b"extent.bin", 20, 1))
    directory += _dirent(12, b"legacy.bin", BS - len(directory), 1)
    directory += _dirent(13, b"gone.txt", BS - len(directory), 1)
    _put(image, 13, directory)
    return image


class TestExt4Contract(unittest.TestCase):
    def test_public_module_and_api(self):
        from diskrecovery.engine import ext4
        for name in ("Ext4Volume", "Ext4FormatError", "SuperBlock", "Inode", "Extent", "DirEntry"):
            self.assertTrue(hasattr(ext4, name), name)

    def test_reader_and_chunk_contract(self):
        from diskrecovery.engine.ext4 import Ext4FormatError, Ext4Volume
        case = self

        class R:
            size = 0

            def read(self, offset, length):
                case.assertGreaterEqual(offset, 0)
                case.assertGreaterEqual(length, 0)
                return b""
        with self.assertRaises(Ext4FormatError):
            Ext4Volume(R())

    def test_realistic_synthetic_image_and_deleted_limit(self):
        from diskrecovery.engine.ext4 import Ext4Volume
        reader = MemoryReader(build_image())
        volume = Ext4Volume(reader)
        self.assertTrue(volume.superblock.is_64bit)
        self.assertEqual(volume.block_groups[0].inode_table, 5)
        entries = {e.path: e for e in volume.list_entries()}
        self.assertEqual(set(entries), {"/extent.bin", "/legacy.bin", "/gone.txt"})
        self.assertFalse(entries["/extent.bin"].is_deleted)
        self.assertEqual(entries["/extent.bin"].quality, "good")
        gone = entries["/gone.txt"]
        self.assertTrue(gone.is_deleted)
        self.assertEqual(gone.quality, "possible")
        self.assertEqual(volume.read_file(11), EXTENT_DATA)
        self.assertEqual(volume.read_file(12), LEGACY_DATA)
        self.assertEqual(volume.read_file(13), DELETED_DATA)
        self.assertEqual([e.path for e in volume.list_entries(include_normal=False)], ["/gone.txt"])
        self.assertNotIn("/gone.txt", [e.path for e in volume.list_entries(include_deleted=False)])

    def test_bad_magic(self):
        from diskrecovery.engine.ext4 import Ext4FormatError, Ext4Volume
        image = build_image()
        image[1024 + 0x38] = 0
        with self.assertRaises(Ext4FormatError):
            Ext4Volume(MemoryReader(image))

    def test_64bit_high_half_not_truncated(self):
        from diskrecovery.engine.ext4 import Ext4FormatError, Ext4Volume
        image = build_image()
        struct.pack_into("<I", image, 2 * BS + 0x28, 1)       # bg_inode_table_hi
        with self.assertRaises(Ext4FormatError):
            Ext4Volume(MemoryReader(image))

    def test_out_of_range_extent(self):
        from diskrecovery.engine.ext4 import Ext4FormatError, Ext4Volume
        image = build_image()
        _inode(image, 11, 0o100644, BS, _extent_root((0, 1, BLOCKS)), flags=FL_EXTENTS)
        volume = Ext4Volume(MemoryReader(image))
        with self.assertRaises(Ext4FormatError):
            volume.read_file(11)
        entry = [e for e in volume.list_entries() if e.name == "extent.bin"]
        self.assertEqual(len(entry), 1)

    def test_rec_len_zero_terminates_with_warning(self):
        from diskrecovery.engine.ext4 import Ext4FormatError, Ext4Volume, parse_dir_block
        image = build_image()
        struct.pack_into("<H", image, 13 * BS + 4, 0)
        with self.assertRaises(Ext4FormatError):
            parse_dir_block(bytes(image[13 * BS:14 * BS]))
        volume = Ext4Volume(MemoryReader(image))
        self.assertEqual(volume.list_entries(), [])
        self.assertTrue(volume.warnings)

    def test_indirect_loop_rejected(self):
        from diskrecovery.engine.ext4 import Ext4FormatError, Ext4Volume
        image = build_image()
        _inode(image, 12, 0o100644, 400 * BS, struct.pack("<15I", *[0] * 13, 45, 0))
        _put(image, 45, struct.pack("<II", 45, 45))
        with self.assertRaises(Ext4FormatError):
            Ext4Volume(MemoryReader(image)).read_file(12)

    def test_sparse_and_unwritten_read_as_zero(self):
        from diskrecovery.engine.ext4 import Ext4Volume
        image = build_image()
        _inode(image, 11, 0o100644, 4 * BS, _extent_root((1, 1, 20), (2, 32769, 21)), flags=FL_EXTENTS)
        data = Ext4Volume(MemoryReader(image)).read_file(11, chunk_size=700)
        self.assertEqual(data, bytes(BS) + EXTENT_DATA[:BS] + bytes(2 * BS))

    def test_deleted_limits_are_refused_not_zero_filled(self):
        from diskrecovery.engine.ext4 import Ext4UnsupportedError, Ext4Volume
        truncated = build_image()                      # 内核删除：大小与 extent 清零
        _inode(truncated, 13, 0o100644, 0, _extent_root(), flags=FL_EXTENTS, links=0, dtime=1000)
        reused = build_image()                         # 数据块已重新分配
        reused[3 * BS + 59 // 8] |= 1 << (59 % 8)
        partial = build_image()                        # 映射只覆盖一部分
        _inode(partial, 13, 0o100644, 3 * BS, _extent_root((0, 1, 60)),
               flags=FL_EXTENTS, links=0, dtime=1000)
        for image in (truncated, reused, partial):
            volume = Ext4Volume(MemoryReader(image))
            gone = [e for e in volume.list_entries() if e.name == "gone.txt"]
            self.assertEqual(gone[0].quality, "unrecoverable")
            self.assertTrue(gone[0].note)
            with self.assertRaises(Ext4UnsupportedError):
                volume.read_file(13)

    def test_dir_entry_pointing_to_empty_inode(self):
        from diskrecovery.engine.ext4 import Ext4Volume
        image = build_image()
        image[13 * BS + 24 + 7] = 2                   # extent.bin 的 file_type 改成目录
        image[5 * BS + 10 * ISIZE:5 * BS + 11 * ISIZE] = bytes(ISIZE)     # inode 11 清空
        entry = [e for e in Ext4Volume(MemoryReader(image)).list_entries() if e.name == "extent.bin"]
        self.assertEqual(entry[0].quality, "unrecoverable")

    def test_chunked_recovery(self):
        from diskrecovery.engine.ext4 import Ext4Volume
        reader = MemoryReader(build_image())
        volume = Ext4Volume(reader)
        reader.max_read = 0
        chunks = list(volume.iter_file_chunks(12, chunk_size=1000))
        self.assertLessEqual(reader.max_read, BS)     # 元数据按整块读
        self.assertTrue(all(len(c) <= 1000 for c in chunks))
        self.assertEqual(b"".join(chunks), LEGACY_DATA)
        with tempfile.TemporaryDirectory() as out:
            path = volume.recover_file(12, out, chunk_size=1000)
            self.assertEqual(path.read_bytes(), LEGACY_DATA)
            self.assertEqual(path.parent, Path(out).resolve())
            with self.assertRaises(FileExistsError):
                volume.recover_file(12, out)
            other = volume.recover_file(12, out, on_conflict="rename")
            self.assertNotEqual(other, path)

    def test_hostile_name_stays_inside_output(self):
        from diskrecovery.engine.ext4 import Ext4Volume
        image = build_image()
        image[13 * BS + 32:13 * BS + 42] = b"../../evil"      # extent.bin 的名字
        volume = Ext4Volume(MemoryReader(image))
        with tempfile.TemporaryDirectory() as out:
            path = volume.recover_file(11, out)
            self.assertTrue(path.resolve().is_relative_to(Path(out).resolve()))


if __name__ == "__main__":
    unittest.main()
