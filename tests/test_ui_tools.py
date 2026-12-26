"""ext4、虚拟磁盘、RAID、扩展扫描与磁盘写功能的端到端测试。

只使用临时目录里的合成数据，绝不打开任何真实物理设备。
"""

import threading
import unittest

from ui_base import Base  # 须最先导入：没有 PySide6 时整体跳过

import test_carve_ext as ct
import test_disk_recovery as core
import test_ext4 as et
import test_ntfs as nt
import test_vdisk as vt
from support import SECTOR, FakeBackend, exfat_bytes, exfat_in_mbr, in_mbr, raid5_members

from diskrecovery.engine import disk_tools, partition_edit, volumes
from diskrecovery.ui.dialogs import RaidDialog


class Helpers(Base):
    def assert_export_refused(self, victim):
        before = victim.read_bytes()
        self.picker("asksaveasfilename", str(victim))
        count = len(self.errors)
        self.app.export_list()
        self.assertEqual(victim.read_bytes(), before)
        self.assertEqual(len(self.errors), count + 1)

    def preview(self, path):
        self.app.files.selectRow(self.row(path))
        self.wait()
        return self.app.preview_text.toPlainText()


class Ext4Test(Helpers):
    def check(self, data):
        app, path = self.open_bytes(data)
        self.assertEqual([p.type_name for p in app.partitions], ["ext4"])
        self.assertEqual(self.item("/gone.txt").status, "已删除")
        self.assertEqual(self.item("/gone.txt").quality, "可能可恢复")
        self.preview("/extent.bin")
        self.assertIn("extent.bin", app.preview_info.text())
        self.recover("/extent.bin", "/legacy.bin", "/gone.txt")
        self.assertEqual((self.out / "extent.bin").read_bytes(), et.EXTENT_DATA)
        self.assertEqual((self.out / "legacy.bin").read_bytes(), et.LEGACY_DATA)
        self.assertEqual((self.out / "gone.txt").read_bytes(), et.DELETED_DATA)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(self.errors, [])

    def test_whole_volume(self):
        self.check(bytes(et.build_image()))

    def test_partition_in_mbr(self):
        self.check(in_mbr(bytes(et.build_image()), 0x83))

    def test_unrecoverable_entry_never_reads_reused_inode(self):
        app, _ = self.open_bytes(bytes(et.build_image()))
        entry = self.item("/extent.bin").source
        fake = type(entry)(entry.inode_number, "old", "/old", 0, False, True, "unrecoverable", "已重用")
        with self.assertRaises(Exception):
            app.volume.chunks(fake)


class VirtualDiskTest(Helpers):
    def check(self, name):
        app = self.make_app()
        app.open_image(str(self.tmp / name))
        self.wait()
        self.assertEqual(self.errors, [])
        self.assertEqual([i.path for i in app.items], ["/A.TXT"])
        self.assertFalse(self.writable())
        self.recover("/A.TXT")
        self.assertEqual((self.out / "A.TXT").read_bytes(), b"abc")
        self.assert_export_refused(self.tmp / name)

    def test_vhd(self):
        (self.tmp / "d.vhd").write_bytes(vt.fixed_vhd(exfat_bytes()))
        self.check("d.vhd")

    def test_vdi(self):
        data = exfat_bytes()
        data += bytes(-len(data) % 4096)
        blocks = [data[i:i + 4096] for i in range(0, len(data), 4096)]
        self.assertLessEqual(len(blocks), 128)  # 合成头的映射表只有一个扇区
        order = list(range(len(blocks)))[::-1]
        (self.tmp / "d.vdi").write_bytes(vt.fixed_vdi(blocks, order))
        self.check("d.vdi")

    def test_vmdk_protects_extent(self):
        data = exfat_bytes()
        (self.tmp / "d-flat.vmdk").write_bytes(data)
        extent = f'RW {len(data) // SECTOR} FLAT "d-flat.vmdk" 0'
        (self.tmp / "d.vmdk").write_bytes(vt.descriptor(extent))
        self.check("d.vmdk")
        self.assert_export_refused(self.tmp / "d-flat.vmdk")

    def test_dynamic_vhd_is_rejected_not_opened_raw(self):
        (self.tmp / "d.vhd").write_bytes(vt.fixed_vhd(exfat_bytes(), disk_type=3))
        app = self.make_app()
        app.open_image(str(self.tmp / "d.vhd"))
        self.assertIsNone(app.source)
        self.assertEqual(len(self.errors), 1)

    def test_vhd_content_with_img_suffix_is_not_writable(self):
        self.open_bytes(vt.fixed_vhd(exfat_bytes()))
        self.assertFalse(self.writable())
        self.app.tool_erase()
        self.assertEqual(self.confirms, [])
        self.assertEqual(len(self.errors), 1)


