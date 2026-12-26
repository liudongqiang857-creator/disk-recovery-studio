import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
from dataclasses import dataclass, field

from diskrecovery.engine import rawdisk


@dataclass
class FakeDevice:
    data: bytes = b""
    sector_size: int = 512
    virtual_size: int | None = None
    permanent_bad_sectors: set[int] = field(default_factory=set)
    transient_single_failures: dict[int, int] = field(default_factory=dict)
    short_read_sectors: set[int] = field(default_factory=set)

    @property
    def size(self) -> int:
        return self.virtual_size if self.virtual_size is not None else len(self.data)


class FakeBackend:
    """Pure in-memory OSBackend replacement; never touches real hardware."""

    def __init__(
        self,
        *,
        admin: bool = True,
        devices: dict[str, FakeDevice] | None = None,
        disks: list[rawdisk.DiskInfo] | None = None,
        volume_to_disks: dict[str, set[int]] | None = None,
        forced_path_volume: str | None = None,
        deny_open_paths: set[str] | None = None,
        geometry_error_paths: set[str] | None = None,
    ) -> None:
        self.admin = admin
        self.devices: dict[str, FakeDevice] = dict(devices or {})
        self.disks: list[rawdisk.DiskInfo] = list(disks or [])
        self.volume_to_disks: dict[str, set[int]] = {
            k.upper(): set(v) for k, v in (volume_to_disks or {}).items()
        }
        self.forced_path_volume = forced_path_volume
        self.deny_open_paths: set[str] = set(deny_open_paths or ())
        self.geometry_error_paths: set[str] = set(geometry_error_paths or ())

        self._next_handle = 100
        self.open_handles: dict[int, str] = {}
        self.closed_handles: list[int] = []
        self.open_calls: list[str] = []
        self.read_calls: list[tuple[str, int, int]] = []

    def is_admin(self) -> bool:
        return self.admin

    def open_device(self, device_path: str) -> int:
        self.open_calls.append(device_path)
        if not self.admin or device_path in self.deny_open_paths:
            raise rawdisk.PrivilegeError(
                f"需要管理员权限 (Administrator) 才能打开设备: {device_path}"
            )
        if device_path not in self.devices:
            raise rawdisk.DeviceNotFoundError(f"设备不存在: {device_path}")
        handle = self._next_handle
        self._next_handle += 1
        self.open_handles[handle] = device_path
        return handle

    def close_device(self, handle: int) -> None:
        if handle in self.open_handles:
            del self.open_handles[handle]
            self.closed_handles.append(handle)

    def get_device_geometry(self, handle: int) -> tuple[int, int]:
        path = self.open_handles[handle]
        if path in self.geometry_error_paths:
            raise rawdisk.RawDiskError(f"模拟几何查询失败: {path}")
        dev = self.devices[path]
        return (dev.size, dev.sector_size)

    def read_aligned(self, handle: int, offset: int, length: int) -> bytes:
        path = self.open_handles[handle]
        dev = self.devices[path]
        ss = dev.sector_size
        if offset < 0 or length <= 0 or offset % ss != 0 or length % ss != 0:
            raise AssertionError(
                f"Unaligned or invalid read_aligned call: offset={offset}, length={length}, sector_size={ss}"
            )
        self.read_calls.append((path, offset, length))

        start_sec = offset // ss
        end_sec = (offset + length) // ss
        is_single = (length == ss)

        for sec in range(start_sec, end_sec):
            if sec in dev.permanent_bad_sectors:
                raise OSError(f"CRC bad sector {sec}")
            rem = dev.transient_single_failures.get(sec, 0)
            if rem > 0:
                if is_single:
                    dev.transient_single_failures[sec] = rem - 1
                raise OSError(f"Transient I/O error at sector {sec}")
            if sec in dev.short_read_sectors:
                return b"\xaa" * max(1, ss // 4)

        chunk = dev.data[offset : offset + length]
        if len(chunk) < length:
            chunk = chunk + b"\x00" * (length - len(chunk))
        return chunk

    def list_disks(self) -> list[rawdisk.DiskInfo]:
        if not self.admin:
            raise rawdisk.PrivilegeError("需要管理员权限 (Administrator) 才能枚举磁盘")
        return list(self.disks)

    def get_volume_disk_numbers(self, volume: str) -> set[int]:
        return set(self.volume_to_disks.get(volume.upper(), set()))

    def get_path_volume(self, path: str) -> str | None:
        if self.forced_path_volume is not None:
            return self.forced_path_volume
        drive, _ = os.path.splitdrive(os.path.abspath(path))
        if len(drive) == 2 and drive[0].isalpha() and drive[1] == ":":
            return drive.upper()
        return None


def make_pattern_bytes(size: int, sector_size: int = 512) -> bytes:
    """Create deterministic data where every sector has a distinct recognizable pattern."""
    buf = bytearray(size)
    for i in range(size):
        sec = i // sector_size
        buf[i] = (sec * 37 + (i % sector_size) * 13 + 7) % 256
    return bytes(buf)


class TestConventionsAndConstants(unittest.TestCase):
    def test_constants_and_readonly_access_flags(self) -> None:
        self.assertEqual(rawdisk.GENERIC_READ, 0x80000000)
        self.assertEqual(rawdisk.DEFAULT_SECTOR_SIZE, 512)
        self.assertEqual(rawdisk.MAX_SINGLE_READ_SIZE, 64 * 1024 * 1024)
        self.assertEqual(rawdisk.Win32Backend.OPEN_ACCESS, 0x80000000)
        # Ensure no write flags (GENERIC_WRITE=0x40000000, GENERIC_ALL=0x10000000)
        self.assertEqual(rawdisk.Win32Backend.OPEN_ACCESS & 0x40000000, 0)
        self.assertEqual(rawdisk.Win32Backend.OPEN_ACCESS & 0x10000000, 0)

    def test_win32_backend_interface_exists(self) -> None:
        required_methods = (
            "is_admin",
            "open_device",
            "close_device",
            "get_device_geometry",
            "read_aligned",
            "list_disks",
            "get_volume_disk_numbers",
            "get_path_volume",
        )
        for name in required_methods:
            self.assertTrue(
                callable(getattr(rawdisk.Win32Backend, name, None)),
                f"Win32Backend missing method {name}",
            )
        # Instantiating default backend must not access hardware or raise
        backend = rawdisk.get_default_backend()
        self.assertIsInstance(backend, rawdisk.Win32Backend)

    def test_exception_hierarchy(self) -> None:
        self.assertTrue(issubclass(rawdisk.PrivilegeError, rawdisk.RawDiskError))
        self.assertTrue(issubclass(rawdisk.PrivilegeError, PermissionError))
        self.assertTrue(issubclass(rawdisk.DeviceNotFoundError, rawdisk.RawDiskError))
        self.assertTrue(issubclass(rawdisk.DeviceNotFoundError, FileNotFoundError))
        self.assertTrue(issubclass(rawdisk.UnsafeTargetError, rawdisk.RawDiskError))

    def test_bus_type_name_mapping(self) -> None:
        self.assertEqual(rawdisk.bus_type_name(0), "Unknown")
        self.assertEqual(rawdisk.bus_type_name(7), "USB")
        self.assertEqual(rawdisk.bus_type_name(11), "SATA")
        self.assertEqual(rawdisk.bus_type_name(17), "NVMe")
        self.assertEqual(rawdisk.bus_type_name(1), "SCSI")
        self.assertEqual(rawdisk.bus_type_name(10), "SAS")
        self.assertEqual(rawdisk.bus_type_name(-1), "Unknown")
        self.assertEqual(rawdisk.bus_type_name(9999), "Unknown")


class TestFileReader(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = pathlib.Path(self._tmp.name)
        self.sample_data = make_pattern_bytes(2048, 512)
        self.img_path = self.tmpdir / "sample.img"
        self.img_path.write_bytes(self.sample_data)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_basic_reads_and_properties(self) -> None:
        orig_stat = self.img_path.stat()
        with rawdisk.FileReader(self.img_path) as reader:
            self.assertIsInstance(reader, rawdisk.RawReader)
            self.assertEqual(reader.size, 2048)
            self.assertEqual(reader.sector_size, 512)
            self.assertEqual(reader.bad_sectors, [])
            self.assertFalse(reader.closed)
            self.assertFalse(hasattr(reader, "write"))
            self.assertFalse(hasattr(reader, "truncate"))

            self.assertEqual(reader.read(0, 2048), self.sample_data)
            self.assertEqual(reader.read(10, 25), self.sample_data[10:35])
            self.assertEqual(reader.read(511, 2), self.sample_data[511:513])
            self.assertEqual(reader.read(0, 0), b"")
            self.assertEqual(reader.read(100, 0), b"")

        self.assertTrue(reader.closed)
        # Idempotent close
        reader.close()
        with self.assertRaises(ValueError):
            reader.read(0, 1)

        # File must remain completely unmodified
        self.assertEqual(self.img_path.read_bytes(), self.sample_data)
        self.assertEqual(self.img_path.stat().st_mtime_ns, orig_stat.st_mtime_ns)

    def test_out_of_bounds_and_empty_file(self) -> None:
        with rawdisk.FileReader(self.img_path) as reader:
            self.assertEqual(reader.read(2040, 100), self.sample_data[2040:])
            self.assertEqual(reader.read(2048, 10), b"")
            self.assertEqual(reader.read(5000, 10), b"")
            # Huge length on small file safely returns remaining bytes without OOM
            self.assertEqual(reader.read(0, 10**12), self.sample_data)

        empty_path = self.tmpdir / "empty.img"
        empty_path.write_bytes(b"")
        with rawdisk.FileReader(empty_path) as reader:
            self.assertEqual(reader.size, 0)
            self.assertEqual(reader.read(0, 100), b"")
            self.assertEqual(reader.read(0, 0), b"")

    def test_invalid_arguments_and_max_read_size(self) -> None:
        with rawdisk.FileReader(self.img_path, max_read_size=16) as reader:
            self.assertEqual(reader.read(0, 16), self.sample_data[:16])
            with self.assertRaises(ValueError):
                reader.read(0, 17)
            # Near EOF actual_length=8 <= 16 should succeed even if requested length is huge
            self.assertEqual(reader.read(2040, 1000), self.sample_data[2040:])

            for bad_off, bad_len in [
                (-1, 10),
                (0, -1),
                (-5, -5),
                (True, 10),
                (0, False),
                ("0", 10),
                (0, 1.5),
            ]:
                with self.assertRaises(ValueError):
                    reader.read(bad_off, bad_len)  # type: ignore[arg-type]

    def test_invalid_constructor_inputs(self) -> None:
        with self.assertRaises(rawdisk.DeviceNotFoundError):
            rawdisk.FileReader(self.tmpdir / "does_not_exist.img")
        with self.assertRaises(rawdisk.RawDiskError):
            rawdisk.FileReader(self.tmpdir)
        with self.assertRaises(ValueError):
            rawdisk.FileReader("")
        with self.assertRaises(ValueError):
            rawdisk.FileReader(r"\\.\PhysicalDrive0")
        with self.assertRaises(ValueError):
            rawdisk.FileReader(r"\\.\C:")
        with self.assertRaises(ValueError):
            rawdisk.FileReader(self.img_path, sector_size=0)
        with self.assertRaises(ValueError):
            rawdisk.FileReader(self.img_path, sector_size=-512)
        with self.assertRaises(ValueError):
            rawdisk.FileReader(self.img_path, sector_size=True)
        with self.assertRaises(ValueError):
            rawdisk.FileReader(self.img_path, max_read_size=0)


class TestDeviceReaderAlignmentAndSecurity(unittest.TestCase):
    def test_physical_drive_512_alignment_and_slicing(self) -> None:
        data = make_pattern_bytes(4096, 512)
        fb = FakeBackend(
            devices={r"\\.\PhysicalDrive0": FakeDevice(data=data, sector_size=512)}
        )
        with rawdisk.DeviceReader(r"\\.\physicaldrive0", backend=fb) as reader:
            self.assertIsInstance(reader, rawdisk.RawReader)
            self.assertEqual(reader.device_path, r"\\.\PhysicalDrive0")
            self.assertEqual(reader.disk_number, 0)
            self.assertIsNone(reader.volume)
            self.assertEqual(reader.size, 4096)
            self.assertEqual(reader.sector_size, 512)
            self.assertFalse(hasattr(reader, "write"))

            # Unaligned interior of sector 0
            self.assertEqual(reader.read(10, 20), data[10:30])
            self.assertEqual(fb.read_calls[-1], (r"\\.\PhysicalDrive0", 0, 512))

            # Cross sector 0 -> sector 1 boundary
            self.assertEqual(reader.read(500, 30), data[500:530])
            self.assertEqual(fb.read_calls[-1], (r"\\.\PhysicalDrive0", 0, 1024))

            # Multi-sector unaligned (sectors 1, 2, 3)
            self.assertEqual(reader.read(513, 1024), data[513 : 513 + 1024])
            self.assertEqual(fb.read_calls[-1], (r"\\.\PhysicalDrive0", 512, 1536))

            # EOF truncation
            self.assertEqual(reader.read(4090, 50), data[4090:])
            self.assertEqual(fb.read_calls[-1], (r"\\.\PhysicalDrive0", 3584, 512))

            # At/past EOF & length=0 must not call backend
            call_count = len(fb.read_calls)
            self.assertEqual(reader.read(4096, 10), b"")
            self.assertEqual(reader.read(9999, 10), b"")
            self.assertEqual(reader.read(0, 0), b"")
            self.assertEqual(len(fb.read_calls), call_count)

        self.assertTrue(reader.closed)
        self.assertEqual(len(fb.open_handles), 0)
        self.assertEqual(len(fb.closed_handles), 1)
        reader.close()  # idempotent
        self.assertEqual(len(fb.closed_handles), 1)
        with self.assertRaises(ValueError):
            reader.read(0, 1)

    def test_volume_4k_sector_alignment(self) -> None:
        data = make_pattern_bytes(16384, 4096)
        fb = FakeBackend(
            devices={r"\\.\C:": FakeDevice(data=data, sector_size=4096)}
        )
        with rawdisk.DeviceReader(r"\\.\c:", backend=fb) as reader:
            self.assertEqual(reader.device_path, r"\\.\C:")
            self.assertIsNone(reader.disk_number)
            self.assertEqual(reader.volume, "C:")
            self.assertEqual(reader.sector_size, 4096)

            self.assertEqual(reader.read(4090, 20), data[4090:4110])
            self.assertEqual(fb.read_calls[-1], (r"\\.\C:", 0, 8192))

    def test_non_admin_raises_privilege_error(self) -> None:
        fb = FakeBackend(
            admin=False,
            devices={r"\\.\PhysicalDrive0": FakeDevice(data=b"\x00" * 512)},
        )
        with self.assertRaises(rawdisk.PrivilegeError) as ctx:
            rawdisk.DeviceReader(r"\\.\PhysicalDrive0", backend=fb)
        msg = str(ctx.exception)
        self.assertTrue(
            ("管理员" in msg) or ("administrator" in msg.lower()),
            f"PrivilegeError message should mention admin privileges: {msg!r}",
        )
        # Must fail before calling open_device
        self.assertEqual(fb.open_calls, [])

    def test_backend_open_permission_denied_and_not_found(self) -> None:
        fb = FakeBackend(
            admin=True,
            devices={r"\\.\PhysicalDrive0": FakeDevice(data=b"\x00" * 512)},
            deny_open_paths={r"\\.\PhysicalDrive0"},
        )
        with self.assertRaises(rawdisk.PrivilegeError):
            rawdisk.DeviceReader(r"\\.\PhysicalDrive0", backend=fb)

        with self.assertRaises(rawdisk.DeviceNotFoundError):
            rawdisk.DeviceReader(r"\\.\PhysicalDrive9", backend=fb)

    def test_invalid_device_paths_and_params(self) -> None:
        fb = FakeBackend(admin=True)
        invalid_paths = [
            "",
            "sample.img",
            r"C:\sample.img",
            r"\\.\PhysicalDrive",
            r"\\.\PhysicalDrive-1",
            r"\\.\PhysicalDrive00",
            r"\\.\PhysicalDrive0\extra",
            r"\\.\PhysicalDrive0\..\PhysicalDrive1",
            r"\\.\C",
            r"\\.\C:\file",
            r"\\.\1:",
            r"\\.\CD:",
        ]
        for bad_path in invalid_paths:
            with self.assertRaises(ValueError, msg=f"Should reject {bad_path!r}"):
                rawdisk.DeviceReader(bad_path, backend=fb)

        fb.devices[r"\\.\PhysicalDrive0"] = FakeDevice(data=b"\x00" * 512)
        with self.assertRaises(ValueError):
            rawdisk.DeviceReader(r"\\.\PhysicalDrive0", backend=fb, max_retries=-1)
        with self.assertRaises(ValueError):
            rawdisk.DeviceReader(r"\\.\PhysicalDrive0", backend=fb, max_retries=True)
        with self.assertRaises(ValueError):
            rawdisk.DeviceReader(r"\\.\PhysicalDrive0", backend=fb, max_read_size=0)

    def test_huge_single_read_prevented_without_oom(self) -> None:
        ten_tb = 10 * 1024**4
        fb = FakeBackend(
            devices={
                r"\\.\PhysicalDrive0": FakeDevice(
                    data=b"", virtual_size=ten_tb, sector_size=512
                )
            }
        )
        with rawdisk.DeviceReader(r"\\.\PhysicalDrive0", backend=fb) as reader:
            self.assertEqual(reader.size, ten_tb)
            with self.assertRaises(ValueError):
                reader.read(0, rawdisk.MAX_SINGLE_READ_SIZE + 1)
            self.assertEqual(fb.read_calls, [])

            with self.assertRaises(ValueError):
                reader.read(-1, 512)
            with self.assertRaises(ValueError):
                reader.read(0, -512)
            with self.assertRaises(ValueError):
                reader.read(False, 512)  # type: ignore[arg-type]

    def test_corrupted_geometry_raises_and_closes_handle(self) -> None:
        bad_geometries = [
            FakeDevice(data=b"", virtual_size=-10, sector_size=512),
            FakeDevice(data=b"", virtual_size=1024, sector_size=0),
            FakeDevice(data=b"", virtual_size=1024, sector_size=-512),
            FakeDevice(data=b"", virtual_size=1024, sector_size=300),  # not power of 2
            FakeDevice(
                data=b"",
                virtual_size=1024,
                sector_size=rawdisk.MAX_SECTOR_SIZE * 2,
            ),
        ]
        for dev in bad_geometries:
            fb = FakeBackend(devices={r"\\.\PhysicalDrive0": dev})
            with self.assertRaises(rawdisk.RawDiskError):
                rawdisk.DeviceReader(r"\\.\PhysicalDrive0", backend=fb)
            self.assertEqual(
                len(fb.open_handles), 0, "Handle leaked after invalid geometry"
            )

        # Geometry query exception must also close handle
        fb_err = FakeBackend(
            devices={r"\\.\PhysicalDrive0": FakeDevice(data=b"\x00" * 512)},
            geometry_error_paths={r"\\.\PhysicalDrive0"},
        )
        with self.assertRaises(rawdisk.RawDiskError):
            rawdisk.DeviceReader(r"\\.\PhysicalDrive0", backend=fb_err)
        self.assertEqual(len(fb_err.open_handles), 0)


class TestDeviceReaderBadSectors(unittest.TestCase):
    def test_permanent_bad_sector_zero_filled_and_recorded(self) -> None:
        data = make_pattern_bytes(4 * 512, 512)
        fb = FakeBackend(
            devices={
                r"\\.\PhysicalDrive0": FakeDevice(
                    data=data,
                    sector_size=512,
                    permanent_bad_sectors={1},
                )
            }
        )
        with rawdisk.DeviceReader(
            r"\\.\PhysicalDrive0", backend=fb, max_retries=2
        ) as reader:
            result = reader.read(0, 4 * 512)
            expected = data[0:512] + (b"\x00" * 512) + data[1024:2048]
            self.assertEqual(result, expected)

            # Verify small-block retries happened for sector 1 (offset 512, length 512)
            sec1_single_reads = [
                c for c in fb.read_calls if c == (r"\\.\PhysicalDrive0", 512, 512)
            ]
            self.assertEqual(len(sec1_single_reads), 3)  # 1 + max_retries(2)

            self.assertEqual(len(reader.bad_sectors), 1)
            bs = reader.bad_sectors[0]
            self.assertEqual(bs.offset, 512)
            self.assertEqual(bs.length, 512)
            self.assertEqual(bs.sector, 1)
            self.assertTrue(len(bs.error) > 0)

            # Re-reading same bad sector must not create duplicate entries
            self.assertEqual(reader.read(512, 512), b"\x00" * 512)
            self.assertEqual(len(reader.bad_sectors), 1)

    def test_unaligned_read_overlapping_multiple_bad_sectors(self) -> None:
        data = make_pattern_bytes(4 * 512, 512)
        fb = FakeBackend(
            devices={
                r"\\.\PhysicalDrive0": FakeDevice(
                    data=data,
                    sector_size=512,
                    permanent_bad_sectors={0, 2},
                )
            }
        )
        with rawdisk.DeviceReader(
            r"\\.\PhysicalDrive0", backend=fb, max_retries=1
        ) as reader:
            # Read [500, 1600): spans tail of bad sec 0, all good sec 1, all bad sec 2, head of good sec 3
            result = reader.read(500, 1100)
            full_expected = (
                (b"\x00" * 512)
                + data[512:1024]
                + (b"\x00" * 512)
                + data[1536:2048]
            )
            self.assertEqual(result, full_expected[500:1600])
            self.assertEqual([b.sector for b in reader.bad_sectors], [0, 2])
            self.assertEqual([b.offset for b in reader.bad_sectors], [0, 1024])

    def test_transient_bad_sector_recovers_on_retry(self) -> None:
        data = make_pattern_bytes(4 * 512, 512)
        fb = FakeBackend(
            devices={
                r"\\.\PhysicalDrive0": FakeDevice(
                    data=data,
                    sector_size=512,
                    transient_single_failures={1: 2},  # fails twice, succeeds on 3rd
                )
            }
        )
        with rawdisk.DeviceReader(
            r"\\.\PhysicalDrive0", backend=fb, max_retries=2
        ) as reader:
            result = reader.read(0, 4 * 512)
            self.assertEqual(result, data)
            self.assertEqual(reader.bad_sectors, [])

    def test_single_sector_retry_bound_and_zero_retries(self) -> None:
        data = make_pattern_bytes(2 * 512, 512)
        # Fails 3 times, max_retries=1 -> only 2 attempts total, then zero-fill
        fb = FakeBackend(
            devices={
                r"\\.\PhysicalDrive0": FakeDevice(
                    data=data,
                    sector_size=512,
                    transient_single_failures={1: 3},
                )
            }
        )
        with rawdisk.DeviceReader(
            r"\\.\PhysicalDrive0", backend=fb, max_retries=1
        ) as reader:
            result = reader.read(512, 512)
            self.assertEqual(result, b"\x00" * 512)
            self.assertEqual(len(fb.read_calls), 2)
            self.assertEqual(len(reader.bad_sectors), 1)

        # max_retries=0 -> only 1 attempt total
        fb0 = FakeBackend(
            devices={
                r"\\.\PhysicalDrive0": FakeDevice(
                    data=data,
                    sector_size=512,
                    permanent_bad_sectors={0},
                )
            }
        )
        with rawdisk.DeviceReader(
            r"\\.\PhysicalDrive0", backend=fb0, max_retries=0
        ) as reader0:
            self.assertEqual(reader0.read(0, 512), b"\x00" * 512)
            self.assertEqual(len(fb0.read_calls), 1)
            self.assertEqual(len(reader0.bad_sectors), 1)

    def test_corrupted_short_read_handled_as_bad_sector(self) -> None:
        data = make_pattern_bytes(2 * 512, 512)
        fb = FakeBackend(
            devices={
                r"\\.\PhysicalDrive0": FakeDevice(
                    data=data,
                    sector_size=512,
                    short_read_sectors={1},
                )
            }
        )
        with rawdisk.DeviceReader(
            r"\\.\PhysicalDrive0", backend=fb, max_retries=1
        ) as reader:
            result = reader.read(0, 1024)
            self.assertEqual(result, data[:512] + b"\x00" * 512)
            self.assertEqual([b.sector for b in reader.bad_sectors], [1])


class TestListDisks(unittest.TestCase):
    def test_list_disks_sorted_and_sanitized(self) -> None:
        fb = FakeBackend(
            admin=True,
            disks=[
                rawdisk.DiskInfo(
                    number=2,
                    device_path=r"\\.\PhysicalDrive2",
                    model="  Example USB Drive  ",
                    size=32 * 1024**3,
                    sector_size=512,
                    bus_type=" USB ",
                    volumes=("f:", "E:", "e:"),
                ),
                rawdisk.DiskInfo(
                    number=0,
                    device_path=r"\\.\PhysicalDrive0",
                    model="Example NVMe SSD",
                    size=1024**4,
                    sector_size=4096,
                    bus_type="NVMe",
                    volumes=("D:", "C:"),
                ),
                # Corrupted entries that must be skipped safely
                rawdisk.DiskInfo(
                    number=-1,
                    device_path=r"\\.\PhysicalDrive-1",
                    model="BadNegNum",
                    size=1024,
                    sector_size=512,
                    bus_type="SATA",
                ),
                rawdisk.DiskInfo(
                    number=3,
                    device_path=r"\\.\PhysicalDrive3",
                    model="BadNegSize",
                    size=-100,
                    sector_size=512,
                    bus_type="SATA",
                ),
                rawdisk.DiskInfo(
                    number=4,
                    device_path=r"\\.\PhysicalDrive4",
                    model="BadSectorSize",
                    size=1024,
                    sector_size=300,
                    bus_type="SATA",
                ),
                rawdisk.DiskInfo(
                    number=5,
                    device_path=r"\\.\PhysicalDrive5",
                    model="ZeroSector",
                    size=1024,
                    sector_size=0,
                    bus_type="SATA",
                ),
            ],
        )
        disks = rawdisk.list_disks(backend=fb)
        self.assertEqual([d.number for d in disks], [0, 2])
        self.assertEqual(disks[0].model, "Example NVMe SSD")
        self.assertEqual(disks[0].bus_type, "NVMe")
        self.assertEqual(disks[0].volumes, ("C:", "D:"))
        self.assertEqual(disks[1].model, "Example USB Drive")
        self.assertEqual(disks[1].bus_type, "USB")
        self.assertEqual(disks[1].volumes, ("E:", "F:"))

    def test_list_disks_non_admin_and_empty(self) -> None:
        fb_non_admin = FakeBackend(admin=False)
        with self.assertRaises(rawdisk.PrivilegeError):
            rawdisk.list_disks(backend=fb_non_admin)

        fb_empty = FakeBackend(admin=True, disks=[])
        self.assertEqual(rawdisk.list_disks(backend=fb_empty), [])


class TestMakeImage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = pathlib.Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_image_from_file_reader_with_progress(self) -> None:
        src_data = make_pattern_bytes(3000, 512)
        src_path = self.tmpdir / "src.img"
        src_path.write_bytes(src_data)
        dest_path = self.tmpdir / "out.img"

        events: list[tuple[int, int]] = []
        with rawdisk.FileReader(src_path) as reader:
            res = rawdisk.make_image(
                reader,
                dest_path,
                lambda done, total: events.append((done, total)),
                None,
                chunk_size=1024,
            )

        self.assertTrue(res.completed)
        self.assertFalse(res.cancelled)
        self.assertEqual(res.bytes_written, 3000)
        self.assertEqual(res.total_bytes, 3000)
        self.assertEqual(res.bad_sectors, [])
        self.assertEqual(dest_path.read_bytes(), src_data)
        self.assertEqual(events, [(1024, 3000), (2048, 3000), (3000, 3000)])

    def test_image_from_device_reader_with_bad_sectors(self) -> None:
        data = make_pattern_bytes(4 * 512, 512)
        fb = FakeBackend(
            devices={
                r"\\.\PhysicalDrive0": FakeDevice(
                    data=data, sector_size=512, permanent_bad_sectors={2}
                )
            },
            volume_to_disks={"C:": {0}, "E:": {1}},
            forced_path_volume="E:",
        )
        dest_path = self.tmpdir / "disk0.img"
        with rawdisk.DeviceReader(
            r"\\.\PhysicalDrive0", backend=fb, max_retries=1
        ) as reader:
            res = rawdisk.make_image(reader, dest_path, chunk_size=1024)

        self.assertTrue(res.completed)
        self.assertFalse(res.cancelled)
        self.assertEqual(res.bytes_written, 2048)
        self.assertEqual(len(res.bad_sectors), 1)
        self.assertEqual(res.bad_sectors[0].sector, 2)
        expected = data[:1024] + (b"\x00" * 512) + data[1536:2048]
        self.assertEqual(dest_path.read_bytes(), expected)

    def test_image_empty_source(self) -> None:
        src_path = self.tmpdir / "empty.img"
        src_path.write_bytes(b"")
        dest_path = self.tmpdir / "empty_out.img"
        events: list[tuple[int, int]] = []

        with rawdisk.FileReader(src_path) as reader:
            res = rawdisk.make_image(
                reader, dest_path, lambda d, t: events.append((d, t))
            )

        self.assertTrue(res.completed)
        self.assertFalse(res.cancelled)
        self.assertEqual(res.bytes_written, 0)
        self.assertEqual(res.total_bytes, 0)
        self.assertEqual(dest_path.read_bytes(), b"")
        self.assertEqual(events, [(0, 0)])

    def test_image_cancel_midway_and_immediately(self) -> None:
        src_data = make_pattern_bytes(4096, 512)
        src_path = self.tmpdir / "src.img"
        src_path.write_bytes(src_data)

        # Cancel after first chunk
        dest_mid = self.tmpdir / "mid.img"
        checks = 0

        def cancel_after_one() -> bool:
            nonlocal checks
            checks += 1
            return checks > 1

        with rawdisk.FileReader(src_path) as reader:
            res = rawdisk.make_image(
                reader, dest_mid, None, cancel_after_one, chunk_size=1024
            )

        self.assertTrue(res.cancelled)
        self.assertFalse(res.completed)
        self.assertEqual(res.bytes_written, 1024)
        self.assertEqual(res.total_bytes, 4096)
        self.assertEqual(dest_mid.read_bytes(), src_data[:1024])

        # Cancel immediately
        dest_imm = self.tmpdir / "imm.img"
        with rawdisk.FileReader(src_path) as reader:
            res2 = rawdisk.make_image(
                reader, dest_imm, None, lambda: True, chunk_size=1024
            )
        self.assertTrue(res2.cancelled)
        self.assertFalse(res2.completed)
        self.assertEqual(res2.bytes_written, 0)

    def test_refuse_overwrite_existing_file(self) -> None:
        src_path = self.tmpdir / "src.img"
        src_path.write_bytes(b"NEWDATA" * 64)
        existing = self.tmpdir / "existing.img"
        existing.write_bytes(b"KEEP_ME")

        with rawdisk.FileReader(src_path) as reader:
            with self.assertRaises(FileExistsError):
                rawdisk.make_image(reader, existing)

        self.assertEqual(existing.read_bytes(), b"KEEP_ME")

    def test_refuse_writing_to_source_file_itself(self) -> None:
        src_path = self.tmpdir / "src.img"
        src_path.write_bytes(b"ORIGINAL")
        with rawdisk.FileReader(src_path) as reader:
            with self.assertRaises(rawdisk.UnsafeTargetError):
                rawdisk.make_image(reader, src_path)
        self.assertEqual(src_path.read_bytes(), b"ORIGINAL")

    def test_refuse_writing_to_source_disk_volumes(self) -> None:
        data = make_pattern_bytes(1024, 512)
        fb = FakeBackend(
            devices={
                r"\\.\PhysicalDrive0": FakeDevice(data=data, sector_size=512),
                r"\\.\C:": FakeDevice(data=data, sector_size=512),
            },
            volume_to_disks={"C:": {0}, "D:": {0}, "E:": {1}},
        )

        # PhysicalDrive0 -> volume C: (on disk 0) must be refused
        fb.forced_path_volume = "C:"
        dest_c = self.tmpdir / "on_c.img"
        with rawdisk.DeviceReader(r"\\.\PhysicalDrive0", backend=fb) as reader:
            with self.assertRaises(rawdisk.UnsafeTargetError):
                rawdisk.make_image(reader, dest_c)
        self.assertFalse(dest_c.exists())

        # PhysicalDrive0 -> volume D: (also on disk 0) must be refused
        fb.forced_path_volume = "D:"
        dest_d = self.tmpdir / "on_d.img"
        with rawdisk.DeviceReader(r"\\.\PhysicalDrive0", backend=fb) as reader:
            with self.assertRaises(rawdisk.UnsafeTargetError):
                rawdisk.make_image(reader, dest_d)
        self.assertFalse(dest_d.exists())

        # Volume C: -> volume C: must be refused
        fb.forced_path_volume = "C:"
        dest_vc = self.tmpdir / "vol_c.img"
        with rawdisk.DeviceReader(r"\\.\C:", backend=fb) as reader:
            with self.assertRaises(rawdisk.UnsafeTargetError):
                rawdisk.make_image(reader, dest_vc)
        self.assertFalse(dest_vc.exists())

        # Volume C: -> volume D: (different volume) must be allowed
        fb.forced_path_volume = "D:"
        dest_vd = self.tmpdir / "vol_c_to_d.img"
        with rawdisk.DeviceReader(r"\\.\C:", backend=fb) as reader:
            res = rawdisk.make_image(reader, dest_vd)
        self.assertTrue(res.completed)
        self.assertEqual(dest_vd.read_bytes(), data)

    def test_path_traversal_and_unsafe_targets_rejected(self) -> None:
        src_path = self.tmpdir / "src.img"
        src_path.write_bytes(b"ABCD")
        safe_dir = self.tmpdir / "safe"
        safe_dir.mkdir()

        with rawdisk.FileReader(src_path) as reader:
            # Explicit ".." segment
            with self.assertRaises(rawdisk.UnsafeTargetError):
                rawdisk.make_image(
                    reader, str(safe_dir / ".." / "escaped.img")
                )
            # Outside base_dir
            with self.assertRaises(rawdisk.UnsafeTargetError):
                rawdisk.make_image(
                    reader, self.tmpdir / "outside.img", base_dir=safe_dir
                )
            # Windows device paths
            with self.assertRaises(rawdisk.UnsafeTargetError):
                rawdisk.make_image(reader, r"\\.\PhysicalDrive1")
            with self.assertRaises(rawdisk.UnsafeTargetError):
                rawdisk.make_image(reader, r"\\.\E:")
            # Empty or null byte
            with self.assertRaises(rawdisk.UnsafeTargetError):
                rawdisk.make_image(reader, "")
            with self.assertRaises(rawdisk.UnsafeTargetError):
                rawdisk.make_image(reader, str(safe_dir / "bad\x00.img"))

            # Valid relative path inside base_dir succeeds
            res = rawdisk.make_image(reader, "good.img", base_dir=safe_dir)
            self.assertTrue(res.completed)
            self.assertEqual((safe_dir / "good.img").read_bytes(), b"ABCD")

    def test_invalid_chunk_size_closed_reader_and_short_reader_guard(self) -> None:
        src_path = self.tmpdir / "src.img"
        src_path.write_bytes(b"12345678")
        reader = rawdisk.FileReader(src_path)
        with self.assertRaises(ValueError):
            rawdisk.make_image(reader, self.tmpdir / "a.img", chunk_size=0)
        with self.assertRaises(ValueError):
            rawdisk.make_image(reader, self.tmpdir / "b.img", chunk_size=-1)
        with self.assertRaises(ValueError):
            rawdisk.make_image(
                reader,
                self.tmpdir / "c.img",
                chunk_size=rawdisk.MAX_SINGLE_READ_SIZE + 1,
            )
        reader.close()
        with self.assertRaises(ValueError):
            rawdisk.make_image(reader, self.tmpdir / "d.img")

        # Faulty custom reader returning b"" prematurely must not infinite-loop
        class PrematureEOFReader(rawdisk.RawReader):
            @property
            def size(self) -> int:
                return 1024

            def read(self, offset: int, length: int) -> bytes:
                return b""

        dest_eof = self.tmpdir / "eof.img"
        res = rawdisk.make_image(PrematureEOFReader(), dest_eof, chunk_size=512)
        self.assertFalse(res.completed)
        self.assertFalse(res.cancelled)
        self.assertEqual(res.bytes_written, 0)


class TestCLI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = pathlib.Path(self._tmp.name)
        self.disk_data = make_pattern_bytes(2048, 512)
        self.backend = FakeBackend(
            admin=True,
            devices={
                r"\\.\PhysicalDrive0": FakeDevice(
                    data=self.disk_data,
                    sector_size=512,
                    permanent_bad_sectors={1},
                )
            },
            disks=[
                rawdisk.DiskInfo(
                    number=0,
                    device_path=r"\\.\PhysicalDrive0",
                    model="Test NVMe SSD",
                    size=2048,
                    sector_size=512,
                    bus_type="NVMe",
                    volumes=("C:",),
                )
            ],
            volume_to_disks={"C:": {0}, "E:": {1}},
            forced_path_volume="E:",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(
        self, argv: list[str], backend: FakeBackend | None = None
    ) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rawdisk.main(argv, backend=backend or self.backend)
        return code, out.getvalue(), err.getvalue()

    def test_cli_list_json_and_text_and_non_admin(self) -> None:
        code, out, err = self._run_cli(["list", "--json"])
        self.assertEqual(code, 0, err)
        parsed = json.loads(out)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["number"], 0)
        self.assertEqual(parsed[0]["model"], "Test NVMe SSD")
        self.assertEqual(parsed[0]["bus_type"], "NVMe")
        self.assertEqual(parsed[0]["size"], 2048)

        code_txt, out_txt, _ = self._run_cli(["list"])
        self.assertEqual(code_txt, 0)
        self.assertIn("Test NVMe SSD", out_txt)
        self.assertIn("NVMe", out_txt)

        non_admin = FakeBackend(admin=False)
        code_na, _, err_na = self._run_cli(["list"], backend=non_admin)
        self.assertEqual(code_na, 3)
        self.assertTrue(len(err_na.strip()) > 0)

    def test_cli_read_file_and_device(self) -> None:
        img_path = self.tmpdir / "file.img"
        img_path.write_bytes(b"\x00\x01\x02\x03\xde\xad\xbe\xef")
        code, out, err = self._run_cli(
            ["read", str(img_path), "--offset", "4", "--length", "4"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "deadbeef")

        # Device read across good sector 0 -> bad sector 1 boundary
        code_d, out_d, err_d = self._run_cli(
            ["read", r"\\.\PhysicalDrive0", "--offset", "510", "--length", "4"]
        )
        self.assertEqual(code_d, 0, err_d)
        expected_hex = (self.disk_data[510:512] + b"\x00\x00").hex()
        self.assertEqual(out_d.strip(), expected_hex)

    def test_cli_image_success_and_safety_errors(self) -> None:
        dest = self.tmpdir / "cli_out.img"
        code, out, err = self._run_cli(
            ["image", r"\\.\PhysicalDrive0", str(dest), "--retries", "1", "--json"]
        )
        self.assertEqual(code, 0, err)
        info = json.loads(out)
        self.assertTrue(info["completed"])
        self.assertEqual(info["bytes_written"], 2048)
        self.assertEqual(len(info["bad_sectors"]), 1)
        self.assertEqual(info["bad_sectors"][0]["sector"], 1)
        self.assertTrue(dest.exists())

        # Overwrite attempt -> exit code 1
        code_exist, _, err_exist = self._run_cli(
            ["image", r"\\.\PhysicalDrive0", str(dest)]
        )
        self.assertEqual(code_exist, 1)
        self.assertTrue(len(err_exist.strip()) > 0)

        # Same source disk volume -> exit code 1
        self.backend.forced_path_volume = "C:"
        dest_bad = self.tmpdir / "same_disk.img"
        code_unsafe, _, err_unsafe = self._run_cli(
            ["image", r"\\.\PhysicalDrive0", str(dest_bad)]
        )
        self.assertEqual(code_unsafe, 1)
        self.assertFalse(dest_bad.exists())
        self.assertTrue(len(err_unsafe.strip()) > 0)


if __name__ == "__main__":
    unittest.main()
