"""工具栏、分区条、树、右键菜单、自动列盘、分区参数与缩放布局。

只用合成镜像和内存假后端；真实 Win32 后端被封死，一旦触碰即失败。
"""

import unittest

from ui_base import QT, Base  # 须最先导入：没有 PySide6 时整体跳过

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QFont
from PySide6.QtTest import QTest

import test_disk_recovery as core
import test_ext4 as et
import test_ntfs as nt
import test_vdisk as vt
from support import MIB, SECTOR, FakeBackend, exfat_bytes, exfat_in_mbr, gap_image, ntfs_in_gpt

from diskrecovery.app import model
from diskrecovery.app.layout import SELECT_COLOR, chs
from diskrecovery.engine import fsinfo, rawdisk, volumes

WRITE_KEYS = ("new_part", "delete_part", "format", "backup")
DISK = "\\\\.\\PhysicalDrive7"


class Helpers(Base):
    def open_gap(self):
        app, path = self.open_bytes(gap_image())
        self.assertEqual(self.errors, [])
        return app, path

    def states(self):
        return {k: b.isEnabled() for k, b in self.app.toolbar_buttons.items()}

    def disk_value(self):
        return next(v for v in self.app.node_filter.values() if v[0] == "disk")


class ToolbarTest(Helpers):
    def test_no_source(self):
        app = self.make_app()
        states = self.states()
        for key in ("open_image", "open_disk", "make_image", "output"):
            self.assertTrue(states[key], key)
        for key in (*WRITE_KEYS, "recover", "scan", "analyze", "stop"):
            self.assertFalse(states[key], key)
        self.assertIn("原始磁盘镜像", app.tooltip_text("format"))
        self.assertIn("原始镜像", app.write_hint.get())

    def test_raw_image_enables_writes(self):
        app, _ = self.open_gap()
        states = self.states()
        for key in (*WRITE_KEYS, "recover", "scan", "analyze", "make_image"):
            self.assertTrue(states[key], key)
        self.assertFalse(states["stop"])
        self.assertTrue(app.writable)
        self.assertEqual(app.write_reason, ("", ""))
        self.assertIn("可写", app.write_hint.get())

    def test_busy_disables_and_stop_enables(self):
        app, _ = self.open_gap()
        app.run("占位任务", lambda _r: app.cancel.wait(10), lambda _v: None, cancellable=True)
        seen = self.states()
        app.stop()
        self.wait()
        self.assertTrue(seen["stop"])
        for key in (*WRITE_KEYS, "open_image", "recover", "scan", "make_image"):
            self.assertFalse(seen[key], key)
        self.assertTrue(self.states()["format"])

    def check_read_only(self, reason):
        states = self.states()
        for key in WRITE_KEYS:
            self.assertFalse(states[key], key)
            self.assertTrue(self.app.tooltip_text(key), key)
        self.assertTrue(states["scan"])
        self.assertIn(reason, self.app.write_hint.get())

    def test_device_is_read_only(self):
        app = self.make_app(FakeBackend(exfat_in_mbr()))
        app.open_device(DISK, "假磁盘")
        self.wait()
        self.check_read_only("磁盘只读")

    def test_virtual_disk_and_raid_are_read_only(self):
        app = self.make_app()
        path = self.tmp / "d.vhd"
        path.write_bytes(vt.fixed_vhd(exfat_bytes()))
        app.open_image(str(path))
        self.wait()
        self.check_read_only("虚拟磁盘只读")
        for i in range(2):
            (self.tmp / f"m{i}.img").write_bytes(exfat_bytes())
        self.assertTrue(app.open_raid([str(self.tmp / "m0.img"), str(self.tmp / "m1.img")], 1, 512))
        self.wait()
        self.check_read_only("RAID 只读")


