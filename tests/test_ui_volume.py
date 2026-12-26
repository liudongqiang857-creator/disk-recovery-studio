"""按盘符打开卷（BitLocker 解锁后读取）与 NTFS 大目录测试。

合成数据、内存假后端；真实 Win32 后端被封死，绝不打开任何 \\\\.\\ 设备。
"""

import dataclasses
import struct
import threading

from ui_base import Base  # 须最先导入：没有 PySide6 时整体跳过

import test_exfat_gpt as xt
import test_ntfs as nt
from support import exfat_bytes, exfat_in_mbr

from diskrecovery.engine import ntfs, rawdisk, sources, volumes
from diskrecovery.ui import window

SECTOR = 512
PART_OFFSET = 8 * SECTOR
DISK = "\\\\.\\PhysicalDrive7"


def bitlocker_disk() -> bytes:
    disk = bytearray(64 * SECTOR)
    disk[510:512] = b"\x55\xaa"
    xt.mbr_entry(disk, 0, 0x07, 8, 32)
    disk[PART_OFFSET + 3:PART_OFFSET + 11] = b"-FVE-FS-"
    disk[PART_OFFSET + 510:PART_OFFSET + 512] = b"\x55\xaa"
    return bytes(disk)


class VolumeBackend:
    """一块内存“物理盘”加若干“盘符卷”。extents 为 None 时等同查不到偏移。"""

    def __init__(self, volumes_=None, extents=None, disks_of=None, dest="Z:", bad=(), fail=()):
        self.data = {DISK: bitlocker_disk(), **{f"\\\\.\\{k}": v for k, v in (volumes_ or {"C:": exfat_bytes()}).items()}}
        self.letters = tuple(sorted(k[4:] for k in self.data if k != DISK))
        self.disks_of = {"Z:": {1}, **{k: {7} for k in self.letters}, **(disks_of or {})}
        self.dest, self.bad, self.fail, self.opened = dest, set(bad), set(fail), []
        if extents is not None:
            self.get_volume_extents = lambda letter: extents.get(letter, [])

    def is_admin(self):
        return True

    def open_device(self, path):
        self.opened.append(path)
        if path in self.fail:
            raise OSError("拒绝访问")
        return path

    def close_device(self, handle):
        pass

    def get_device_geometry(self, handle):
        return len(self.data[handle]), SECTOR

    def read_aligned(self, handle, offset, length):
        if handle != DISK and any(offset <= s * SECTOR < offset + length for s in self.bad):
            raise OSError("模拟读不出")
        return bytes(self.data[handle][offset:offset + length])

    def list_disks(self):
        return [rawdisk.DiskInfo(7, DISK, "假 SSD", len(self.data[DISK]), SECTOR, "NVMe", self.letters)]

    def get_volume_disk_numbers(self, volume):
        return set(self.disks_of.get(volume, ()))

    def get_path_volume(self, path):
        return self.dest


