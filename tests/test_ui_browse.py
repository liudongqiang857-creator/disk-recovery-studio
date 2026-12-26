"""浏览、恢复、后台任务与物理磁盘（假后端）的端到端测试。"""

import csv
import time
import unittest

from ui_base import QT, Base  # 须最先导入：没有 PySide6 时整体跳过

from PySide6.QtCore import Qt

import test_disk_recovery as core
import test_ntfs as nt
from support import SECTOR, FakeBackend, exfat_bytes, exfat_in_mbr, ntfs_in_gpt

from diskrecovery.app import model
from diskrecovery.engine import disk_recovery as dr

DISK = "\\\\.\\PhysicalDrive7"


class Helpers(Base):
    def preview(self, path):
        item = self.item(path)
        folder = self.app.node_item(("dir", item.folder))
        if folder is not None:
            self.app.activate_node(folder)
        self.app.files.selectRow(self.row(path))
        self.wait()
        return self.app.preview_text.toPlainText()


class Fat32BrowseTest(Helpers):
    def setUp(self):
        super().setUp()
        self.addCleanup(lambda: self.assertEqual(self.errors, []))
        volume, _ = core.build_synthetic_fat32_partition()
        self.png = core.make_sample_png()
        pad = b"\x00" * (-len(volume) % 512)
        self.data = bytes(volume) + pad + self.png + b"\x00" * 512
        self.open_bytes(self.data, "sample.img")
        self.image = self.tmp / "sample.img"

    def recovered(self):
        files = [p for p in self.out.rglob("*") if p.is_file() and not p.name.startswith("恢复报告")]
        return files, list(self.out.glob("恢复报告_*.csv"))

    def test_analyze_and_list(self):
        self.assertTrue(self.app.partitions)
        self.assertEqual(len(self.app.items), 9)
        self.assertEqual(len(self.app.rows), 9)
        self.assertTrue(any(i.status == "已删除" for i in self.app.items))

    def test_search_filter_and_sort(self):
        self.app.status_filter.set("已删除")
        self.app.refresh_list()
        self.assertTrue(self.app.rows)
        self.assertTrue(all(i.status == "已删除" for i in self.app.rows.values()))
        self.app.status_filter.set("全部")
        self.app.search.set("no-such-file")
        self.assertEqual(len(self.app.rows), 0)
        self.app.search.set("")
        self.app.sort_by("size")
        sizes = [i.size for i in self.app.rows.values()]
        self.assertEqual(sizes, sorted(sizes))

    def test_folder_tree_filters(self):
        folders = [v for v in self.app.node_filter.values() if v[0] == "dir"]
        self.assertTrue(folders)
        self.app.activate_node(self.app.node_item(folders[0]))
        prefix = folders[0][1]
        self.assertEqual(self.app.view, ("fs", prefix))
        self.assertTrue(all(i.folder.startswith(prefix) for i in self.app.rows.values()))

    def test_recover_checked_never_overwrites_and_reports(self):
        self.app.check_all(True)
        self.app.recover()
        self.wait()
        files, reports = self.recovered()
        self.assertEqual(len(files), 9)
        self.assertEqual(len(reports), 1)
        with open(reports[0], encoding="utf-8-sig") as f:
            self.assertEqual(len(list(csv.reader(f))), 10)
        before = {p: p.read_bytes() for p in files}
        time.sleep(1.1)
        self.app.recover()
        self.wait()
        self.assertEqual(len(self.recovered()[0]), 18)
        self.assertTrue(all(p.read_bytes() == data for p, data in before.items()))

    def test_deep_scan_preview_and_recover_png(self):
        self.app.deep_scan()
        self.wait()
        png = [row for row, i in self.app.rows.items() if i.kind == "PNG"]
        self.assertEqual(len(png), 1)
        self.app.files.selectRow(png[0])
        QT.processEvents()
        self.assertTrue(self.app.preview_hex.toPlainText().strip())
        self.app.set_checked(png[0], True)
        self.app.recover()
        self.wait()
        files, _ = self.recovered()
        self.assertEqual([p.read_bytes() for p in files], [self.png])

    def test_sector_view_and_source_untouched(self):
        self.app.step_sector(1)
        self.assertEqual(self.app.lba.get(), "1")
        self.assertIn("00000200", self.app.sector_text.toPlainText().lower())
        self.app.lba.set("99999999")
        self.app.read_sector()
        self.assertIn("超出", self.app.status.get())
        self.assertEqual(self.image.read_bytes(), self.data)


