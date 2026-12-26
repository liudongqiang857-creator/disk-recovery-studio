"""partition_edit.py  的验收测试；仅使用内存或临时镜像文件。"""

import io
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from diskrecovery.engine import partition_edit


SECTOR_SIZE = 512
IMAGE_SECTORS = 8192


class MemoryWriter(partition_edit.MemoryWriter):
    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.write_calls = 0

    def write(self, offset: int, data: bytes) -> None:
        super().write(offset, data)
        self.write_calls += 1


class FailingWriter(MemoryWriter):
    def write(self, offset: int, data: bytes) -> None:
        raise OSError("synthetic write failure")


def make_memory_writer() -> MemoryWriter:
    return MemoryWriter(SECTOR_SIZE * IMAGE_SECTORS)


class PartitionEditAcceptanceTests(unittest.TestCase):
    def test_mbr_create_and_round_trip(self) -> None:
        writer = make_memory_writer()
        partition_edit.create_partition_table(writer, "mbr")
        partition_edit.create_partition(
            writer, 2048, 4096, type_code=0x07, name="数据"
        )
        table = partition_edit.read_partition_table(writer)
        self.assertEqual(table.scheme, "mbr")
        self.assertEqual(len(table.partitions), 1)
        self.assertEqual(table.partitions[0].type_code, 0x07)

    def test_mbr_type_active_resize_delete(self) -> None:
        writer = make_memory_writer()
        partition_edit.create_partition_table(writer, "mbr")
        first = partition_edit.create_partition(writer, 2048, 4096, type_code=0x83)
        second = partition_edit.create_partition(writer, 4096, 6144, type_code=0x07)
        partition_edit.change_partition_type(writer, first.id, type_code=0x0B)
        partition_edit.set_active_partition(writer, first.id)
        partition_edit.resize_partition(writer, second.id, 4096, 7168)
        table = partition_edit.read_partition_table(writer)
        self.assertTrue(next(p for p in table.partitions if p.id == first.id).active)
        self.assertEqual(next(p for p in table.partitions if p.id == first.id).type_code, 0x0B)
        partition_edit.delete_partition(writer, second.id)
        self.assertEqual(len(partition_edit.read_partition_table(writer).partitions), 1)

    def test_gpt_primary_backup_crc_and_guid(self) -> None:
        writer = make_memory_writer()
        partition_edit.create_partition_table(writer, "gpt")
        partition_edit.create_partition(
            writer, 2048, 4096, type_guid="00000000-0000-0000-0000-000000000001", name="root"
        )
        table = partition_edit.read_partition_table(writer)
        self.assertEqual(table.scheme, "gpt")
        self.assertEqual(table.partitions[0].name, "root")
        self.assertTrue(table.primary_crc_valid)
        self.assertTrue(table.backup_crc_valid)
        self.assertTrue(table.primary_backup_consistent)

    def test_gpt_active_partition_is_rejected(self) -> None:
        writer = make_memory_writer()
        partition_edit.create_partition_table(writer, "gpt")
        partition = partition_edit.create_partition(
            writer, 2048, 4096, type_guid="00000000-0000-0000-0000-000000000001"
        )
        with self.assertRaises(partition_edit.UnsupportedOperationError):
            partition_edit.set_active_partition(writer, partition.id)

    def test_overlap_and_out_of_bounds_are_rejected_without_writes(self) -> None:
        writer = make_memory_writer()
        partition_edit.create_partition_table(writer, "mbr")
        partition_edit.create_partition(writer, 2048, 4096, type_code=0x83)
        before = bytes(writer._data)
        with self.assertRaises(ValueError):
            partition_edit.create_partition(writer, 3000, 5000, type_code=0x07)
        with self.assertRaises(ValueError):
            partition_edit.create_partition(writer, 4096, IMAGE_SECTORS + 1, type_code=0x07)
        self.assertEqual(bytes(writer._data), before)

    def test_backup_and_restore_partition_table(self) -> None:
        writer = make_memory_writer()
        partition_edit.create_partition_table(writer, "mbr")
        partition_edit.create_partition(writer, 2048, 4096, type_code=0x83)
        backup = partition_edit.backup_partition_table(writer)
        partition_edit.create_partition(writer, 4096, 6144, type_code=0x07)
        partition_edit.restore_partition_table(writer, backup)
        self.assertEqual(len(partition_edit.read_partition_table(writer).partitions), 1)

    def test_write_failure_does_not_leave_partial_change(self) -> None:
        writer = make_memory_writer()
        partition_edit.create_partition_table(writer, "mbr")
        original = bytes(writer._data)
        failing = FailingWriter(writer.size)
        failing._data[:] = writer._data
        with self.assertRaises(OSError):
            partition_edit.create_partition(failing, 2048, 4096, type_code=0x83)
        self.assertEqual(bytes(failing._data), original)

    def test_temporary_image_writer_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "synthetic.img"
            image.write_bytes(b"\0" * (SECTOR_SIZE * IMAGE_SECTORS))
            with image.open("r+b") as handle:
                writer = partition_edit.FileImageWriter(handle)
                partition_edit.create_partition_table(writer, "mbr")
                self.assertEqual(writer.size, SECTOR_SIZE * IMAGE_SECTORS)

    def test_real_disk_path_is_not_an_accepted_input(self) -> None:
        with self.assertRaises((TypeError, ValueError)):
            partition_edit.create_partition_table(r"\\.\PhysicalDrive0", "mbr")


