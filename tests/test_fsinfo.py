"""分区条几何与分区参数读取（不需要任何界面库）。"""

import tempfile
import threading
import unittest
from pathlib import Path

import test_ntfs as nt
from support import exfat_bytes

from diskrecovery.app.layout import Segment, chs, disk_segments, segment_widths
from diskrecovery.engine import fsinfo, rawdisk, volumes


class LayoutMathTest(unittest.TestCase):
    def test_segments(self):
        def part(start, size):
            return volumes.Part("NTFS", start, size, 0, 0, "分区表")

        mib = 1 << 20
        kinds = [(s.kind, s.offset, s.size) for s in disk_segments([part(5 * mib, mib), part(mib, 2 * mib)], 10 * mib)]
        self.assertEqual(kinds, [("free", 0, mib), ("part", mib, 2 * mib), ("free", 3 * mib, 2 * mib),
                                 ("part", 5 * mib, mib), ("free", 6 * mib, 4 * mib)])
        self.assertEqual([s.kind for s in disk_segments([part(4096, mib)], mib + 4096)], ["part"])
        self.assertEqual([s.kind for s in disk_segments([], 100)], ["free"])
        self.assertIsInstance(disk_segments([], 100)[0], Segment)
        widths = segment_widths([1, 10**9, 1], 600, 50)
        self.assertAlmostEqual(sum(widths), 600)
        self.assertTrue(all(w >= 50 for w in widths))

    def test_chs(self):
        self.assertEqual(chs(0), (0, 0, 1))
        self.assertEqual(chs(255 * 63 + 63), (1, 1, 1))


class FsInfoLimitTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def patch(self, owner, name, value):
        self.addCleanup(setattr, owner, name, getattr(owner, name))
        setattr(owner, name, value)

    def source(self, name, data):
        path = self.tmp / name
        path.write_bytes(data)
        reader = volumes.SourceReader(rawdisk.FileReader(path), threading.Event())
        self.addCleanup(reader.close)
        return reader, volumes.table_partitions(reader)[0][0]

    def samples(self):
        yield "NTFS", self.source("n.img", bytes(nt.build_volume()))
        yield "exFAT", self.source("e.img", exfat_bytes())

    def test_set_bits_in_chunks(self):
        self.assertEqual(fsinfo._set_bits([b"\xff", b"\xff"], 11), 11)
        self.assertEqual(fsinfo._set_bits([b"\xff\xff\xff"], 16), 16)
        self.assertEqual(fsinfo._set_bits([b"\x01", b"\x80"], 16), 2)
        self.assertIsNone(fsinfo._set_bits([b"\xff"], 9))

    def test_bitmap_over_limit_and_chunked_counting(self):
        for name, (reader, part) in self.samples():
            with self.subTest(name):
                normal = fsinfo.volume_info(reader, part)
                self.assertIn("free_clusters", normal)
                self.patch(fsinfo, "_CHUNK", 1)
                self.assertEqual(fsinfo.volume_info(reader, part), normal)
                self.patch(fsinfo, "_MAX_BITMAP", 0)
                limited = fsinfo.volume_info(reader, part)
                self.assertEqual(limited["total_clusters"], normal["total_clusters"])
                self.assertNotIn("free_clusters", limited)
                self.assertNotIn("used_bytes", limited)
                fsinfo._MAX_BITMAP, fsinfo._CHUNK = 64 << 20, 64 << 10

    def test_exfat_bitmap_loop_stops_on_cancel(self):
        reader, part = self.source("e.img", exfat_bytes())
        base, reads = fsinfo.exfat_gpt.ExFatVolume, []

        def cancelled_read(*_a):
            reads.append(1)
            raise volumes.Cancelled()

        def construct(view):
            volume = base(view)
            view.read = cancelled_read  # 构造完成后，仅位图循环还会读盘
            return volume

        self.patch(fsinfo.exfat_gpt, "ExFatVolume", construct)
        warnings = []
        with self.assertRaises(volumes.Cancelled):
            fsinfo.volume_info(reader, part, warnings)
        self.assertEqual((len(reads), warnings), (1, []))

    def failing(self, error):
        class Reader:
            size, sector_size = 1 << 20, 512

            def read(self, _offset, _length):
                raise error

        return Reader()

    def test_read_errors_become_warnings_cancel_passes(self):
        part = volumes.Part("NTFS", 0, 1 << 20, 0, 2048, "分区表")
        for error in (rawdisk.RawDiskError("坏扇区"), OSError("设备断开")):
            warnings = []
            self.assertEqual(fsinfo.table_info(self.failing(error), warnings), ("", {}))
            self.assertEqual(fsinfo.volume_info(self.failing(error), part, warnings), {})
            self.assertEqual(len(warnings), 2)
            self.assertTrue(all(str(error) in w for w in warnings))
        for call in (lambda r: fsinfo.table_info(r, []), lambda r: fsinfo.volume_info(r, part, [])):
            with self.assertRaises(volumes.Cancelled):
                call(self.failing(volumes.Cancelled()))


if __name__ == "__main__":
    unittest.main()
