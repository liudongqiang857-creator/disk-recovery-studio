"""主窗口与对话框测试（offscreen、合成数据、内存假设备）。"""

import dataclasses
import os
import subprocess
import sys
import time
from pathlib import Path

from ui_base import Base, QT  # 须最先导入：没有 PySide6 时整体跳过

from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QMessageBox

import test_ext4 as et
import test_ntfs as nt
import test_vdisk as vt
from support import MIB, SECTOR, FakeBackend, exfat_bytes, exfat_in_mbr, gap_image, ntfs_in_gpt

from diskrecovery.app import AppLogic, model
from diskrecovery.engine import disk_tools, partition_edit, rawdisk, volumes
from diskrecovery.ui import prompts
from diskrecovery.ui.dedup_dialog import DedupDialog
from diskrecovery.ui.dialogs import DeviceDialog, FormDialog, RaidDialog
from diskrecovery.ui.folder_dialog import FolderDialog, name_problem
from diskrecovery.ui.widgets import FileModel


class StateTest(Base):
    def test_no_source(self):
        app = self.make_app()
        self.assertFalse(self.writable())
        for key in ("open_image", "open_disk", "make_image", "output"):
            self.assertTrue(app.toolbar_buttons[key].isEnabled(), key)
        for key in ("recover", "scan", "analyze", "stop"):
            self.assertFalse(app.toolbar_buttons[key].isEnabled(), key)
        self.assertIn("原始磁盘镜像", app.toolbar_buttons["format"].toolTip())
        self.assertEqual((app.disk_state, app.disks, app.tree.topLevelItemCount()), ("idle", [], 0))

    def test_menu_bar_and_log(self):
        app = self.make_app()
        self.assertEqual([a.text() for a in app.menuBar().actions()],
                         ["文件(&F)", "磁盘(&D)", "分区(&P)", "工具(&T)", "查看(&V)", "帮助(&H)"])
        self.assertFalse(app.log_visible.get())
        app.log("警告：测试")
        self.assertTrue(app.log_visible.get())

    def test_no_tkinter_dependency(self):
        """应用逻辑不依赖任何界面库；Qt 界面不依赖 tkinter。"""
        code = ("import sys, diskrecovery.app; assert not ({'tkinter', 'PySide6'} & set(sys.modules)); "
                "import diskrecovery.ui.window; assert 'tkinter' not in sys.modules")
        root = Path(__file__).resolve().parents[1]
        done = subprocess.run([sys.executable, "-B", "-c", code], cwd=root, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_prompts_fail_closed(self):
        """没有界面层接管时，确认一律为否、选文件为空、确认词为 None。"""
        app = AppLogic()
        self.assertFalse(app.confirm("t", "x"))
        self.assertEqual(app.filedialog.asksaveasfilename(), "")
        self.assertIsNone(app.simpledialog.askstring("t", "x"))
        self.assertIsNone(app.ask_form("t", []))

    def test_confirm_defaults_to_cancel(self):
        box = prompts.confirm_box("t", "x")
        self.assertIs(box.defaultButton(), box.button(QMessageBox.StandardButton.Cancel))
        self.assertIs(box.escapeButton(), box.button(QMessageBox.StandardButton.Cancel))

    def test_save_dialog_overwrite_option(self):
        ask = prompts.save_dialog("t", [("磁盘镜像", "*.img")], ".img", confirmoverwrite=False)
        self.assertTrue(ask.testOption(QFileDialog.Option.DontConfirmOverwrite))
        self.assertEqual(ask.defaultSuffix(), "img")
        self.assertFalse(prompts.save_dialog("t", [], ".csv").testOption(QFileDialog.Option.DontConfirmOverwrite))


class BrowseTest(Base):
    def test_open_browse_filter_check_preview_recover(self):
        app, path = self.open_bytes(ntfs_in_gpt())
        before = path.read_bytes()
        self.assertEqual(app.scheme_label.text(), "基本\nGPT")
        self.assertIn(("dir", "/文档"), app.node_filter.values())
        self.assertEqual(self.item("/文档/删除.txt").status, "已删除")

        app.files.selectRow(self.row("/文档/说明 note.txt"))
        self.assertEqual(app.preview_text.toPlainText(), "常驻内容")

        app.search_entry.setText("删除")
        self.assertTrue(app.rows and all("删除" in i.path for i in app.rows.values()))
        app.search_entry.setText("")
        app.status_combo.setCurrentText("已删除")
        self.assertTrue(app.rows and all(i.status == "已删除" for i in app.rows.values()))
        app.status_combo.setCurrentText("全部")

        row = self.row("/文档/big.bin")
        app.model.setData(app.model.index(row, 0), Qt.CheckState.Checked.value, Qt.ItemDataRole.CheckStateRole)
        self.assertEqual(app.checked, {self.item("/文档/big.bin").key})
        self.assertIn("已勾选 1 项", app.counter.get())
        app.files.selectRow(row)
        QTest.keyClick(app.files, Qt.Key.Key_Space)
        self.assertEqual(app.checked, set())

        app.sort_by("size")
        sizes = [i.size for i in app.model.items]
        self.assertEqual(sizes, sorted(sizes))

        self.recover("/文档/big.bin", "/文档/删除.txt")
        self.assertEqual((self.out / "文档" / "big.bin").read_bytes(), nt.BIG)
        self.assertEqual((self.out / "文档" / "删除.txt").read_bytes(), nt.GONE_NOTE)
        self.assertEqual(len(list(self.out.glob("恢复报告_*.csv"))), 1)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.errors, [])

    def test_never_overwrites_and_needs_selection(self):
        app, _ = self.open_bytes(exfat_in_mbr())
        app.recover()
        self.assertEqual(self.infos[-1][0], "没有勾选文件")
        self.out.mkdir()
        (self.out / "A.TXT").write_bytes(b"keep")
        self.recover("/A.TXT")
        self.assertEqual((self.out / "A.TXT").read_bytes(), b"keep")
        self.assertEqual((self.out / "A_2.TXT").read_bytes(), b"abc")

    def test_output_dir_asked_when_unset(self):
        app = self.make_app(output=False)
        path = self.tmp / "a.img"
        path.write_bytes(exfat_bytes())
        app.open_image(str(path))
        self.wait()
        app.output_dir.set("")
        self.recover("/A.TXT")
        self.assertEqual(self.dialogs, ["askdirectory"])
        self.assertFalse(self.out.exists())

    def test_export_refuses_source_file(self):
        app, path = self.open_bytes(exfat_bytes())
        before = path.read_bytes()
        self.picker("asksaveasfilename", str(path))
        app.export_list()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.errors[-1][0], "路径冲突")
        target = self.tmp / "list.csv"
        self.picker("asksaveasfilename", str(target))
        app.export_list()
        self.assertIn("A.TXT", target.read_text(encoding="utf-8-sig"))

    def test_deep_scan_views_and_tree(self):
        app, _ = self.open_bytes(gap_image())
        for kind, var in app.carve_types.items():
            var.set(kind == "png")
        app.deep_scan()
        self.wait()
        self.assertEqual(app.view, ("carve", None))
        self.assertIs(app.notebook.currentWidget(), app.files_tab)
        self.assertEqual(app.node_filter[app.tree.currentItem().data(0, Qt.ItemDataRole.UserRole)], ("carve", None))
        app.check_under(("carve", None), True)
        app.recover()
        self.wait()
        self.assertEqual(len(list((self.out / "深度扫描" / "PNG").glob("*.png"))), 1)

    def test_bar_table_tree_linkage(self):
        app, _ = self.open_bytes(gap_image())
        self.show()
        self.assertEqual([s.kind for s in app.segments], ["free", "part", "free", "part", "free"])
        self.click_bar(3)
        self.assertEqual((app.selected, app.current_part), (("part", 1), 1))
        self.assertEqual(app.part_table.currentRow(), 1)
        self.assertIn(("起始扇区", str(5 * MIB)), app.parameters())
        self.click_bar(2)
        self.assertEqual((app.selected, app.current_part), (("free", 1), 1))
        self.assertIn(("类型", "未分配空间"), app.parameters())
        self.click_node(("part", 0))
        self.wait()
        self.assertEqual((app.selected, app.current_part, app.map.selected), (("part", 0), 0, ("part", 0)))
        app.part_table.selectRow(1)
        self.assertEqual(app.selected, ("part", 1))
        self.assertEqual(app.current_part, 0)  # 单击表格只选中

    def test_sector_view(self):
        app, _ = self.open_bytes(exfat_bytes())
        app.show_sector(0)
        self.assertIn("EXFAT", app.sector_text.toPlainText())
        app.step_sector(1)
        self.assertEqual(app.lba.get(), "1")
        app.lba.set("999999999")
        app.read_sector()
        self.assertIn("无法读取扇区", app.status.get())

    def test_layout_small_window(self):
        app, _ = self.open_bytes(gap_image())
        for size in ((1280, 860), (1000, 700)):
            self.show(*size)
            self.assertEqual((app.width(), app.height()), size)
            for key, button in app.toolbar_buttons.items():
                self.assertTrue(button.isVisible(), key)
                right = button.mapTo(app, button.rect().topRight()).x()
                self.assertLess(right, size[0], key)
                self.assertGreaterEqual(button.width(), button.sizeHint().width(), key)

    def test_large_list_is_fast(self):
        app = self.make_app()
        item = model.Item
        app.items = [item(f"fs:{n}", f"f{n:07d}.bin", "/d", n, "BIN", "正常", "良好", None) for n in range(300_000)]
        self.show()
        app.notebook.select(app.files_tab)
        start = time.monotonic()
        app.refresh_list()
        app.check_all(True)
        app.files.scrollToBottom()
        QT.processEvents()
        app.grab()
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(app.model.rowCount(), 300_000)
        self.assertEqual(app.model.data(app.model.index(299_999, 1)), "f0299999.bin")
        self.assertIn("已勾选 300000 项", app.counter.get())
        self.assertEqual(len(FileModel.COLUMNS), app.model.columnCount())


