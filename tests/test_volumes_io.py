"""数据源读写辅助的安全性测试：分块写入、取消清理、不覆盖、路径穿越、BitLocker 识别。"""

import tempfile
import threading
import unittest
from pathlib import Path

from diskrecovery.engine import rawdisk, volumes


class BitLockerTest(unittest.TestCase):
    def test_bitlocker_volume_is_not_read_as_fat32(self):
        head = bytearray(1 << 16)
        head[0:11] = b"\xeb\x58\x90-FVE-FS-"
        head[0x52:0x5A] = b"FAT32   "
        head[510:512] = b"\x55\xaa"
        self.assertEqual(volumes.filesystem_of(bytes(head[:512])), "BitLocker")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        image = Path(tmp.name) / "locked.img"
        image.write_bytes(head)
        reader = volumes.SourceReader(rawdisk.FileReader(str(image)))
        self.addCleanup(reader.close)
        parts, _ = volumes.table_partitions(reader)
        self.assertEqual([p.type_name for p in parts], ["BitLocker"])
        self.assertNotIn("BitLocker", volumes.BROWSABLE)


class WriterTest(unittest.TestCase):
    def test_large_write_is_chunked_and_cancel_removes_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.bin"
            (Path(tmp) / "src").write_bytes(bytes(range(256)) * 12289)
            reader = volumes.SourceReader(rawdisk.FileReader(Path(tmp) / "src"))
            chunks = list(volumes.range_chunks(reader, 0, reader.size))
            self.assertEqual([len(c) for c in chunks], [volumes.CHUNK] * 3 + [256 * 12289 - 3 * volumes.CHUNK])
            cancel = threading.Event()
            with self.assertRaises(volumes.Cancelled):
                volumes.write_chunks(path, iter(chunks), cancel, lambda _n: cancel.set())
            self.assertFalse(path.exists())
            path.write_bytes(b"old")
            target, size, _ = volumes.write_chunks(path, iter(chunks), threading.Event())
            self.assertEqual((target.name, size, path.read_bytes()), ("a_2.bin", reader.size, b"old"))
            reader.close()

    def test_safe_target_stays_inside_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = volumes.safe_target(Path(tmp), "/../..\\x/CON")
            self.assertTrue(target.resolve().is_relative_to(Path(tmp).resolve()))


if __name__ == "__main__":
    unittest.main()