class PartitionBarTest(Helpers):
    def test_bar_shows_free_space_and_links_tree(self):
        app, _ = self.open_gap()
        self.show()
        self.assertEqual([s.kind for s in app.segments], ["free", "part", "free", "part", "free"])
        texts = [" ".join(cell[2]) for cell in app.map.cells]
        self.assertEqual(sum("未分配" in t for t in texts), 3)
        self.assertTrue(any("exFAT" in t and "VOL" in t for t in texts))

        self.click_bar(3)  # 第二个分区
        self.assertEqual((app.selected, app.current_part), (("part", 1), 1))
        self.assertEqual(self.current_value(), ("part", 1))
        self.assertIn(("起始扇区", str(5 * MIB)), app.parameters())
        self.assertEqual(app.part_table.currentRow(), 1)

        self.click_bar(2)  # 中部未分配
        self.assertEqual(app.selected, ("free", 1))
        self.assertEqual(self.current_value(), ("free", 1))
        self.assertIn(("类型", "未分配空间"), app.parameters())
        self.assertEqual(app.current_part, 1)  # 不触发读取

        self.click_node(("part", 0))  # 树 → 分区条
        self.wait()
        self.assertEqual((app.selected, app.current_part), (("part", 0), 0))
        self.assertEqual(app.map.selected, ("part", 0))
        self.assertEqual(SELECT_COLOR, "#ff1f7a")

    def current_value(self):
        item = self.app.tree.currentItem()
        return self.app.node_filter[item.data(0, Qt.ItemDataRole.UserRole)]

    def test_deep_scan_keeps_carve_view_after_tree_sync(self):
        app, _ = self.open_gap()
        for kind, var in app.carve_types.items():
            var.set(kind == "png")
        app.deep_scan()
        self.wait()
        self.assertEqual(app.view, ("carve", None))
        self.assertEqual(self.current_value(), ("carve", None))


class ContextMenuTest(Helpers):
    WRITE_ITEMS = ("删除分区…", "修改分区类型…", "设为活动分区…", "调整分区大小…", "格式化分区…",
                   "备份分区…", "还原分区…")

    def test_bar_tree_and_file_menus(self):
        app, _ = self.open_gap()
        self.show()
        self.click_bar(3, Qt.MouseButton.RightButton)
        items = self.entries(self.menus[-1])
        for label in (*self.WRITE_ITEMS, "浏览文件", "扇区查看", "分区参数"):
            self.assertTrue(items[label], label)
        self.assertEqual(app.selected, ("part", 1))
        self.assertEqual(app.current_part, 0)  # 右键只选中

        self.click_bar(0, Qt.MouseButton.RightButton)
        self.assertEqual(list(self.entries(self.menus[-1])), ["新建分区…", "扇区查看", "分区参数"])

        self.click_node(("part", 1), Qt.MouseButton.RightButton)
        self.assertIn("格式化分区…", self.entries(self.menus[-1]))
        self.assertEqual(app.current_part, 0)

        app.notebook.setCurrentWidget(app.files_tab)
        app._files_menu(0, QPoint())
        items = self.entries(self.menus[-1])
        for label in ("恢复选中文件…", "恢复已勾选文件…", "勾选选中项", "导出文件清单 (CSV)…"):
            self.assertTrue(items[label], label)
        menu = app.build_menu(self.menus[-1])
        self.assertTrue(menu.actions()[0].isEnabled())
        next(e for e in self.menus[-1] if e and e[0] == "恢复选中文件…")[1]()
        self.wait()
        self.assertEqual((self.out / "A.TXT").read_bytes(), b"abc")
        self.assertEqual(app.checked, set())  # 不改变勾选状态

    def test_menu_preselects_partition_and_keeps_confirmation(self):
        app, path = self.open_gap()
        before = path.read_bytes()
        app.select_target("part", 1)
        forms, confirms = [], []
        app.ask_form = lambda title, fields: forms.append(fields) or {f[0]: str(f[2]) for f in fields}
        app.confirm = lambda title, text: confirms.append(text) and False
        entry = {e[0]: e[1] for e in app.menu_entries("part", 1) if e}
        entry["删除分区…"]()
        self.assertTrue(forms[-1][0][2].startswith("2:"))  # 默认就是右键的那个分区
        self.assertIn("分区 2", confirms[-1])
        entry["格式化分区…"]()
        self.assertTrue(forms[-1][0][2].startswith("2:"))
        app.select_target("free", 1)  # 中部空闲区
        app.tool_create()
        defaults = {f[0]: f[2] for f in forms[-1]}
        gap = next(s for s in app.segments if (s.kind, s.index) == ("free", 1))
        self.assertGreaterEqual(defaults["start"] * SECTOR, gap.offset)
        self.assertLessEqual((defaults["start"] + defaults["count"]) * SECTOR, gap.offset + gap.size)
        self.assertEqual(path.read_bytes(), before)  # 全部在确认处取消

    def test_non_table_partition_has_no_table_edits(self):
        app, _ = self.open_bytes(exfat_bytes())  # 整卷
        items = self.entries(app.menu_entries("part", 0))
        self.assertFalse(items["删除分区…"])
        self.assertTrue(items["格式化分区…"])

    def test_device_menus_are_read_only(self):
        app = self.make_app(FakeBackend(exfat_in_mbr()))
        app.open_device(DISK, "假磁盘")
        self.wait()
        items = self.entries(app.menu_entries("part", 0))
        for label in self.WRITE_ITEMS:
            self.assertFalse(items[label], label)
        self.assertTrue(items["浏览文件"])
        source = self.entries(app.menu_entries("source"))
        for label in ("新建分区表…", "安全擦除镜像…", "克隆镜像…"):
            self.assertFalse(source[label], label)
        self.assertTrue(source["制作镜像…"])
        menu = app.build_menu(app.menu_entries("part", 0))
        labels = {a.text(): a.isEnabled() for a in menu.actions() if not a.isSeparator()}
        self.assertFalse(labels["格式化分区…"])