class ReadOnlyTest(Base):
    def open_device(self, **options):
        backend = FakeBackend(exfat_in_mbr(), **options)
        app = self.make_app(backend)
        app.open_device("\\\\.\\PhysicalDrive7", "假磁盘")
        self.wait()
        return app, backend

    def test_device_has_no_write_functions(self):
        app, _ = self.open_device()
        self.assertTrue(app.is_device)
        self.assertFalse(self.writable())
        self.assertIn("磁盘只读", app.write_hint.get())
        for tool in (app.tool_new_table, app.tool_create, app.tool_delete, app.tool_type, app.tool_active,
                     app.tool_resize, app.tool_restore_table, app.tool_format, app.tool_backup, app.tool_restore,
                     app.tool_clone, app.tool_erase):
            tool()
        self.assertEqual(len(self.errors), 12)
        self.assertTrue(all("只读" in e[1] for e in self.errors))
        self.assertEqual((self.confirms, self.dialogs), ([], []))
        for label in ("删除分区…", "格式化分区…"):
            self.assertFalse(self.entries(app.menu_entries("part", 0))[label])
        self.assertTrue(self.entries(app.menu_entries("source"))["制作镜像…"])
        self.assertEqual(app.output_dir.get(), "")  # 打开磁盘后要求重新选输出目录

    def test_recover_to_source_disk_refused(self):
        app, _ = self.open_device(dest_disks=(7,))
        app.output_dir.set(str(self.out))
        self.recover("/A.TXT")
        self.assertFalse(self.out.exists())
        self.assertEqual(self.errors[-1][0], "操作失败")

    def test_device_preview_and_recover(self):
        app, _ = self.open_device()
        app.output_dir.set(str(self.out))
        app.files.selectRow(self.row("/A.TXT"))
        self.wait()
        self.assertEqual(app.preview_text.toPlainText(), "abc")
        self.recover("/A.TXT")
        self.assertEqual((self.out / "A.TXT").read_bytes(), b"abc")

    def test_make_image(self):
        app, backend = self.open_device()
        dest = self.tmp / "copy.img"
        dest.write_bytes(b"keep")
        self.picker("asksaveasfilename", str(dest))
        app.make_image()
        self.wait()
        self.assertEqual(dest.read_bytes(), b"keep")
        self.assertEqual(self.errors[-1][0], "文件已存在")
        dest = self.tmp / "new.img"
        self.picker("asksaveasfilename", str(dest))
        app.make_image()
        self.assertTrue(app.imaging)
        self.wait()
        self.assertEqual(dest.read_bytes(), backend.data)
        dest = self.tmp / "onsource.img"
        backend.dest_disks = {7}
        self.picker("asksaveasfilename", str(dest))
        app.make_image()
        self.wait()
        self.assertFalse(dest.exists())

    def test_virtual_disk_and_raid_are_read_only(self):
        app, path = self.open_bytes(vt.fixed_vhd(exfat_bytes()), "d.vhd")
        self.assertFalse(self.writable())
        self.assertIn("虚拟磁盘只读", app.write_hint.get())
        members = [self.tmp / "m0.img", self.tmp / "m1.img"]
        for member in members:
            member.write_bytes(exfat_bytes())
        dialog = RaidDialog(app, app.open_raid)
        self.picker("askopenfilenames", [str(m) for m in members])
        dialog.add()
        dialog.level.setCurrentText("RAID 1")
        dialog.stripe.setText("1")
        dialog.ok()
        self.wait()
        self.assertFalse(self.writable())
        self.assertIn("RAID 只读", app.write_hint.get())
        self.recover("/A.TXT")
        self.assertEqual((self.out / "A.TXT").read_bytes(), b"abc")
        self.picker("asksaveasfilename", str(members[0]))
        app.export_list()
        self.assertEqual(members[0].read_bytes(), exfat_bytes())

    def test_raid_wizard_is_modal_and_single(self):
        app = self.make_app()
        self.show()
        app.raid_wizard()
        first = app.raid_dialog
        self.assertEqual(first.windowModality(), Qt.WindowModality.WindowModal)
        self.assertIs(QT.activeModalWidget(), first)
        app.raid_wizard()
        self.assertIsNot(app.raid_dialog, first)
        self.assertFalse(first.isVisible())
        self.assertIs(QT.activeModalWidget(), app.raid_dialog)
        app.raid_dialog.close()

    def test_raid_bad_parameters(self):
        app = self.make_app()
        dialog = RaidDialog(app, app.open_raid)
        dialog.ok()
        self.assertEqual(self.errors[-1][0], "参数错误")
        self.assertFalse(app.open_raid([str(self.tmp / "none.img"), None, None], 5, 512))
        self.assertIsNone(app.source)

    def test_vhd_content_with_img_suffix(self):
        app, _ = self.open_bytes(vt.fixed_vhd(exfat_bytes()))
        self.assertFalse(self.writable())
        app.tool_erase()
        self.assertEqual(self.confirms, [])
        self.assertEqual(len(self.errors), 1)