class OpenVolumeTest(Base):
    def start(self, **options):
        backend = VolumeBackend(**options)
        app = self.make_app(backend, output=False)
        app.disks = backend.list_disks()
        app.disk_state = "ready"
        app.rebuild_tree()
        return app, backend

    def open_c(self, **options):
        app, backend = self.start(**options)
        app.open_volume("C:")
        self.wait()
        return app, backend

    def open_disk(self, **options):
        app, backend = self.start(**options)
        app.open_device(DISK, "假 SSD")
        self.wait()
        self.assertEqual(app.partitions[0].type_name, "BitLocker")
        self.asked = []
        app.ask_form = lambda title, fields: self.asked.append(fields) or None
        return app, backend

    def click_part(self):
        self.app.load_partition(0)
        self.wait()

    def test_tree_entry_opens_read_only_volume(self):
        app, backend = self.start()
        self.assertIn("按盘符打开 C:", self.texts())
        self.assertEqual(backend.opened, [])  # 列出盘符不读任何内容
        app.activate_node(app._nodes[app.node_for(("volume", "C:"))])
        self.wait()
        self.assertEqual(self.errors, [])
        self.assertEqual(backend.opened, ["\\\\.\\C:"])
        self.assertEqual((app.volume_letter, app.is_device), ("C:", True))
        self.assertTrue(app.items)
        self.assertIn("盘符卷 C:（当前）", self.texts())
        self.assertFalse(self.writable())
        self.assertIn("盘符卷只读", app.write_hint.get())
        self.assertEqual(app.output_dir.get(), "")
        for tool in (app.tool_format, app.tool_erase, app.tool_new_table, app.tool_restore):
            tool()
        self.assertEqual((len(self.errors), self.confirms, self.dialogs), (4, [], []))
        self.assertTrue(self.entries(app.menu_entries("volume", "C:"))["按盘符打开（只读）"])

    def test_locked_or_unreadable_volume_gives_chinese_hint(self):
        locked = bytearray(exfat_bytes())
        locked[3:11] = b"-FVE-FS-"
        for options in ({"volumes_": {"C:": bytes(locked)}}, {"bad": (0,)}, {"fail": ("\\\\.\\C:",)}):
            with self.subTest(options=list(options)):
                backend = VolumeBackend(**options)
                with self.assertRaises(sources.VolumeUnavailableError) as caught:
                    sources.open_volume("c:", backend)
                self.assertIn("解锁", str(caught.exception))
        app, _ = self.open_c(volumes_={"C:": bytes(locked)})
        self.assertIsNone(app.source)
        self.assertIn("解锁", self.errors[-1][1])

    def test_bitlocker_partition_offers_matched_letter(self):
        app, backend = self.open_disk(volumes_={"C:": exfat_bytes(), "D:": exfat_bytes()},
                                      extents={"C:": [(7, 1 << 20)], "D:": [(7, PART_OFFSET)]})
        self.click_part()
        self.assertEqual(self.asked, [])
        self.assertIn("盘符 D:", self.confirms[-1][1])
        self.assertIn("密文", self.confirms[-1][1])
        self.assertEqual(app.volume_letter, "D:")
        self.assertNotIn("\\\\.\\C:", backend.opened)

    def test_bitlocker_offer_can_be_declined_and_is_in_menu(self):
        app, backend = self.open_disk(extents={"C:": [(7, PART_OFFSET)]})
        self.answer = False
        self.click_part()
        self.assertIsNone(app.volume_letter)
        self.assertNotIn("\\\\.\\C:", backend.opened)
        self.assertTrue(self.entries(app.menu_entries("part", 0))["按盘符打开解密后的内容…"])

    def test_unknown_offsets_never_guess(self):
        app, backend = self.open_disk(volumes_={"C:": exfat_bytes(), "D:": exfat_bytes()})
        self.click_part()
        self.assertEqual(self.confirms, [])
        self.assertEqual(self.asked[-1][0][3], ["C:", "D:"])
        self.assertNotIn("\\\\.\\C:", backend.opened)
        app.ask_form = lambda _t, _f: {"letter": "D:"}
        self.click_part()
        self.assertEqual(app.volume_letter, "D:")

    def test_all_letters_elsewhere_or_none(self):
        app, _ = self.open_disk(extents={"C:": [(7, 1 << 20)]})
        self.click_part()
        self.assertEqual(self.asked[-1][0][3], ["C:（查询显示在别处）"])
        app.disks = [rawdisk.DiskInfo(7, DISK, "假 SSD", 1, SECTOR, "NVMe", ())]
        self.click_part()
        self.assertIn("解锁", self.infos[-1][1])

    def test_default_backend_extents_are_parsed_read_only(self):
        class Fake(rawdisk.Win32Backend):
            def open_device(self, path):
                return path

            def close_device(self, handle):
                pass

            def _ioctl(self, handle, code, out_size, in_data=b""):
                assert code == 0x00560000
                entry = (7).to_bytes(4, "little") + bytes(4) + (PART_OFFSET).to_bytes(8, "little") + bytes(8)
                return (1).to_bytes(4, "little") + bytes(4) + entry

        self.assertEqual(sources.volume_extents("C:", Fake()), [(7, PART_OFFSET)])
        self.assertIsNone(sources.volume_extents("C:", object()))

    def recover_one(self):
        self.app.output_dir.set(str(self.out))
        self.recover("/A.TXT")

    def test_recover_to_same_volume_refused(self):
        self.open_c(dest="C:")
        self.recover_one()
        self.assertFalse(self.out.exists())
        self.assertEqual(self.errors[-1][0], "操作失败")
        self.assertIn("源卷", self.errors[-1][1])
        self.assertEqual(self.confirms, [])
        self.picker("asksaveasfilename", str(self.tmp / "list.csv"))
        self.app.export_list()
        self.picker("asksaveasfilename", str(self.tmp / "c.img"))
        self.app.make_image()
        self.wait()
        self.assertFalse((self.tmp / "list.csv").exists())
        self.assertFalse((self.tmp / "c.img").exists())

    def test_same_physical_disk_warns_then_allows(self):
        app, _ = self.open_c(disks_of={"Z:": {7}})
        self.answer = False
        self.recover_one()
        self.assertEqual(self.confirms[-1][0], "同一块物理盘")
        self.assertFalse(self.out.exists())
        self.picker("asksaveasfilename", str(self.tmp / "c.img"))
        app.make_image()
        self.wait()
        self.assertFalse((self.tmp / "c.img").exists())
        self.answer = True
        self.recover_one()
        self.assertEqual((self.out / "A.TXT").read_bytes(), b"abc")

    def test_other_disk_needs_no_warning(self):
        self.open_c()
        self.recover_one()
        self.assertEqual((self.out / "A.TXT").read_bytes(), b"abc")
        self.assertEqual(self.confirms, [])

    def test_unreadable_tail_is_logged_not_fatal(self):
        data = exfat_bytes() + bytes(8 * SECTOR)
        last = len(data) // SECTOR - 1
        app, _ = self.open_c(volumes_={"C:": data}, bad=(last,))
        app.lba.set(str(last))
        app.read_sector()
        self.wait()
        self.assertEqual(self.errors, [])
        self.assertEqual([b.sector for b in app.source.raw.bad_sectors], [last])
        self.assertIn("读不出", app.log_text.toPlainText())
        dest = self.tmp / "v.img"
        self.picker("asksaveasfilename", str(dest))
        app.make_image()
        self.wait()
        self.assertEqual(dest.stat().st_size, len(data))

    def test_deep_scan_of_volume_can_be_stopped(self):
        app, backend = self.open_c(volumes_={"C:": exfat_bytes() + bytes(4 << 20)})
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        original = backend.read_aligned

        def slow(handle, offset, length):
            if offset >= 1 << 20:
                entered.set()
                release.wait(10)
            return original(handle, offset, length)

        backend.read_aligned = slow
        app.deep_scan()
        self.assertTrue(entered.wait(10))
        app.stop()
        release.set()
        self.wait()
        self.assertIn("已停止", app.status_label.text())
        self.assertEqual(app.carved, [])