class FileSystemTest(Helpers):
    def test_ntfs_in_gpt_browse_preview_recover(self):
        data = ntfs_in_gpt()
        app, path = self.open_bytes(data)
        self.assertEqual([(p.type_name, p.source) for p in app.partitions], [("NTFS", "GPT")])
        self.assertIn(("dir", "/文档"), app.node_filter.values())
        self.assertEqual(self.item("/文档/删除.txt").status, "已删除")
        self.assertEqual(self.preview("/文档/说明 note.txt"), "常驻内容")
        self.recover("/文档/big.bin", "/文档/删除.txt")
        self.assertEqual((self.out / "文档" / "big.bin").read_bytes(), nt.BIG)
        self.assertEqual((self.out / "文档" / "删除.txt").read_bytes(), nt.GONE_NOTE)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(self.errors, [])

    def test_exfat_in_mbr_never_overwrites(self):
        app, _ = self.open_bytes(exfat_in_mbr())
        self.assertEqual([(p.type_name, p.volume_label) for p in app.partitions], [("exFAT", "VOL")])
        self.assertEqual(self.preview("/A.TXT"), "abc")
        self.out.mkdir()
        (self.out / "A.TXT").write_bytes(b"keep")
        self.recover("/A.TXT")
        self.assertEqual((self.out / "A.TXT").read_bytes(), b"keep")
        self.assertEqual((self.out / "A_2.TXT").read_bytes(), b"abc")

    def test_whole_volume_without_partition_table(self):
        app, _ = self.open_bytes(exfat_bytes())
        self.assertEqual([(p.type_name, p.source) for p in app.partitions], [("exFAT", "整卷")])
        self.assertEqual([i.path for i in app.items], ["/A.TXT"])

    def test_fat32_chunks_match_engine(self):
        volume, _ = core.build_synthetic_fat32_partition()
        app, path = self.open_bytes(bytes(volume))
        self.assertTrue(app.items)
        for item in app.items:
            chunks = b"".join(app.volume.chunks(item.source))
            self.assertEqual(chunks, dr.read_fat32_file(path, item.source), item.path)

    def test_failed_entry_is_reported_and_others_recovered(self):
        self.open_bytes(ntfs_in_gpt())
        self.recover("/文档/packed.bin", "/文档/说明 note.txt")  # 压缩文件引擎不支持
        self.assertFalse((self.out / "文档" / "packed.bin").exists())
        self.assertTrue((self.out / "文档" / "说明 note.txt").exists())
        with open(next(self.out.glob("恢复报告_*.csv")), encoding="utf-8-sig") as f:
            results = [row[-1] for row in csv.reader(f)][1:]
        self.assertEqual(sorted(r[:2] for r in results), ["失败", "成功"])

    def test_cannot_export_over_source_image(self):
        app, path = self.open_bytes(exfat_bytes())
        self.picker("asksaveasfilename", str(path))
        app.export_list()
        self.assertEqual(path.read_bytes(), exfat_bytes())
        self.assertEqual(len(self.errors), 1)