class DiskListTest(Helpers):
    def listed(self, backend):
        app = self.make_app(backend, auto_list=True)
        self.wait()
        return app

    def test_default_does_not_list(self):
        app = self.make_app()
        self.assertEqual((app.disk_state, app.disks, app.tree.topLevelItemCount()), ("idle", [], 0))

    def test_lists_without_reading_then_opens_on_click(self):
        backend = FakeBackend(exfat_in_mbr())
        app = self.listed(backend)
        self.show()
        self.assertTrue(any("假 U 盘" in t for t in self.texts()))
        self.assertEqual(backend.opened, [])  # 只列设备信息
        self.assertIsNone(app.source)
        self.click_node(self.disk_value())
        self.wait()
        self.assertEqual(backend.opened, [DISK])
        self.assertTrue(app.is_device)
        self.assertTrue(any(t.startswith("VOL") for t in self.texts()))
        self.assertIn("假 U 盘", app.node_item(("source", None)).text(0))  # 分区挂在该盘节点下
        self.assertEqual(self.errors, [])

    def test_right_click_disk_does_not_read(self):
        backend = FakeBackend(exfat_in_mbr())
        app = self.listed(backend)
        self.show()
        disk = self.disk_value()
        self.click_node(disk, Qt.MouseButton.RightButton)
        self.assertEqual(list(self.entries(self.menus[-1])), ["打开（只读）", "刷新磁盘列表"])
        self.assertEqual(backend.opened, [])
        self.click_node(disk)  # 右键之后左键仍能打开
        self.wait()
        self.assertEqual(backend.opened, [DISK])

    def test_no_permission_then_refresh(self):
        backend = FakeBackend(exfat_bytes(), admin=False)
        app = self.listed(backend)
        self.assertEqual(app.disk_state, "error")
        self.assertTrue(any("管理员" in t for t in self.texts()))
        self.assertEqual(self.errors, [])  # 启动时不弹窗
        self.assertEqual(backend.opened, [])
        backend.admin = True
        app.refresh_disks()
        self.wait()
        self.assertEqual(app.disk_state, "ready")
        self.assertTrue(any("假 U 盘" in t for t in self.texts()))

    def test_opened_images_stay_listed(self):
        app, first = self.open_bytes(exfat_bytes())
        second = self.tmp / "second.img"
        second.write_bytes(exfat_bytes())
        app.open_image(str(second))
        self.wait()
        app.activate_node(app.node_item(("image", str(first))))
        self.wait()
        self.assertEqual(app.image, str(first))