class WriteToolTest(Base):
    SIZE = 8 * 1024 * 1024

    def setUp(self):
        super().setUp()
        self.open_bytes(bytes(self.SIZE))
        self.image = self.tmp / "disk.img"

    def table(self):
        with disk_tools.open_writer(self.image) as writer:
            return partition_edit.read_partition_table(writer)

    def backups(self):
        return sorted(self.out.glob("*.ptbk"), key=lambda p: p.stat().st_mtime_ns)

    def new_partition(self):
        self.form(scheme="mbr")
        self.run_tool(self.app.tool_new_table)
        self.form(start=2048, count=8192)
        self.run_tool(self.app.tool_create)
        self.assertEqual(self.errors, [])

    def test_edit_backs_up_first_and_restores(self):
        self.assertTrue(self.writable())
        self.new_partition()
        self.assertEqual([p.start_lba for p in self.app.partitions], [2048])
        before = self.image.read_bytes()
        count = len(self.backups())
        self.form()
        self.run_tool(self.app.tool_delete)
        self.assertEqual(self.table().partitions, ())
        self.assertEqual(len(self.backups()), count + 1)
        self.assertIn("备份到", self.confirms[-1][1])
        self.picker("askopenfilename", str(self.backups()[-1]))
        self.run_tool(self.app.tool_restore_table)
        self.assertEqual(self.image.read_bytes(), before)

    def test_cancel_changes_nothing(self):
        self.new_partition()
        before = self.image.read_bytes()
        self.answer = False
        self.form()
        for tool in (self.app.tool_delete, self.app.tool_erase, self.app.tool_format, self.app.tool_type,
                     self.app.tool_active):
            self.run_tool(tool)
        self.assertEqual(self.image.read_bytes(), before)
        self.app.ask_form = lambda *_a: None
        count = len(self.confirms)
        self.run_tool(self.app.tool_delete)
        self.assertEqual((len(self.confirms), self.image.read_bytes()), (count, before))

    def test_erase_needs_exact_phrase(self):
        self.new_partition()
        before = self.image.read_bytes()
        for phrase in (None, "", "erase image", "yes"):
            self.phrase = phrase
            self.run_tool(self.app.tool_erase)
            self.assertEqual(self.image.read_bytes(), before)
        count = len(self.backups())
        self.phrase = "ERASE IMAGE"
        self.run_tool(self.app.tool_erase)
        self.assertEqual(self.image.read_bytes(), bytes(self.SIZE))
        self.assertEqual(len(self.backups()), count + 1)

    def test_format_backup_restore_clone_never_overwrite(self):
        self.new_partition()
        self.form(fs="exfat", label="NEW")
        self.run_tool(self.app.tool_format)
        self.assertEqual([(p.type_name, p.volume_label) for p in self.app.partitions], [("exFAT", "NEW")])
        formatted = self.image.read_bytes()
        self.run_tool(self.app.tool_format)  # 非空分区：拒绝
        self.assertEqual((self.image.read_bytes(), len(self.errors)), (formatted, 1))

        backup = self.tmp / "p.partimg"
        self.form()
        self.picker("asksaveasfilename", str(backup))
        self.run_tool(self.app.tool_backup)
        self.assertEqual(backup.read_bytes(), formatted[2048 * SECTOR:10240 * SECTOR])
        self.run_tool(self.app.tool_backup)
        self.assertIn("不覆盖", self.errors[-1][1])
        self.picker("askopenfilename", str(backup))
        self.run_tool(self.app.tool_restore)
        self.assertEqual(self.image.read_bytes(), formatted)

        copy = self.tmp / "copy.img"
        self.picker("asksaveasfilename", str(copy))
        self.run_tool(self.app.tool_clone)
        self.assertEqual(copy.read_bytes(), formatted)
        self.picker("asksaveasfilename", str(self.image))
        count = len(self.errors)
        self.run_tool(self.app.tool_clone)
        self.assertEqual((len(self.errors), self.image.read_bytes()), (count + 1, formatted))

    def test_menu_action_runs_tool(self):
        """菜单动作的 checked 参数不能漏进业务方法。"""
        asked = []
        self.app.ask_form = lambda title, _f: asked.append(title)
        next(a for a in self.app.write_actions if a.text() == "新建分区表…").trigger()
        self.assertEqual(asked, ["新建分区表"])
        self.app.file_menu.actions()[1].trigger()  # 设置输出目录
        self.assertEqual(self.dialogs, ["askdirectory"])

    def test_busy_and_writing_block_conflicts(self):
        app = self.app
        before = app.image
        finish = self.occupy(writing=True, imaging=True)
        self.assertFalse(self.writable())
        for key in ("open_image", "open_disk", "recover", "scan", "analyze", "make_image", "output"):
            self.assertFalse(app.toolbar_buttons[key].isEnabled(), key)
        app.tool_erase()
        app.pick_image()
        app.pick_output()
        app.export_list()
        app.make_image()
        app.recover()
        app.raid_wizard()
        other = self.tmp / "other.img"
        other.write_bytes(exfat_bytes())
        app.open_image(str(other))
        self.assertEqual((self.confirms, self.dialogs, app.image, app.raid_dialog), ([], [], before, None))
        app.read_sector()
        self.assertIn("暂不能查看扇区", app.status.get())
        self.assertFalse(app.close())  # 写入中拒绝关闭
        self.assertFalse(app.closing)
        self.assertEqual(self.infos[-1][0], "正在写入")
        finish()
        self.assertFalse(app.writing)
        self.assertTrue(self.writable())

    def test_changed_source_is_not_written(self):
        """确认期间数据源换掉时，写操作不执行。"""
        before = self.image.read_bytes()
        other = self.tmp / "other.img"
        other.write_bytes(bytes(SECTOR * 4096))

        def swap(*_a, **_k):
            self.app.open_image(str(other))
            self.wait()
            return True

        self.patch(prompts.messagebox, "askokcancel", swap)
        self.form(scheme="mbr")
        self.run_tool(self.app.tool_new_table)
        self.assertEqual(self.image.read_bytes(), before)
        self.assertEqual(other.read_bytes(), bytes(SECTOR * 4096))