class RobustnessTest(Helpers):
    def test_export_write_error_is_reported(self):
        app, _ = self.open_bytes(exfat_bytes())
        self.picker("asksaveasfilename", str(self.tmp / "no_dir" / "a.csv"))
        app.export_list()
        self.assertEqual(self.errors[0][0], "导出失败")

    def test_no_preview_while_task_running(self):
        app, _ = self.open_bytes(exfat_bytes())
        calls = []
        app.item_chunks = lambda *a: calls.append(a) or [b"abc"]
        finish = self.occupy()
        app.files.selectRow(0)
        QT.processEvents()
        finish()
        self.assertEqual(calls, [])
        self.assertEqual(app.preview_view.text(), "任务进行中，暂不预览")

    def test_close_waits_for_worker_before_closing_source(self):
        app, _ = self.open_bytes(exfat_bytes())
        source, seen = app.source, []

        def work(_report):
            app.cancel.wait(10)
            time.sleep(0.2)  # 取消后仍在收尾：此时数据源必须还没关
            seen.append((source.closed, source.raw.closed))

        app.run("占位任务", work, lambda _v: None, cancellable=True)
        self.assertTrue(app.close())
        self.assertEqual(seen, [(False, False)])
        self.assertTrue(source.closed and source.raw.closed)
        with self.assertRaises(ValueError):
            source.read(0, 1)

    def test_done_exception_is_reported_and_tasks_continue(self):
        app = self.make_app()

        def broken(_result):
            raise RuntimeError("done 出错")

        app.run("任务一", lambda _r: 1, broken)
        self.wait()
        self.assertIn("done 出错", self.errors[0][1])
        self.assertFalse(app.busy)
        for key in ("open_image", "open_disk", "make_image", "output"):
            self.assertTrue(app.toolbar_buttons[key].isEnabled(), key)
        results = []
        app.run("任务二", lambda _r: 2, results.append)
        self.wait()
        self.assertEqual(results, [2])

    def test_non_bmp_names_displayed_and_recovered_unchanged(self):
        app, _ = self.open_bytes(exfat_bytes())
        name = "照片\U0001F600.txt"
        app.items = [model.Item("fs:x", name, "/\U0001F4C1", 3, "TXT", "正常", "良好", None)]
        app.item_chunks = lambda *a: [b"abc"]
        app.rebuild_tree(["/\U0001F4C1"])
        app.refresh_list()
        self.assertEqual(app.model.data(app.model.index(0, 1), Qt.ItemDataRole.DisplayRole), name)
        self.assertIn("\U0001F4C1", self.texts())
        app.check_all(True)
        app.recover()
        self.wait()
        self.assertEqual((self.out / "\U0001F4C1" / name).read_bytes(), b"abc")
        self.assertEqual(self.errors, [])


class DeviceTest(Helpers):
    def open_fake(self, backend):
        app = self.make_app(backend)
        app.pick_device()
        self.wait()
        table = app.device_dialog.table
        self.assertEqual(table.item(0, 1).text(), "假 U 盘")
        table.selectRow(0)
        self.assertEqual(app.device_dialog.ok_button.text(), "只读打开")
        app.device_dialog.ok_button.click()
        self.wait()
        return app

    def test_open_browse_and_recover(self):
        backend = FakeBackend(exfat_in_mbr())
        app = self.open_fake(backend)
        self.assertTrue(app.is_device)
        self.assertEqual(app.output_dir.get(), "")  # 打开磁盘后须重新选择保存位置
        app.output_dir.set(str(self.out))
        self.assertEqual(self.preview("/A.TXT"), "abc")
        self.recover("/A.TXT")
        self.assertEqual((self.out / "A.TXT").read_bytes(), b"abc")
        self.assertEqual(self.errors, [])

    def test_refuses_to_save_onto_source_disk(self):
        app = self.open_fake(FakeBackend(exfat_in_mbr(), dest_disks=(7,)))
        app.output_dir.set(str(self.out))
        self.recover("/A.TXT")
        self.assertFalse(self.out.exists())
        self.assertIn("源物理盘", self.errors[0][1])
        dest = self.tmp / "copy.img"
        self.picker("asksaveasfilename", str(dest))
        app.make_image()
        self.wait()
        self.assertFalse(dest.exists())
        self.assertEqual(len(self.errors), 2)

    def test_without_admin_shows_chinese_hint(self):
        backend = FakeBackend(exfat_bytes(), admin=False)
        app = self.make_app(backend)
        app.open_device(DISK, "磁盘 7")
        self.wait()
        self.assertIn("以管理员身份运行", self.errors[0][1])
        self.assertIsNone(app.source)
        self.assertEqual(backend.opened, [])
        self.assertFalse(app.busy)

    def test_make_image_records_bad_sectors(self):
        data = exfat_in_mbr()
        app = self.open_fake(FakeBackend(data, bad=[60]))
        dest = self.tmp / "copy.img"
        self.picker("asksaveasfilename", str(dest))
        app.make_image()
        self.wait()
        expected = bytearray(data)
        expected[60 * SECTOR:61 * SECTOR] = bytes(SECTOR)
        self.assertEqual(dest.read_bytes(), bytes(expected))
        self.assertTrue((self.tmp / "copy.img.坏扇区.csv").exists())
        self.assertIn("坏扇区 1 个", self.infos[-1][1])
        app.make_image()  # 目标已存在：拒绝覆盖
        self.assertIn("不覆盖", self.errors[0][1])


if __name__ == "__main__":
    unittest.main()