class BusyRegressionTest(Helpers):
    def test_files_menu_blocked_while_busy_and_stale_entries_ignored(self):
        app, _ = self.open_gap()
        self.show()
        finish = self.occupy()
        app._files_menu(0, QPoint())
        finish()
        self.assertEqual(self.menus, [])
        app.files.selectRow(0)
        entry = {e[0]: e[1] for e in app.menu_entries("files") if e}
        app.refresh_list()  # 菜单打开期间列表刷新：旧选择失效
        entry["勾选选中项"]()
        entry["取消勾选选中项"]()
        app.set_checked(999, True)
        self.assertEqual(app.checked, set())

    def test_directory_and_carve_views_drop_stale_selection(self):
        app, _ = self.open_gap()
        for action in (lambda: app.show_node(("carve", None)),
                       lambda: app.activate_node(app.node_item(("carve", None)))):
            app.carved = [model.Item("carve:0", "a.png", "/深度扫描/PNG", 1, "PNG", "扫描发现", "待验证", None)]
            app.rebuild_tree(keep_dirs=True)
            app.select_target("part", 1)
            action()
            QT.processEvents()
            self.assertEqual(app.view, ("carve", None))
            self.assertIsNone(app.selected)
            self.assertIsNone(app.target_lba())
        app.select_target("part", 1)
        app.show_node(("dir", "/x"))
        self.assertEqual(app.selected, ("part", app.current_part))

    def test_no_file_dialogs_while_busy(self):
        app, _ = self.open_gap()
        self.show()
        app.activateWindow()
        finish = self.occupy()
        app.pick_image()
        app.export_list()
        app.pick_output()
        QTest.keyClick(app, Qt.Key.Key_O, Qt.KeyboardModifier.ControlModifier)
        next(a for a in app.file_menu.actions() if a.text() == "打开磁盘镜像…").trigger()
        QT.processEvents()
        finish()
        self.assertEqual(self.dialogs, [])
        app.pick_image()
        app.export_list()
        app.pick_output()
        self.assertEqual(self.dialogs, ["askopenfilename", "asksaveasfilename", "askdirectory"])


class PartitionInfoTest(Helpers):
    def params_text(self):
        from PySide6.QtWidgets import QLabel

        return [w.text() for w in self.app.param_area.widget().findChildren(QLabel)]

    def test_table_columns_details_and_used_space(self):
        app, _ = self.open_gap()
        self.assertEqual(app.scheme, "MBR")
        self.assertEqual(app.scheme_label.text(), "基本\nMBR")
        table = app.part_table
        self.assertEqual([table.horizontalHeaderItem(c).text() for c in range(table.columnCount())],
                         ["卷标", "序号", "文件系统", "标识", "起始柱面", "磁头", "扇区", "终止柱面", "磁头",
                          "扇区", "容量", "属性"])
        self.assertEqual([table.item(0, c).text() for c in range(3, 7)], ["07", *map(str, chs(2 * MIB))])
        app.select_target("part", 0)
        rows = dict(r for r in app.parameters() if r)
        info = app.fs_info[0]
        self.assertEqual(info["used_clusters"] + info["free_clusters"], info["total_clusters"])
        self.assertEqual(rows["已用簇数"], str(info["used_clusters"]))
        self.assertIn("卷序列号", rows)
        self.assertEqual(rows["分区类型码"], "0x07")
        self.assertNotIn("$MFT 簇号", rows)  # 不属于该文件系统的项目不出现
        self.assertIn("起始扇区:", self.params_text())
        self.show()
        self.assertIsNotNone(app.map.cells[1][4])  # 已用比例
        self.assertNotIn("序列号", app.disk_info.text())

    def test_gpt_guids(self):
        app, _ = self.open_bytes(ntfs_in_gpt())
        self.assertEqual(app.scheme_label.text(), "基本\nGPT")
        app.select_target("part", 0)
        rows = dict(r for r in app.parameters() if r)
        for key in ("分区类型 GUID", "分区 GUID", "分区属性", "$MFT 簇号"):
            self.assertIn(key, rows)

    def test_fsinfo_each_filesystem_and_damaged_volume(self):
        fat32 = bytes(core.build_synthetic_fat32_partition()[0])
        for name, data in (("FAT32", fat32 + bytes(-len(fat32) % SECTOR)), ("NTFS", bytes(nt.build_volume())),
                           ("exFAT", exfat_bytes()), ("ext4", bytes(et.build_image()))):
            with self.subTest(name):
                path = self.tmp / f"{name}.img"
                path.write_bytes(data)
                app = self.make_app()
                app.open_image(str(path))
                self.wait()
                info = app.fs_info[0]
                self.assertGreater(info["cluster_size"], 0)
                self.assertGreater(info["total_clusters"], 0)
                if "free_clusters" in info:
                    self.assertEqual(info["used_clusters"] + info["free_clusters"], info["total_clusters"])
                self.assertEqual(app.scheme_label.text(), "无分区表")
                part = volumes.Part(name, 0, 1024, 0, 2, "分区表")  # 截断的卷：不编造
                self.assertNotIn("used_bytes", fsinfo.volume_info(app.source, part))
                app.close_source()

    def test_disk_arrows_and_info_line(self):
        backend = FakeBackend(exfat_in_mbr())
        path = self.tmp / "a.img"
        path.write_bytes(exfat_bytes())
        app = self.make_app(backend)
        app.open_image(str(path))
        self.wait()
        app.refresh_disks()
        self.wait()
        self.assertEqual(backend.opened, [])
        app.arrow_buttons[1].click()
        self.wait()
        self.assertEqual(backend.opened, [DISK])
        for text in ("磁盘7", "接口:USB", "型号:假 U 盘", "总扇区数:"):
            self.assertIn(text, app.disk_info.text())
        app.arrow_buttons[0].click()
        self.wait()
        self.assertEqual(app.image, str(path))

    def test_analysis_survives_parameter_read_errors(self):
        def broken(*_a, **_k):
            raise rawdisk.RawDiskError("模拟读盘失败")

        for target in ("table_info", "volume_info", "_READERS"):
            with self.subTest(target):
                original = getattr(fsinfo, target)
                setattr(fsinfo, target, {"exFAT": broken} if target == "_READERS" else broken)
                try:
                    app, _ = self.open_gap()
                finally:
                    setattr(fsinfo, target, original)
                self.assertEqual(len(app.partitions), 2)
                self.assertEqual([i.path for i in app.items], ["/A.TXT"])
                self.assertFalse(any(app.fs_info.values()))
                log = app.log_text.toPlainText()
                self.assertIn("警告", log)
                self.assertIn("模拟读盘失败", log)
                app.close_source()