class TaskTest(Base):
    def test_stop_cancels(self):
        app = self.make_app()
        app.run("占位任务", lambda _r: app.cancel.wait(10), lambda _v: None, cancellable=True)
        self.assertTrue(app.stop_button.isEnabled())
        app.stop()
        self.wait()
        self.assertFalse(app.stop_button.isEnabled())

    def test_worker_errors_and_progress(self):
        app = self.make_app()
        seen = []

        def work(report):
            report(1, 2, "一半")
            raise rawdisk.PrivilegeError("没权限")

        app.run("占位任务", work, seen.append)
        self.wait()
        self.assertEqual(seen, [])
        self.assertIn("管理员身份", self.errors[-1][1])
        app.run("占位任务", lambda _r: 1, lambda _v: 1 / 0)
        self.wait()
        self.assertIn("division", self.errors[-1][1])

    def test_close_cancels_waits_and_closes_source(self):
        app, _ = self.open_bytes(exfat_bytes())
        source, finished = app.source, []
        app.run("占位任务", lambda _r: (app.cancel.wait(10), time.sleep(0.2), finished.append(1)),
                lambda _v: finished.append("done"), cancellable=True)
        self.assertTrue(app.close())
        self.assertEqual(finished, [1])
        self.assertTrue(source.closed)
        QT.processEvents()
        self.assertEqual(finished, [1])  # 关闭后不再回调界面

    def test_no_preview_while_busy(self):
        app, _ = self.open_bytes(exfat_bytes())
        finish = self.occupy()
        app.files.selectRow(0)
        self.assertEqual(app.preview_view.text(), "任务进行中，暂不预览")
        finish()


