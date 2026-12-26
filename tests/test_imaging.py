import importlib
import tempfile
import unittest
from pathlib import Path


imaging = importlib.import_module("diskrecovery.engine.imaging")
partition_edit = importlib.import_module("diskrecovery.engine.partition_edit")
rawdisk = importlib.import_module("diskrecovery.engine.rawdisk")


class Mem(partition_edit.MemoryWriter):
    def __init__(self, data): super().__init__(len(data)); self.data = self._data; self.data[:] = data; self.writes = []
    def write(self, offset, data): self.writes.append((offset, bytes(data))); super().write(offset, data)


class ImagingContractTests(unittest.TestCase):
    def test_backup_and_restore_partition_are_byte_exact_and_non_overwriting(self):
        source = Mem(b"A" * 512 + b"B" * 512 + b"C" * 512)
        target = Mem(b"\0" * 1536)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "part.img"
            result = imaging.backup_partition(source, 1, 1, path)
            self.assertEqual(path.read_bytes(), b"B" * 512)
            self.assertTrue(result.completed)
            with self.assertRaises(FileExistsError): imaging.backup_partition(source, 1, 1, path)
            imaging.restore_partition(source, path, target, 2)
        self.assertEqual(target.data[1024:1536], b"B" * 512)

    def test_clone_and_erase_require_writer_and_explicit_confirmation(self):
        source, target = Mem(bytes(range(256)) * 2), Mem(b"\xff" * 512)
        imaging.clone_image(source, target, chunk_size=128)
        self.assertEqual(target.data, source.data)
        before = bytes(target.data)
        with self.assertRaises(ValueError): imaging.erase_image(target, confirm="yes")
        self.assertEqual(bytes(target.data), before)
        imaging.erase_image(target, confirm="ERASE IMAGE", fill_byte=0xA5)
        self.assertEqual(target.data, b"\xA5" * 512)

    def test_bad_sector_scan_reports_read_errors_without_device_paths(self):
        class Bad(Mem):
            def read(self, offset, length):
                if offset == 512: raise OSError("synthetic bad sector")
                return super().read(offset, length)
        report = imaging.scan_bad_sectors(Bad(b"X" * 1024), sector_size=512)
        self.assertEqual([(x.offset, x.length) for x in report.bad_sectors], [(512, 512)])

    def test_invalid_requests_write_nothing(self):
        class Fake:
            size = 512
            def read(self, offset, length): return bytes(length)
            def write(self, offset, data): raise AssertionError("must not write")
            def flush(self): pass
        source, small = Mem(b"S" * 1024), Mem(b"T" * 512)
        with self.assertRaises(TypeError): imaging.clone_image(source, Fake())
        with self.assertRaises(TypeError): imaging.clone_image(Fake(), small)
        with self.assertRaises(ValueError): imaging.clone_image(source, small)
        with self.assertRaises(ValueError): imaging.clone_image(source, source)
        for confirm, fill in ((True, 0), ("ERASE IMAGE", 256), ("ERASE IMAGE", True)):
            with self.assertRaises(ValueError): imaging.erase_image(small, confirm=confirm, fill_byte=fill)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "p.img"; path.write_bytes(b"P" * 1024)
            with self.assertRaises(ValueError): imaging.restore_partition(source, path, small, 0)
            with self.assertRaises(ValueError): imaging.restore_partition(source, r"\\.\PhysicalDrive0", small, 0)
            with self.assertRaises(ValueError): imaging.backup_partition(source, 1, 2, Path(d) / "o.img")
            with self.assertRaises(rawdisk.UnsafeTargetError): imaging.backup_partition(source, 0, 1, r"\\.\PhysicalDrive0")
            with open(path, "r+b") as handle, rawdisk.FileReader(path) as reader:
                with self.assertRaises(ValueError): imaging.clone_image(reader, partition_edit.FileImageWriter(handle))
            self.assertEqual(path.read_bytes(), b"P" * 1024)
            self.assertEqual(sorted(x.name for x in Path(d).iterdir()), ["p.img"])
        self.assertEqual(small.writes, [])

    def test_failures_are_not_reported_as_success(self):
        class Bad(Mem):
            def read(self, offset, length):
                if offset >= 512: raise OSError("synthetic bad sector")
                return super().read(offset, length)
        class Lossy(Mem):
            def write(self, offset, data): pass
        with self.assertRaises(imaging.ImagingError): imaging.clone_image(Bad(b"X" * 1024), Mem(bytes(1024)), chunk_size=512)
        with self.assertRaises(imaging.ImagingError): imaging.clone_image(Mem(b"X" * 512), Lossy(bytes(512)))
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "part.img"
            with self.assertRaises(imaging.ImagingError): imaging.backup_partition(Bad(b"X" * 1024), 1, 1, dest)
            self.assertFalse(dest.exists())
            self.assertTrue(Path(str(dest) + ".partial").exists())
            with self.assertRaises(FileExistsError): imaging.backup_partition(Mem(b"X" * 1024), 1, 1, dest)


if __name__ == "__main__": unittest.main()