class LayoutTest(Helpers):
    """缩放用放大界面字体来模拟（offscreen 平台无法改变屏幕 DPI）。"""

    def scale_font(self, scale):
        original = QT.font()
        self.addCleanup(QT.setFont, original)
        font = QFont(original)
        font.setPointSizeF(original.pointSizeF() * scale)
        QT.setFont(font)

    def inside(self, widget, label):
        app = self.app
        self.assertTrue(widget.isVisible(), label)
        top_left = widget.mapTo(app, QPoint(0, 0))
        self.assertGreaterEqual(top_left.x(), 0, label)
        self.assertGreaterEqual(top_left.y(), 0, label)
        self.assertLessEqual(top_left.x() + widget.width(), app.width(), label)
        self.assertLessEqual(top_left.y() + widget.height(), app.height(), label)

    def check(self, scale, width=1000, height=700):
        self.scale_font(scale)
        app, _ = self.open_gap()
        app.set_log_visible(True)
        self.show(width, height)
        self.assertEqual((app.width(), app.height()), (width, height))
        for key, button in app.toolbar_buttons.items():
            self.inside(button, key)
        for widget, label in ((app.map, "分区条"), (app.tree, "树"), (app.hint_label, "写入状态"),
                              (app.log_text, "日志"), (app.scheme_label, "分区表类型"), (app.disk_info, "磁盘信息"),
                              *((b, "磁盘箭头") for b in app.arrow_buttons)):
            self.inside(widget, label)
        self.assertGreaterEqual(app.tree.width(), 150)
        self.assertGreaterEqual(app.tree.height(), 120)
        app.notebook.setCurrentWidget(app.files_tab)
        QT.processEvents()
        for widget in (app.search_entry, *app.check_buttons, app.files, app.preview):
            self.inside(widget, "浏览页")
        self.assertGreaterEqual(app.files.height(), 70)
        self.assertGreaterEqual(app.files.width(), 400)
        app.notebook.setCurrentWidget(app.params_tab)
        QT.processEvents()
        for widget, label in ((app.param_area, "参数"), (app.part_table, "分区表")):
            self.inside(widget, label)
            self.assertGreaterEqual(widget.height(), 50, label)
        app.notebook.setCurrentWidget(app.sector_tab)
        QT.processEvents()
        for widget in (*app.sector_buttons, app.sector_text):
            self.inside(widget, "扇区页")
        self.assertGreaterEqual(app.sector_text.height(), 120)

    def test_100_percent(self):
        self.check(1.0)

    def test_150_percent_font(self):
        self.check(1.5, 1280, 860)

    def test_narrow_window_keeps_every_button_reachable(self):
        """900 宽（界面最小宽度）下工具栏按钮和分区条仍全部可见。"""
        app, _ = self.open_gap()
        self.show(900, 600)
        for key, button in app.toolbar_buttons.items():
            self.inside(button, key)
        self.inside(app.map, "分区条")

if __name__ == "__main__":
    unittest.main()