class DiskListTest(Base):
    def test_lists_without_reading_then_left_click_opens(self):
        backend = FakeBackend(exfat_in_mbr())
        app = self.make_app(backend, auto_list=True)
        self.wait()
        self.show()
        self.assertTrue(any("假 U 盘" in t for t in self.texts()))
        self.assertEqual((backend.opened, app.source), ([], None))
        disk = next(v for v in app.node_filter.values() if v[0] == "disk")
        self.click_node(disk, Qt.MouseButton.RightButton)
        self.assertEqual(list(self.entries(self.menus[-1])), ["打开（只读）", "刷新磁盘列表"])
        self.assertEqual(backend.opened, [])
        self.click_node(disk)
        self.wait()
        self.assertEqual(backend.opened, ["\\\\.\\PhysicalDrive7"])
        self.assertTrue(app.is_device)
        self.assertIn("假 U 盘", app.node_item(("source", None)).text(0))
        self.assertIn("型号:假 U 盘", app.disk_info.text())
        self.assertEqual(self.errors, [])

    def test_no_permission_then_refresh(self):
        backend = FakeBackend(exfat_bytes(), admin=False)
        app = self.make_app(backend, auto_list=True)
        self.wait()
        self.assertEqual(app.disk_state, "error")
        self.assertTrue(any("管理员" in t for t in self.texts()))
        self.assertEqual((self.errors, backend.opened), ([], []))
        backend.admin = True
        app.refresh_disks()
        self.wait()
        self.assertTrue(any("假 U 盘" in t for t in self.texts()))

    def test_arrows_and_device_dialog(self):
        backend = FakeBackend(exfat_in_mbr())
        app = self.make_app(backend)
        self.open_bytes(exfat_bytes())
        path = app.image
        app.pick_device()
        self.wait()
        self.assertIsInstance(app.device_dialog, DeviceDialog)
        self.assertEqual(backend.opened, [])
        app.device_dialog.table.selectRow(0)
        app.device_dialog.choose()
        self.wait()
        self.assertTrue(app.is_device)
        app.arrow_buttons[1].click()
        self.wait()
        self.assertEqual(app.image, path)


class SelectionTest(Base):
    def current_value(self):
        item = self.app.tree.currentItem()
        return self.app.node_filter[item.data(0, Qt.ItemDataRole.UserRole)]

    def test_highlight_restored_after_busy_clicks(self):
        app, _ = self.open_bytes(gap_image())
        self.show()
        finish = self.occupy()
        self.click_node(("part", 1))
        app.part_table.selectRow(1)
        self.assertEqual(app.selected, ("part", 0))
        self.assertEqual(self.current_value(), ("part", 1))
        finish()
        self.assertEqual(self.current_value(), ("part", 0))
        self.assertEqual(app.part_table.currentRow(), 0)
        self.assertEqual((app.selected, app.current_part), (("part", 0), 0))

    def test_tree_right_click_updates_selected(self):
        app, _ = self.open_bytes(ntfs_in_gpt())
        app.carved = [model.Item("carve:0", "a.png", "/深度扫描/PNG", 1, "PNG", "扫描发现", "待验证", None)]
        app.rebuild_tree(keep_dirs=True)
        self.show()
        for value, expected in ((("part", 0), ("part", 0)), (("source", None), None),
                                (("dir", "/文档"), ("part", 0)), (("carve", None), None)):
            app.node_item(("part", 0)).setExpanded(True)
            self.click_node(value, Qt.MouseButton.RightButton)
            self.assertEqual((app.selected, app.map.selected), (expected, expected), value)
            self.assertEqual(app.part_table.currentRow(), -1 if expected is None else 0, value)
            self.assertEqual(app.target_lba() is None, expected is None, value)
            self.assertEqual(self.current_value(), value)

    def test_tree_width_and_partition_names(self):
        app, _ = self.open_bytes(gap_image())
        unnamed = volumes.Part("NTFS", 0, 1 << 20, 0, 2048, "分区表")
        app.partitions[1] = unnamed
        app.rebuild_tree(keep_dirs=True)
        app.fill_part_table()
        app.draw_map()
        self.assertTrue(app.node_item(("part", 1)).text(0).startswith("分区(1)"))
        self.assertEqual(app.part_table.item(1, 0).text(), "分区(1)")
        self.assertIn("分区(1)", [c[2][0] for c in app.map.cells])
        app.image_title = "一个名字相当长的示例镜像文件-备份副本.img"
        app.rebuild_tree(keep_dirs=True)
        for size in ((1280, 860), (1000, 700)):
            self.show(*size)
            self.assertFalse(app.tree.horizontalScrollBar().isVisible(), size)