class RaidTest(Helpers):
    def members(self):
        paths = []
        for i, data in enumerate(raid5_members(exfat_bytes())):
            path = self.tmp / f"m{i}.img"
            path.write_bytes(data)
            paths.append(str(path))
        return paths

    def test_raid5_with_missing_disk(self):
        paths = self.members()
        app = self.make_app()
        for missing in (None, 0, 1, 2):
            chosen = [None if i == missing else p for i, p in enumerate(paths)]
            self.assertTrue(app.open_raid(chosen, 5, 512, "left-symmetric"))
            self.wait()
            self.assertEqual([i.path for i in app.items], ["/A.TXT"], missing)
            self.assertEqual(self.preview("/A.TXT"), "abc")
        self.assertFalse(self.writable())
        self.recover("/A.TXT")
        self.assertEqual((self.out / "A.TXT").read_bytes(), b"abc")
        self.assert_export_refused(self.tmp / "m0.img")

    def test_bad_parameters_are_reported(self):
        paths = self.members()
        app = self.make_app()
        self.assertFalse(app.open_raid([paths[0], None, None], 5, 512))
        self.assertFalse(app.open_raid([paths[0], paths[0]], 0, 512))
        self.assertIsNone(app.source)
        self.assertEqual(len(self.errors), 2)

    def test_wizard_opens(self):
        app = self.make_app()
        app.raid_wizard()
        self.assertIsInstance(app.raid_dialog, RaidDialog)
        self.assertTrue(app.raid_dialog.isVisible())
        app.raid_dialog.close()


class CarveTest(Helpers):
    def test_extended_types_scan_and_recover(self):
        gif, docx = ct.gif(), ct.office("word/document.xml")
        data = bytearray(64 * 1024)
        data[4096:4096 + len(gif)] = gif
        data[8192:8192 + len(docx)] = docx
        app, _ = self.open_bytes(bytes(data))
        for kind, var in app.carve_types.items():
            var.set(kind in ("gif", "docx"))
        app.deep_scan()
        self.wait()
        self.assertEqual(sorted(i.kind for i in app.carved), ["DOCX", "GIF"])
        app.check_all(True)
        app.recover()
        self.wait()
        self.assertEqual((self.out / "深度扫描" / "GIF" / "carved_000000001000.gif").read_bytes(), gif)
        self.assertEqual((self.out / "深度扫描" / "DOCX" / "carved_000000002000.docx").read_bytes(), docx)
        self.assertEqual(self.errors, [])