class LiveVolumeChangedTest(Base):
    """读过/预览过之后卷上的 MFT 记录被改写：缓存里还是旧数据，恢复仍必须拒绝。"""

    def open_ntfs(self):
        self.disk = bytearray(nt.build_volume())
        backend = VolumeBackend(volumes_={"C:": self.disk})
        app = self.make_app(backend)
        app.open_volume("C:")
        self.wait()
        app.output_dir.set(str(self.out))
        return app

    def preview(self, path):
        self.app.files.selectRow(self.row(path))
        self.wait()
        self.assertTrue(self.app.preview_hex.toPlainText())  # 记录和数据都已进缓存

    def record(self, number: int) -> int:
        return next(i for i in range(0, len(self.disk), 512)
                    if self.disk[i:i + 4] == b"FILE" and struct.unpack_from("<I", self.disk, i + 44)[0] == number)

    def assert_refused(self, path):
        self.recover(path)
        report = next(self.out.glob("恢复报告_*.csv")).read_text(encoding="utf-8-sig")
        self.assertIn("发生变化", report)
        self.assertEqual([f for f in self.out.rglob("*") if f.is_file() and f.suffix != ".csv"], [])

    def test_reused_record_is_refused_after_preview(self):
        self.open_ntfs()
        self.preview("/文档/big.bin")
        struct.pack_into("<H", self.disk, self.record(18) + 0x10, 2)  # 序列号 +1：记录已被别的文件占用
        self.assert_refused("/文档/big.bin")

    def test_deleted_after_preview_is_refused(self):
        self.open_ntfs()
        self.preview("/文档/big.bin")
        struct.pack_into("<H", self.disk, self.record(18) + 0x16, 0)  # 只清“在用”标志
        self.assert_refused("/文档/big.bin")

    def test_resized_after_preview_is_refused(self):
        self.open_ntfs()
        self.preview("/文档/big.bin")
        offset = self.record(18) + 56
        while struct.unpack_from("<I", self.disk, offset)[0] != 0x80:
            offset += struct.unpack_from("<I", self.disk, offset + 4)[0]
        struct.pack_into("<QQ", self.disk, offset + 48, 2000, 2000)  # 只改实际大小和已初始化大小
        self.assert_refused("/文档/big.bin")

    def replace_big(self):
        """big.bin 的记录被一个新文件 new.bin 占用（序列号 +1）。"""
        start = self.record(18)
        old, new = "big.bin".encode("utf-16-le"), "new.bin".encode("utf-16-le")
        at = self.disk.index(old, start, start + 1024)
        self.disk[at:at + len(old)] = new
        struct.pack_into("<H", self.disk, start + 0x10, 2)

    def assert_new_file_listed_and_recoverable(self):
        self.wait()
        paths = [i.path for i in self.app.items]
        self.assertIn("/文档/new.bin", paths)
        self.assertNotIn("/文档/big.bin", paths)
        self.recover("/文档/new.bin")
        self.assertEqual((self.out / "文档" / "new.bin").read_bytes(), nt.BIG)
        self.assertEqual(self.errors, [])

    def test_reanalyze_sees_changed_records(self):
        self.open_ntfs()
        self.preview("/文档/big.bin")
        self.replace_big()
        self.app.analyze()
        self.assert_new_file_listed_and_recoverable()

    def test_reload_partition_sees_changed_records(self):
        self.open_ntfs()
        self.preview("/文档/big.bin")
        self.replace_big()
        self.app.load_partition(0)
        self.assert_new_file_listed_and_recoverable()

    def test_reanalyze_sees_changed_boot_sector(self):
        app = self.open_ntfs()
        self.assertEqual(app.partitions[0].type_name, "NTFS")
        self.disk[3:11] = b"-FVE-FS-"  # 卷在打开期间被重新锁定
        app.analyze()
        self.wait()
        self.assertEqual(app.partitions[0].type_name, "BitLocker")

    def test_unchanged_file_still_recovers_after_preview(self):
        self.open_ntfs()
        self.preview("/文档/big.bin")
        self.recover("/文档/big.bin")
        self.assertEqual((self.out / "文档" / "big.bin").read_bytes(), nt.BIG)