class MenuAndDropTest(Base):
    def test_right_click_unselected_file_previews_after_menu(self):
        backend = FakeBackend(exfat_in_mbr())
        app = self.make_app(backend)
        app.open_device("\\\\.\\PhysicalDrive7", "假磁盘")
        self.wait()
        self.show()
        app.notebook.select(app.files_tab)
        QT.processEvents()
        seen = []

        def popup(entries, _position):
            seen.append((app.busy, app.preview_text.toPlainText(), self.entries(entries)["恢复选中文件…"]))

        app.popup = popup
        point = app.files.visualRect(app.model.index(0, 1)).center()
        QTest.mouseClick(app.files.viewport(), Qt.MouseButton.RightButton, Qt.KeyboardModifier.NoModifier, point)
        self.assertEqual((app.files.selected_rows(), app.busy), ([0], False))  # 按下右键不读盘
        app.files.clearSelection()
        app._files_menu(0, QPoint())  # 菜单路径自己选中未选中的行
        self.assertEqual(seen, [(False, "", True)])
        self.wait()
        self.assertEqual(app.preview_text.toPlainText(), "abc")

    def test_context_menus(self):
        app, path = self.open_bytes(gap_image())
        self.show()
        before = path.read_bytes()
        self.click_bar(3, Qt.MouseButton.RightButton)
        self.assertTrue(self.entries(self.menus[-1])["删除分区…"])
        self.assertEqual((app.selected, app.current_part), (("part", 1), 0))
        forms = []
        app.ask_form = lambda title, fields: forms.append(fields) or {f[0]: str(f[2]) for f in fields}
        self.answer = False
        next(e for e in self.menus[-1] if e and e[0] == "删除分区…")[1]()
        self.assertTrue(forms[-1][0][2].startswith("2:"))  # 默认就是右键的分区，仍须确认
        self.assertIn("分区 2", self.confirms[-1][1])
        self.assertEqual(path.read_bytes(), before)

        self.click_bar(0, Qt.MouseButton.RightButton)
        self.assertEqual(list(self.entries(self.menus[-1])), ["新建分区…", "扇区查看", "分区参数"])

        app.notebook.select(app.files_tab)
        app._files_menu(0, QPoint())
        self.assertTrue(self.entries(self.menus[-1])["恢复选中文件…"])
        menu = app.build_menu(self.menus[-1])
        next(a for a in menu.actions() if a.text() == "恢复选中文件…").trigger()
        self.wait()
        self.assertEqual((self.out / "A.TXT").read_bytes(), b"abc")
        self.assertEqual(app.checked, set())

    def test_stale_and_busy_files_menu(self):
        app, _ = self.open_bytes(gap_image())
        app.files.selectRow(0)
        entry = {e[0]: e[1] for e in app.menu_entries("files") if e}
        app.refresh_list()
        entry["勾选选中项"]()
        app.set_checked(999, True)
        self.assertEqual(app.checked, set())
        finish = self.occupy()
        app._files_menu(0, QPoint())
        self.assertEqual(self.menus, [])
        finish()

    def drop(self, path):
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path))])
        enter = QDragEnterEvent(QPoint(5, 5), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton,
                                Qt.KeyboardModifier.NoModifier)
        self.app.dragEnterEvent(enter)
        event = QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.NoModifier)
        self.app.dropEvent(event)
        QT.processEvents()

    def test_drag_and_drop(self):
        app = self.make_app()
        path = self.tmp / "中文 镜像.img"
        path.write_bytes(bytes(et.build_image()))
        finish = self.occupy()
        self.drop(path)
        finish()
        self.assertIsNone(app.source)
        self.drop(path)
        self.wait()
        self.assertEqual([p.type_name for p in app.partitions], ["ext4"])
        self.assertEqual(Path(app.image), path)

    def test_form_dialog_values(self):
        app = self.make_app()
        dialog = FormDialog(app, "t", [("a", "甲", " 1 ", None, False), ("b", "乙", "y", ("x", "y"), True),
                                       ("c", "丙", "自定义", ("p",), False)])
        self.assertEqual(dialog.values(), {"a": "1", "b": "y", "c": "自定义"})


