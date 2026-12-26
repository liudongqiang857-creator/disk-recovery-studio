"""源盘保护的“无法判断即拒绝”测试。只用假后端和临时文件，不打开任何设备。"""

import pathlib
import tempfile
import unittest

from diskrecovery.engine import rawdisk
from test_rawdisk import FakeBackend, FakeDevice

DATA = bytes(range(256)) * 4


class MemoryReader(rawdisk.RawReader):
    def __init__(self, **attrs: object) -> None:
        self.__dict__.update(attrs)

    @property
    def size(self) -> int:
        return len(DATA)

    def read(self, offset: int, length: int) -> bytes:
        return DATA[offset : offset + length]


class Wrapper(rawdisk.RawReader):
    """不暴露任何设备元数据的包装读取器。"""

    def __init__(self, inner: object) -> None:
        self.parts = [inner]

    @property
    def size(self) -> int:
        return self.parts[0].size

    def read(self, offset: int, length: int) -> bytes:
        return self.parts[0].read(offset, length)


class SafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.dest = self.dir / "out.img"
        self.backend = FakeBackend(
            devices={
                r"\\.\PhysicalDrive0": FakeDevice(data=DATA),
                r"\\.\C:": FakeDevice(data=DATA),
            },
            volume_to_disks={"C:": {0}, "E:": {1}},
            forced_path_volume="E:",
        )

    def device(self, path: str = r"\\.\PhysicalDrive0") -> rawdisk.DeviceReader:
        reader = rawdisk.DeviceReader(path, backend=self.backend)
        self.addCleanup(reader.close)
        return reader

    def assert_refused(self, reader: rawdisk.RawReader) -> None:
        with self.assertRaises(rawdisk.UnsafeTargetError):
            rawdisk.make_image(reader, self.dest, backend=self.backend)
        self.assertFalse(self.dest.exists())

    def assert_allowed(self, reader: rawdisk.RawReader) -> None:
        self.assertTrue(rawdisk.make_image(reader, self.dest, backend=self.backend).completed)
        self.assertEqual(self.dest.read_bytes(), DATA)

    def test_unresolvable_destination_volume(self) -> None:
        for path in (r"\\.\PhysicalDrive0", r"\\.\C:"):
            self.backend.get_path_volume = lambda _: None
            self.assert_refused(self.device(path))

    def test_unresolvable_destination_disk(self) -> None:
        self.backend.forced_path_volume = "Z:"
        self.assert_refused(self.device())
        self.assert_refused(self.device(r"\\.\C:"))

    def test_backend_query_error(self) -> None:
        def fail(_: str) -> set[int]:
            raise OSError("query failed")

        self.backend.get_volume_disk_numbers = fail
        self.assert_refused(self.device())

    def test_device_like_reader_without_usable_metadata(self) -> None:
        for attrs in (
            {"backend": self.backend},
            {"device_path": r"\\.\PhysicalDrive0"},
            {"disk_number": None, "volume": None},
            {"disk_number": "0"},
            {"volume": "C"},
            {"path": r"\\.\PhysicalDrive0"},
        ):
            with self.subTest(attrs=attrs):
                self.assert_refused(MemoryReader(**attrs))

    def test_wrapped_device_reader_is_checked(self) -> None:
        self.backend.forced_path_volume = "C:"
        self.assert_refused(Wrapper(Wrapper(self.device())))

    def test_wrapped_device_reader_on_other_disk_allowed(self) -> None:
        self.assert_allowed(Wrapper(self.device()))

    def test_memory_reader_allowed(self) -> None:
        self.assert_allowed(MemoryReader())

    def test_file_reader_allowed_without_volume_query(self) -> None:
        source = self.dir / "src.img"
        source.write_bytes(DATA)
        self.backend.get_path_volume = lambda _: None
        with rawdisk.FileReader(source) as reader:
            self.assert_allowed(reader)


if __name__ == "__main__":
    unittest.main()