GUID = "0fc63daf-8483-4772-8e79-3d69d8477de4"


class FaultWriter(MemoryWriter):
    """可注入：第 N 次写入只写一半后抛错 / 第 N 次 flush 抛错。"""

    fail_write = fail_flush = None
    persist = False

    def arm(self, *, write=None, flush=None, persist=False) -> None:
        self.fail_write, self.fail_flush, self.persist = write, flush, persist
        self.writes = self.flushes = 0

    def _hit(self, count, target) -> bool:
        return target is not None and (count >= target if self.persist else count == target)

    def write(self, offset: int, data: bytes) -> None:
        if self.fail_write is not None:
            self.writes += 1
            if self._hit(self.writes, self.fail_write):
                if self.writes == self.fail_write:
                    super().write(offset, data[: len(data) // 2 + 64])
                raise OSError(f"write fault {self.writes}")
        super().write(offset, data)

    def flush(self) -> None:
        if self.fail_flush is not None:
            self.flushes += 1
            if self._hit(self.flushes, self.fail_flush):
                raise OSError(f"flush fault {self.flushes}")


def make_gpt_writer() -> FaultWriter:
    writer = FaultWriter(SECTOR_SIZE * IMAGE_SECTORS)
    partition_edit.create_partition_table(writer, "gpt")
    partition_edit.create_partition(writer, 2048, 4096, type_guid=GUID, name="a")
    return writer


class PartitionEditSafetyTests(unittest.TestCase):
    def assert_rolled_back(self, writer, operation) -> None:
        before = bytes(writer._data)
        with self.assertRaises(partition_edit.WriteError) as caught:
            operation()
        self.assertNotIsInstance(caught.exception, partition_edit.RollbackError)
        self.assertEqual(bytes(writer._data), before)

    def test_gpt_mid_write_failure_rolls_back(self) -> None:
        for index in range(1, 5):
            with self.subTest(write=index):
                writer = make_gpt_writer()
                writer.arm(write=index)
                self.assert_rolled_back(
                    writer, lambda: partition_edit.resize_partition(writer, 1, 2048, 6000))
        for index in range(1, 6):
            with self.subTest(create_table_write=index):
                writer = make_gpt_writer()
                writer.arm(write=index)
                self.assert_rolled_back(
                    writer, lambda: partition_edit.create_partition_table(writer, "gpt"))

    def test_gpt_flush_failure_rolls_back(self) -> None:
        for index in (1, 2):
            with self.subTest(flush=index):
                writer = make_gpt_writer()
                writer.arm(flush=index)
                self.assert_rolled_back(
                    writer, lambda: partition_edit.delete_partition(writer, 1))

    def test_rollback_failure_keeps_both_errors(self) -> None:
        for fault in ({"write": 2}, {"flush": 1}):
            with self.subTest(**fault):
                writer = make_gpt_writer()
                writer.arm(persist=True, **fault)
                with self.assertRaises(partition_edit.RollbackError) as caught:
                    partition_edit.delete_partition(writer, 1)
                error = caught.exception
                self.assertIn("状态不可恢复", str(error))
                self.assertIsInstance(error.original_error, OSError)
                self.assertIsInstance(error.rollback_error, OSError)
                self.assertIsNot(error.original_error, error.rollback_error)
                self.assertIs(error.__cause__, error.original_error)
                self.assertIsNotNone(error.backup)

    def test_unauthenticated_writers_are_rejected(self) -> None:
        class Duck:
            size = SECTOR_SIZE * IMAGE_SECTORS
            calls = 0

            def read(self, offset, length):
                self.calls += 1
                return bytes(length)

            def write(self, offset, data):
                self.calls += 1

            def flush(self):
                self.calls += 1

        duck = Duck()
        with self.assertRaises(TypeError):
            partition_edit.create_partition_table(duck, "mbr")
        self.assertEqual(duck.calls, 0)
        for handle in (io.BytesIO(bytes(4096)), Duck()):
            with self.assertRaises(ValueError):
                partition_edit.FileImageWriter(handle)

        class Uninitialised(partition_edit.FileImageWriter):
            def __init__(self):
                self.size = SECTOR_SIZE * IMAGE_SECTORS

        with self.assertRaises(ValueError):
            partition_edit.create_partition_table(Uninitialised(), "mbr")

    def test_device_path_variants_are_rejected(self) -> None:
        variants = (
            r"\\.\PhysicalDrive0", "//./PhysicalDrive0", r"\\?\PhysicalDrive0",
            r"\\?\GLOBALROOT\Device\Harddisk0", r"\??\C:", r"\Device\Harddisk0\DR0",
            "/device/HarddiskVolume1", "/dev/sda", r"\\.\c:",
        )
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "a.img"
            image.write_bytes(bytes(SECTOR_SIZE * 128))
            memory = make_memory_writer()
            partition_edit.create_partition_table(memory, "mbr")
            backup = partition_edit.backup_partition_table(memory)
            with image.open("r+b") as handle:
                for name in variants:
                    with self.subTest(name=name):
                        handle.raw.name = name
                        with self.assertRaises(ValueError):
                            partition_edit.FileImageWriter(handle)
                        labelled = make_memory_writer()
                        labelled.path = name
                        with self.assertRaises(ValueError):
                            partition_edit.create_partition_table(labelled, "mbr")
                        with mock.patch("builtins.open", side_effect=AssertionError("opened")):
                            with self.assertRaises(ValueError):
                                partition_edit.save_partition_table_backup(backup, name)
                            with self.assertRaises(ValueError):
                                partition_edit.load_partition_table_backup(name)

    def test_non_regular_and_append_handles_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "a.img"
            image.write_bytes(bytes(SECTOR_SIZE * 128))
            for mode in ("rb", "a+b"):
                with image.open(mode) as handle, self.assertRaises(ValueError):
                    partition_edit.FileImageWriter(handle)
            with image.open("r+b") as handle:
                fake = mock.Mock(st_mode=stat.S_IFCHR)
                with mock.patch.object(partition_edit.os, "fstat", return_value=fake):
                    with self.assertRaises(ValueError):
                        partition_edit.FileImageWriter(handle)

    def test_backup_file_round_trip_and_no_overwrite(self) -> None:
        writer = make_gpt_writer()
        original = bytes(writer._data)
        backup = partition_edit.backup_partition_table(writer)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "table.ptbk"
            partition_edit.save_partition_table_backup(backup, path)
            saved = path.read_bytes()
            with self.assertRaises(FileExistsError):
                partition_edit.save_partition_table_backup(backup, path)
            self.assertEqual(path.read_bytes(), saved)
            loaded = partition_edit.load_partition_table_backup(path)
        self.assertEqual(loaded, backup)
        partition_edit.delete_partition(writer, 1)
        partition_edit.restore_partition_table(writer, loaded)
        self.assertEqual(bytes(writer._data), original)

    def test_tampered_backup_file_is_rejected(self) -> None:
        backup = partition_edit.backup_partition_table(make_gpt_writer())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "table.ptbk"
            partition_edit.save_partition_table_backup(backup, path)
            good = path.read_bytes()
            flipped = bytearray(good)
            flipped[-1] ^= 1
            for bad in (bytes(flipped), good[:-1], good + b"x", b"X" + good[1:], b""):
                path.write_bytes(bad)
                with self.assertRaises(ValueError):
                    partition_edit.load_partition_table_backup(path)

    def test_restore_rejects_inconsistent_gpt_and_rolls_back(self) -> None:
        writer = make_gpt_writer()
        good = bytes(writer._data)
        writer._data[SECTOR_SIZE + 56] ^= 1  # 主表头 CRC 失效
        damaged = partition_edit.backup_partition_table(writer)
        writer._data[:] = good
        self.assert_rolled_back(
            writer, lambda: partition_edit.restore_partition_table(writer, damaged))


if __name__ == "__main__":
    unittest.main()