class DedupDialogTest(Base):
    def make_folder(self):
        folder = self.tmp / "dups"
        (folder / "sub").mkdir(parents=True)
        for name in ("a.bin", "sub/copy.bin", "copy2.bin"):
            (folder / name).write_bytes(b"same" * 100)
        return folder

    def open_dialog(self):
        self.app.find_duplicates()
        self.addCleanup(self.app.dedup_dialog.hide)  # 模态框留着会挡住后续用例的拖放
        return self.app.dedup_dialog

    def scanned(self):
        folder = self.make_folder()
        app = self.make_app()
        app.output_dir.set(str(folder))
        dialog = self.open_dialog()
        dialog.scan()
        self.wait()
        return app, dialog, folder

    @staticmethod
    def marks(dialog):
        top = dialog.tree.topLevelItem(0)
        return [(top.child(i).text(0).replace("\\", "/"), top.child(i).checkState(0) == Qt.CheckState.Checked)
                for i in range(top.childCount())]

    def test_menu_toolbar_and_default_folder(self):
        app = self.make_app()
        self.assertTrue(app.toolbar_buttons["dedup"].isEnabled())
        self.assertEqual(app.toolbar_buttons["dedup"].text(), "查找重复文件")
        dialog = self.open_dialog()
        self.assertIsInstance(dialog, DedupDialog)
        self.assertEqual(dialog.folder.text(), "")  # 输出目录还不存在
        self.assertEqual(dialog.windowModality(), Qt.WindowModality.WindowModal)
        self.out.mkdir()
        self.assertEqual(self.open_dialog().folder.text(), str(self.out))

    def test_scan_choose_keep_and_move(self):
        app, dialog, folder = self.scanned()
        self.assertEqual(self.marks(dialog), [("a.bin", False), ("copy2.bin", True), ("sub/copy.bin", True)])
        self.assertIn("可释放 800 B", dialog.summary.text())
        top = dialog.tree.topLevelItem(0)
        top.child(0).setCheckState(0, Qt.CheckState.Checked)  # 不能全部移走
        self.assertEqual(self.marks(dialog)[0], ("a.bin", False))
        self.assertIn("至少保留一个", dialog.summary.text())
        dialog.tree.setCurrentItem(top.child(2))
        dialog.keep_selected()
        self.assertEqual([m for _n, m in self.marks(dialog)], [True, True, False])
        self.answer = False
        dialog.move()
        self.assertFalse((folder / "重复文件").exists())
        self.assertIn("2 个文件", self.confirms[-1][1])
        self.answer = True
        dialog.move()
        self.wait()
        self.assertTrue((folder / "sub" / "copy.bin").exists())
        self.assertTrue((folder / "重复文件" / "a.bin").exists())
        self.assertTrue((folder / "重复文件" / "copy2.bin").exists())
        self.assertIn("已移动 2 个", self.infos[-1][1])
        self.assertEqual((dialog.tree.topLevelItemCount(), self.errors), (0, []))

    def test_unsafe_folders_refused(self):
        app = self.make_app()
        dialog = self.open_dialog()
        for folder in (self.tmp.anchor, os.path.expanduser("~")):
            dialog.folder.setText(folder)
            dialog.scan()
            self.assertFalse(app.busy)
            self.assertEqual(self.errors[-1][0], "不能使用该文件夹")

    def test_folder_on_source_disk_refused(self):
        folder = self.make_folder()
        app = self.make_app(FakeBackend(exfat_in_mbr(), dest_disks=(7,)))
        app.open_device("\\\\.\\PhysicalDrive7", "假磁盘")
        self.wait()
        dialog = self.open_dialog()
        dialog.folder.setText(str(folder))
        dialog.scan()
        self.wait()
        self.assertIsNone(dialog.result_data)
        self.assertEqual(self.errors[-1][0], "不能使用该文件夹")

    def test_removable_warning(self):
        folder = self.make_folder()
        app = self.make_app()
        dialog = self.open_dialog()
        dialog.is_removable = lambda _p: True
        dialog.folder.setText(str(folder))
        self.answer = False
        dialog.scan()
        self.assertFalse(app.busy)
        self.assertIn("覆盖尚未恢复", self.confirms[-1][1])
        self.answer = True
        dialog.scan()
        self.wait()
        dialog.move()
        self.assertIn("覆盖尚未恢复", self.confirms[-1][1])
        self.wait()

    def test_busy_is_exclusive_and_stoppable(self):
        app, dialog, folder = self.scanned()
        finish = self.occupy()
        dialog.refresh_state()
        self.assertFalse(dialog.scan_button.isEnabled())
        self.assertFalse(dialog.move_button.isEnabled())
        dialog.move()
        self.assertEqual(self.confirms, [])
        dialog.reject()  # 忙碌时只停止，不关闭
        self.assertTrue(app.cancel.is_set())
        self.assertTrue(dialog.isVisible())
        finish()
        previous = dialog
        finish = self.occupy()
        app.find_duplicates()
        self.assertIs(app.dedup_dialog, previous)
        finish()


class DedupRegressionTest(DedupDialogTest.__base__):
    make_folder = DedupDialogTest.make_folder
    open_dialog = DedupDialogTest.open_dialog
    scanned = DedupDialogTest.scanned
    marks = staticmethod(DedupDialogTest.marks)

    def test_invalid_timestamps_still_keep_one(self):
        app, dialog, folder = self.scanned()
        result = dialog.result_data
        group = result.groups[0]
        for entry, mtime in zip(list(group.files), (-10**18, 10**30, 10**21)):
            group.files[group.files.index(entry)] = dataclasses.replace(entry, mtime_ns=mtime)
        dialog._scanned(result)
        top = dialog.tree.topLevelItem(0)
        self.assertEqual([top.child(i).text(2) for i in range(3)], ["时间无效"] * 3)
        self.assertFalse(dialog.tree.signalsBlocked())
        top.child(0).setCheckState(0, Qt.CheckState.Checked)
        self.assertEqual(self.marks(dialog)[0][1], False)
        self.assertEqual(len(dialog.selections()[0][2]), 2)

    def test_fill_failure_leaves_nothing_selectable(self):
        app, dialog, folder = self.scanned()
        result = dialog.result_data
        real, calls = model.fmt_size, []

        def broken(size):
            calls.append(size)
            if len(calls) > 2:
                raise RuntimeError("填到一半出错")
            return real(size)

        self.patch(model, "fmt_size", broken)
        with self.assertRaises(RuntimeError):
            dialog._scanned(result)
        self.assertEqual((dialog.result_data, dialog.tree.topLevelItemCount()), (None, 0))
        self.assertFalse(dialog.tree.signalsBlocked())
        dialog.refresh_state()
        self.assertFalse(dialog.move_button.isEnabled())
        dialog.move()
        self.assertEqual(self.confirms, [])
        calls.clear()
        dialog.scan()  # 经后台任务走一遍：错误照常上报
        self.wait()
        self.assertIn("填到一半出错", self.errors[-1][1])
        self.assertIsNone(dialog.result_data)

    def check_all_in(self, dialog, index):
        """绕过 itemChanged，制造整组全勾。"""
        dialog.tree.blockSignals(True)
        top = dialog.tree.topLevelItem(index)
        for i in range(top.childCount()):
            top.child(i).setCheckState(0, Qt.CheckState.Checked)
        dialog.tree.blockSignals(False)

    def test_fully_checked_group_is_skipped(self):
        app, dialog, folder = self.scanned()
        self.check_all_in(dialog, 0)
        self.assertEqual((dialog.selections(), dialog.selected_count()), ([], (0, 0)))
        dialog.move()
        self.assertIn("至少保留一个", self.infos[-1][1])
        self.assertEqual(self.confirms, [])
        self.assertFalse((folder / "重复文件").exists())
        (folder / "x1").write_bytes(b"other")
        (folder / "x2").write_bytes(b"other")
        dialog.scan()
        self.wait()
        large = next(i for i in range(2) if dialog.tree.topLevelItem(i).childCount() == 3)
        self.check_all_in(dialog, large)
        dialog.move()
        self.wait()
        self.assertIn(f"第 {large + 1} 组全部勾选", self.confirms[-1][1])
        self.assertTrue((folder / "a.bin").exists() and (folder / "copy2.bin").exists())
        self.assertTrue((folder / "重复文件" / "x2").exists())