class NtfsListingTest(Base):
    def volume(self, data: bytes):
        raw = ntfs.BytesReader(data)
        raw.sector_size = SECTOR
        reader = volumes.SourceReader(raw, threading.Event())
        part = volumes.Part("NTFS", 0, len(data), 0, len(data) // SECTOR, "整卷")
        return reader, part

    def test_same_result_as_engine_listing_with_progress(self):
        data = bytes(nt.build_volume())
        reader, part = self.volume(data)
        seen = []
        volume = volumes.Volume(reader, part, lambda *a: seen.append(a))
        entries = ntfs.NtfsVolume(ntfs.BytesReader(data)).list_entries()
        files = [(n, e) for n, e in enumerate(entries) if not e.is_directory]
        self.assertEqual([(r.key, r.path, r.size, r.deleted, r.quality) for r in volume.files],
                         [(f"fs:{n}:{e.record_number}", e.path, e.size, e.is_deleted, str(e.quality))
                          for n, e in files])
        self.assertEqual(volume.dirs, [e.path for e in entries if e.is_directory and e.path != "/"])
        self.assertTrue(seen and all(0 <= c <= t for c, t, _x in seen))
        engine = ntfs.NtfsVolume(ntfs.BytesReader(data))
        for row in volume.files:
            try:
                expected = b"".join(engine.iter_file_chunks(row.source.record_number))
            except ntfs.NtfsError:
                continue
            self.assertEqual(b"".join(volume.chunks(row.source)), expected, row.path)

    def test_truncated_mft_is_reported(self):
        data = bytes(nt.build_volume())
        reader, part = self.volume(data)
        self.assertEqual(volumes.Volume(reader, part).warnings, [])
        engine = ntfs.NtfsVolume(ntfs.BytesReader(data))
        real = engine._load(0)
        longer = dataclasses.replace(real, data=dataclasses.replace(real.data, real_size=real.data.real_size * 100))
        original = ntfs.NtfsVolume._load
        self.patch(ntfs.NtfsVolume, "_load", lambda v, n: longer if n == 0 else original(v, n))
        self.assertIn("主文件表过于零碎", volumes.Volume(reader, part).warnings[0])

    def test_changed_record_is_refused(self):
        reader, part = self.volume(bytes(nt.build_volume()))
        volume = volumes.Volume(reader, part)
        ref = volume.files[0].source
        with self.assertRaisesRegex(ntfs.NtfsError, "发生变化"):
            volume.chunks(ref._replace(sequence_number=ref.sequence_number + 1))

    def test_stop_during_listing(self):
        reader, part = self.volume(bytes(nt.build_volume()))
        caught = []

        def work():
            try:
                volumes.Volume(reader, part, lambda *_: reader._cancel.set())
            except volumes.Cancelled as exc:
                caught.append(exc)

        thread = threading.Thread(target=work)
        thread.start()
        thread.join(10)
        self.assertEqual(len(caught), 1)

    def test_large_tree_loads_on_expand(self):
        app = self.make_app()
        self.patch(window, "EAGER_DIRS", 3)
        _, path = self.open_bytes(exfat_in_mbr())
        dirs = [f"/a{i:03d}" for i in range(50)] + ["/a000/b", "/a000/b/c"]
        app.dirs = sorted(dirs)
        app._dir_index = app._index_dirs(app.dirs)
        app.rebuild_tree(keep_dirs=True)
        self.assertIsNotNone(app.node_for(("dir", "/a049")))
        parent = app._nodes[app.node_for(("dir", "/a000"))]
        self.assertEqual(parent.childCount(), 0)
        parent.setExpanded(True)
        self.assertEqual(parent.child(0).text(0), "b")
        app.rebuild_tree(keep_dirs=True)
        app.show_node(("dir", "/a000/b/c"))  # 深层目录自动补建祖先节点
        self.assertEqual(app.tree.currentItem().text(0), "c")