class DiskToolTest(Helpers):
    SIZE = 8 * 1024 * 1024

    def setUp(self):
        super().setUp()
        self.open_bytes(bytes(self.SIZE))
        self.image_path = self.tmp / "disk.img"

    def table(self):
        with disk_tools.open_writer(self.image_path) as writer:
            return partition_edit.read_partition_table(writer)

    def backups(self):
        return sorted(self.out.glob("*.ptbk"), key=lambda p: p.stat().st_mtime_ns)

    def new_partition(self, scheme="mbr"):
        self.form(scheme=scheme)
        self.run_tool(self.app.tool_new_table)
        self.form(start=2048, count=8192)
        self.run_tool(self.app.tool_create)
        self.assertEqual(self.errors, [])

    def test_partition_edit_with_backups(self):
        self.assertTrue(self.writable())
        self.new_partition()
        self.assertEqual([(p.start_lba, p.end_lba, p.type_code) for p in self.table().partitions],
                         [(2048, 10240, 0x0C)])
        self.assertEqual([p.start_lba for p in self.app.partitions], [2048])  # 界面已重新读取
        self.form(type="07")
        self.run_tool(self.app.tool_type)
        self.form()
        self.run_tool(self.app.tool_active)
        self.form(count=4096)
        self.run_tool(self.app.tool_resize)
        part = self.table().partitions[0]
        self.assertEqual((part.type_code, part.active, part.end_lba), (7, True, 6144))
        before_delete = self.image_path.read_bytes()
        self.form()
        self.run_tool(self.app.tool_delete)
        self.assertEqual(self.table().partitions, ())
        self.picker("askopenfilename", str(self.backups()[-1]))
        self.run_tool(self.app.tool_restore_table)
        self.assertEqual(self.image_path.read_bytes(), before_delete)
        self.assertEqual(self.errors, [])

    def test_gpt_create(self):
        self.new_partition("gpt")
        table = self.table()
        self.assertEqual((table.scheme, len(table.partitions)), ("gpt", 1))
        self.assertTrue(table.primary_backup_consistent)
        self.assertTrue(self.backups())

    def test_cancel_and_invalid_change_nothing(self):
        self.new_partition()
        before = self.image_path.read_bytes()
        self.answer = False
        self.form()
        self.run_tool(self.app.tool_delete)
        self.run_tool(self.app.tool_erase)
        self.form(fs="exfat")
        self.run_tool(self.app.tool_format)
        self.assertEqual(self.image_path.read_bytes(), before)
        self.answer = True
        self.form(start=2048, count=10)  # 与现有分区重叠：引擎拒绝
        self.run_tool(self.app.tool_create)
        self.assertEqual(self.image_path.read_bytes(), before)
        self.assertIn("重叠", self.errors[0][1])

    def test_format_backup_restore_clone(self):
        self.new_partition()
        self.form(fs="exfat", label="NEW")
        self.run_tool(self.app.tool_format)
        self.assertEqual(self.errors, [])
        self.assertEqual([(p.type_name, p.volume_label) for p in self.app.partitions], [("exFAT", "NEW")])
        formatted = self.image_path.read_bytes()
        self.run_tool(self.app.tool_format)  # 非空分区：拒绝，内容不变
        self.assertEqual(self.image_path.read_bytes(), formatted)
        self.assertEqual(len(self.errors), 1)

        backup = self.tmp / "p.partimg"
        self.form()
        self.picker("asksaveasfilename", str(backup))
        self.run_tool(self.app.tool_backup)
        self.assertEqual(backup.read_bytes(), formatted[2048 * SECTOR:10240 * SECTOR])
        self.run_tool(self.app.tool_backup)  # 目标已存在
        self.assertIn("不覆盖", self.errors[-1][1])

        with open(self.image_path, "r+b") as f:
            f.seek(2048 * SECTOR)
            f.write(b"\xaa" * 4096)
        self.app.open_image(str(self.image_path))
        self.wait()
        self.picker("askopenfilename", str(backup))
        self.run_tool(self.app.tool_restore)
        self.assertEqual(self.image_path.read_bytes(), formatted)

        big = self.tmp / "big.partimg"
        big.write_bytes(bytes(8193 * SECTOR))
        self.picker("askopenfilename", str(big))
        self.run_tool(self.app.tool_restore)
        self.assertIn("大于目标分区", self.errors[-1][1])
        self.assertEqual(self.image_path.read_bytes(), formatted)

        copy = self.tmp / "copy.img"
        self.picker("asksaveasfilename", str(copy))
        self.run_tool(self.app.tool_clone)
        self.assertEqual(copy.read_bytes(), formatted)
        count = len(self.errors)
        self.picker("asksaveasfilename", str(self.image_path))
        self.run_tool(self.app.tool_clone)
        self.assertEqual(len(self.errors), count + 1)
        self.assertEqual(self.image_path.read_bytes(), formatted)

    def test_erase_needs_exact_phrase(self):
        self.new_partition()
        before = self.image_path.read_bytes()
        for phrase in (None, "", "erase image", "yes"):
            self.phrase = phrase
            self.run_tool(self.app.tool_erase)
            self.assertEqual(self.image_path.read_bytes(), before)
        count = len(self.backups())
        self.phrase = "ERASE IMAGE"
        self.run_tool(self.app.tool_erase)
        self.assertEqual(self.image_path.read_bytes(), bytes(self.SIZE))
        self.assertEqual(len(self.backups()), count + 1)
        self.assertEqual(self.app.partitions, [])
        self.assertEqual(self.errors, [])

    def test_busy_and_writing_block_conflicts(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.app.writing = self.app.imaging = True
        self.app.run("占位写任务", lambda _r: release.wait(10), lambda _v: None)
        self.assertFalse(self.writable())
        self.app.tool_erase()
        self.assertEqual(self.confirms, [])
        self.app.read_sector()
        self.assertIn("暂不能查看扇区", self.app.status.get())
        self.assertFalse(self.app.close())  # 写入中拒绝关闭
        self.assertFalse(self.app.closing)
        self.assertEqual(self.infos[-1][0], "正在写入")
        release.set()
        self.wait()
        self.assertFalse(self.app.writing)
        self.assertTrue(self.writable())


class WholeVolumeTableTest(Helpers):
    """整卷文件系统上新建分区表后须能识别为分区表，且备份可完整还原。"""

    def samples(self):
        fat32 = bytes(core.build_synthetic_fat32_partition()[0])
        return {"ext4": bytes(et.build_image()), "exFAT": exfat_bytes(),
                "NTFS": bytes(nt.build_volume()), "FAT32": fat32 + bytes(-len(fat32) % SECTOR)}

    def test_new_table_then_restore(self):
        app = self.make_app()
        for name, volume in self.samples().items():
            for scheme in ("mbr", "gpt"):
                with self.subTest(fs=name, scheme=scheme):
                    path = self.tmp / f"{name}_{scheme}.img"
                    original = volume + bytes(max(0, 256 * SECTOR - len(volume)))
                    path.write_bytes(original)
                    app.open_image(str(path))
                    self.wait()
                    self.assertEqual([(p.type_name, p.source) for p in app.partitions], [(name, "整卷")])
                    self.form(scheme=scheme)
                    self.run_tool(app.tool_new_table)
                    self.assertEqual(self.errors, [])
                    self.assertIn("不可直接访问", self.confirms[-1][1])
                    self.assertFalse(any(p.source == "整卷" for p in app.partitions))
                    with disk_tools.open_writer(path) as writer:
                        self.assertEqual(partition_edit.read_partition_table(writer).scheme, scheme)
                    self.form(start=64, count=32)
                    self.run_tool(app.tool_create)
                    self.assertEqual(self.errors, [])
                    self.assertIn(64, [p.start_lba for p in app.partitions])
                    backup = min(self.out.glob(f"{path.name}.*.ptbk"), key=lambda p: p.stat().st_mtime_ns)
                    self.picker("askopenfilename", str(backup))
                    self.run_tool(app.tool_restore_table)
                    self.assertEqual(self.errors, [])
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual([p.type_name for p in app.partitions], [name])

    def test_failed_new_table_keeps_volume(self):
        original = bytes(et.build_image())
        self.open_bytes(original)
        self.patch(partition_edit, "create_partition_table",
                   lambda *a, **k: (_ for _ in ()).throw(OSError("模拟写入失败")))
        self.form(scheme="mbr")
        self.run_tool(self.app.tool_new_table)
        self.assertEqual(len(self.errors), 1)
        self.assertEqual((self.tmp / "disk.img").read_bytes(), original)


class DuplicateKeyTest(Helpers):
    """引擎返回同路径同簇/同记录号的多项时，列表 key 仍须唯一。"""

    def check(self):
        app = self.app
        self.assertGreater(len(app.items), 1)
        self.assertEqual(len({i.key for i in app.items}), len(app.items))
        app.set_checked(0, True)
        self.assertEqual(sum(i.key in app.checked for i in app.items), 1)

    def test_fat32(self):
        engine = volumes.fat
        original = engine.list_fat32_entries
        self.patch(engine, "list_fat32_entries", lambda *a, **k: original(*a, **k) * 2)
        self.open_bytes(bytes(core.build_synthetic_fat32_partition()[0]))
        self.check()

    def test_ntfs(self):
        cls = volumes.ntfs.NtfsVolume
        original = cls.list_entries
        self.patch(cls, "list_entries", lambda s, *a, **k: list(original(s, *a, **k)) * 2)
        self.open_bytes(bytes(nt.build_volume()))
        self.check()


class DeviceToolTest(Helpers):
    def test_device_source_has_no_write_functions(self):
        app = self.make_app(FakeBackend(exfat_in_mbr()))
        app.open_device("\\\\.\\PhysicalDrive7", "假磁盘")  # 只走内存假后端
        self.wait()
        self.assertTrue(app.is_device)
        self.assertFalse(self.writable())
        app.tool_erase()
        self.assertEqual(self.confirms, [])
        self.assertIn("只读", self.errors[0][1])


if __name__ == "__main__":
    unittest.main()