class FolderDialogTest(Base):
    def make(self, start=None, app=None):
        app = app or self.make_app()
        dialog = FolderDialog(app, app, initialdir=str(start or self.tmp))
        self.addCleanup(dialog.deleteLater)
        return app, dialog

    def test_buttons_path_and_menu(self):
        _app, dialog = self.make()
        self.assertEqual((dialog.new_button.text(), dialog.rename_button.text()), ("新建文件夹", "重命名"))
        self.assertEqual((dialog.ok_button.text(), dialog.cancel_button.text()), ("选择此文件夹", "取消"))
        self.assertEqual(Path(dialog.path_edit.text()), self.tmp)
        self.assertEqual([a.text() for a in dialog.build_menu().actions()], ["新建文件夹", "重命名 (F2)"])

    def test_create_and_rename_without_confirm(self):
        _app, dialog = self.make()
        self.phrase = "新目录"
        dialog.new_folder()
        self.assertEqual(Path(dialog.selected_path()), self.tmp / "新目录")
        (self.tmp / "新目录" / "x").write_bytes(b"1")  # 本次新建的：有内容也直接改
        self.phrase = "改过名"
        QTest.keyClick(dialog.tree, Qt.Key.Key_F2)
        self.assertEqual(Path(dialog.path_edit.text()), self.tmp / "改过名")
        self.assertTrue((self.tmp / "改过名" / "x").exists())
        (self.tmp / "empty").mkdir()
        dialog.navigate(str(self.tmp / "empty"))
        self.phrase = "empty2"
        dialog.rename_folder()
        self.assertTrue((self.tmp / "empty2").is_dir())
        self.assertEqual((self.confirms, self.errors), ([], []))

    def test_existing_folder_needs_confirm_and_output_follows(self):
        (self.tmp / "old" / "inner").mkdir(parents=True)
        app, dialog = self.make(self.tmp / "old")
        app.output_dir.set(str(self.tmp / "old" / "inner"))
        self.phrase, self.answer = "new", False
        dialog.rename_folder()
        self.assertTrue((self.tmp / "old").is_dir())
        self.assertEqual(len(self.confirms), 1)
        self.answer = True
        dialog.rename_folder()
        self.assertTrue((self.tmp / "new" / "inner").is_dir())
        self.assertEqual(Path(app.output_dir.get()), self.tmp / "new" / "inner")

    def test_bad_and_duplicate_names(self):
        (self.tmp / "taken").mkdir()
        (self.tmp / "me").mkdir()
        _app, dialog = self.make()
        for name in ("", "  ", "a/b", "a:b", "..", "end.", "CON", "com1.txt", "TAKEN"):
            self.phrase = name
            count = len(self.errors)
            dialog.new_folder()
            self.assertEqual(len(self.errors), count + 1, name)
        dialog.navigate(str(self.tmp / "me"))
        self.phrase = "Taken"
        dialog.rename_folder()
        self.assertIn("已存在同名", self.errors[-1][1])
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["me", "taken"])
        self.assertTrue(name_problem("a*"))
        self.assertEqual(name_problem("正常 名称.v2"), "")

    def test_roots_and_system_folders_refused(self):
        _app, dialog = self.make()
        self.phrase = "x"
        for path in (self.tmp.anchor, os.path.expanduser("~"), os.environ.get("SystemRoot", "/usr")):
            if not os.path.isdir(path):
                continue
            dialog.navigate(path)
            count = len(self.errors)
            dialog.rename_folder()
            self.assertEqual(len(self.errors), count + 1, path)
            self.assertIn("不能重命名", self.errors[-1][1])
        self.assertEqual(self.confirms, [])

    def test_source_disk_refused(self):
        (self.tmp / "d").mkdir()
        app = self.make_app(FakeBackend(exfat_in_mbr(), dest_disks=(7,)))
        app.open_device("\\\\.\\PhysicalDrive7", "假磁盘")
        self.wait()
        _app, dialog = self.make(self.tmp / "d", app)
        self.phrase = "n"
        dialog.new_folder()
        dialog.rename_folder()
        self.assertEqual(len(self.errors), 2)
        self.assertTrue(all("源盘" in e[1] for e in self.errors))
        self.assertEqual([p.name for p in (self.tmp / "d").iterdir()], [])
        self.assertTrue((self.tmp / "d").is_dir())

    def test_pick_output_uses_this_dialog(self):
        app = self.make_app(output=False)
        self.out.mkdir()
        shown = []
        self.patch(FolderDialog, "exec", lambda d: shown.append(d) or d.navigate(str(self.out)))
        self.patch(prompts.filedialog, "askdirectory", prompts._askdirectory)
        app.pick_output()
        self.assertIsInstance(shown[0], FolderDialog)
        self.assertEqual(Path(app.output_dir.get()), self.out)
