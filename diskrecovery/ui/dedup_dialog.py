"""“查找重复文件”对话框。扫描与移动走主窗口的后台任务机制，只移动、不删除。"""

from __future__ import annotations

import os
import time
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QProgressBar,
                               QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from ..engine import dedup
from ..engine import rawdisk
from ..engine import volumes

from ..app import model
from . import prompts

_ROLE = Qt.ItemDataRole.UserRole
_REMOVABLE_WARNING = "这是可移动盘上的文件夹。移动会写盘，可能覆盖尚未恢复的已删除文件。"


def _stamp(mtime_ns: int) -> str:
    """修改时间；超出系统可表示范围的时间戳（负数、超大值）不能让列表填充失败。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime_ns // 10**9))
    except (OverflowError, OSError, ValueError):
        return "时间无效"


class DedupDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.app = window
        self.result_data: dedup.ScanResult | None = None
        self.setWindowTitle("查找重复文件（只移动，不删除）")
        self.resize(min(900, window.width()), min(600, window.height()))
        layout = QVBoxLayout(self)

        row = QHBoxLayout()
        row.addWidget(QLabel("文件夹"))
        output = window.output_dir.get()
        self.folder = QLineEdit(output if output and Path(output).is_dir() else "")
        self.folder.textChanged.connect(lambda _t: self.clear_results())
        row.addWidget(self.folder, 1)
        self.browse_button = self._button(row, "浏览…", self.browse)
        self.scan_button = self._button(row, "开始扫描", self.scan)
        layout.addLayout(row)

        note = QLabel(f"勾选 = 移到该文件夹下的“{dedup.DUP_DIR}”子文件夹；每组至少保留一个（不勾选）。零字节文件不参与。")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["移走 / 文件", "大小", "修改时间"])
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column, width in ((1, 100), (2, 140)):
            self.tree.setColumnWidth(column, width)
        self.tree.itemChanged.connect(self._changed)
        self.tree.currentItemChanged.connect(lambda *_: self.refresh_state())
        layout.addWidget(self.tree, 1)

        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        layout.addWidget(self.progress)

        row = QHBoxLayout()
        self.keep_button = self._button(row, "只保留选中的这一个", self.keep_selected)
        row.addStretch()
        self.move_button = self._button(row, "移动勾选文件…", self.move)
        self.stop_button = self._button(row, "停止", window.stop)
        self.close_button = self._button(row, "关闭", self.reject)
        layout.addLayout(row)

        window.taskEvent.connect(self._task_event)  # 晚于主窗口的处理，收到时状态已更新
        self.refresh_state()

    def _button(self, row, text, slot) -> QPushButton:
        button = QPushButton(text)
        button.setAutoDefault(False)
        button.clicked.connect(lambda _=False: slot())
        row.addWidget(button)
        return button

    # ---------------------------------------------------------------- 状态
    def refresh_state(self):
        idle = not self.app.busy
        for widget in (self.folder, self.browse_button, self.scan_button, self.tree):
            widget.setEnabled(idle)
        item = self.tree.currentItem()
        self.keep_button.setEnabled(idle and item is not None and item.parent() is not None)
        self.move_button.setEnabled(idle and self.selected_count()[0] > 0)
        self.stop_button.setEnabled(not idle)

    def _task_event(self, kind: str, payload, _done):
        if kind == "disks":
            return
        if kind == "progress":
            current, total, text = payload
            self.progress.setValue(int(current * 1000 / max(total, 1)))
            if text:
                self.summary.setText(text)
            return
        self.progress.setValue(0)
        if kind == "cancelled":
            self.summary.setText("已停止。")
        elif kind == "error":
            self.summary.setText(f"操作失败：{payload}")
        self.refresh_state()

    def reject(self):
        if self.app.busy:  # 任务进行中：先停止，结束后才能关
            self.app.stop()
            return
        super().reject()

    def clear_results(self):
        self.result_data = None
        self.tree.clear()
        self.summary.setText("")
        self.refresh_state()

    # ---------------------------------------------------------------- 安全
    def _check(self, folder: str) -> Path | None:
        """系统位置、当前打开的磁盘/U盘上的文件夹一律拒绝。"""
        try:
            path = dedup.check_folder(folder)
            if self.app.source is not None and self.app.is_device:
                volumes.check_destination(self.app.source.raw, path, self.app.device_backend())
        except (dedup.UnsafeFolderError, rawdisk.RawDiskError, OSError) as exc:
            prompts.messagebox.showerror("不能使用该文件夹", str(exc), parent=self)
            return None
        return path

    def is_removable(self, folder: Path) -> bool:
        usb = {v.upper() for d in self.app.disks if d.bus_type == "USB" for v in d.volumes}
        return folder.drive.upper() in usb or dedup.is_removable(folder)

    # ---------------------------------------------------------------- 扫描
    def browse(self):
        path = prompts.filedialog.askdirectory(title="选择要查重的文件夹", parent=self)
        if path:
            self.folder.setText(path)

    def scan(self):
        if self.app.busy_blocked():
            return
        path = self._check(self.folder.text())
        if path is None:
            return
        if self.is_removable(path) and not prompts.messagebox.askokcancel(
                "可移动盘", f"{_REMOVABLE_WARNING}\n\n{path}\n\n扫描只读取；仍要继续吗？", parent=self):
            return
        self.clear_results()
        cancel = self.app.cancel

        def work(report):
            try:
                return dedup.scan(path, cancel, report)
            except dedup.Cancelled:
                raise volumes.Cancelled() from None

        self.app.run("正在查找重复文件", work, self._scanned, cancellable=True)
        self.refresh_state()

    def _scanned(self, result: dedup.ScanResult):
        self.result_data = None
        self.tree.blockSignals(True)
        try:
            self.tree.clear()
            self._fill(result)
        except Exception:  # 半成品列表不能拿来勾选移动
            self.tree.clear()
            self.summary.setText("结果列表显示失败，请重新扫描。")
            raise
        finally:
            self.tree.blockSignals(False)
        self.result_data = result
        for path, message in result.errors[:50]:
            self.app.log(f"警告：读不了，已跳过：{path}（{message}）")
        self._show_summary()
        self.app.status.set(f"查重完成：{len(result.groups)} 组重复。")
        self.refresh_state()

    def _fill(self, result: dedup.ScanResult):
        for n, group in enumerate(result.groups, 1):
            top = QTreeWidgetItem([f"第 {n} 组 · {len(group.files)} 个相同文件 · SHA256 {group.sha256[:12]}",
                                   model.fmt_size(group.size)])
            top.setData(0, _ROLE, n - 1)
            self.tree.addTopLevelItem(top)
            for i, entry in enumerate(group.files):
                child = QTreeWidgetItem([entry.rel, model.fmt_size(entry.size), _stamp(entry.mtime_ns)])
                child.setData(0, _ROLE, i)
                child.setToolTip(0, entry.path)
                child.setFlags(child.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                child.setCheckState(0, Qt.CheckState.Checked if i else Qt.CheckState.Unchecked)
                top.addChild(child)
            top.setExpanded(True)

    # ---------------------------------------------------------------- 勾选
    def group_items(self):
        return [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]

    @staticmethod
    def _children(top):
        return [top.child(i) for i in range(top.childCount())]

    def selections(self) -> list:
        """[(组, 保留项, 要移走的项)]；保留项优先取默认的那个。整组全勾的组不在其中。"""
        chosen = []
        for top in self.group_items():
            group = self.result_data.groups[top.data(0, _ROLE)]
            marks = [c.checkState(0) == Qt.CheckState.Checked for c in self._children(top)]
            moves = [f for f, move in zip(group.files, marks) if move]
            if moves and not all(marks):
                chosen.append((group, next(f for f, move in zip(group.files, marks) if not move), moves))
        return chosen

    def all_marked(self) -> list[int]:
        """整组都被勾选的组号（从 1 起）。"""
        if self.result_data is None:
            return []
        return [n for n, top in enumerate(self.group_items(), 1)
                if all(c.checkState(0) == Qt.CheckState.Checked for c in self._children(top))]

    def _all_marked_note(self) -> str:
        groups = self.all_marked()
        if not groups:
            return ""
        names = "、".join(map(str, groups[:10])) + (" 等" if len(groups) > 10 else "")
        return f"第 {names} 组全部勾选了，不会移动；每组至少保留一个。"

    def selected_count(self) -> tuple[int, int]:
        if self.result_data is None:
            return 0, 0
        chosen = self.selections()
        return sum(len(m) for _g, _k, m in chosen), sum(g.size * len(m) for g, _k, m in chosen)

    def _show_summary(self, prefix: str = ""):
        result = self.result_data
        count, size = self.selected_count()
        text = (f"{prefix}{len(result.groups)} 组重复 · 勾选移走 {count} 个文件 · 可释放 {model.fmt_size(size)}"
                "（移走后仍占空间，确认无误并自行清理“重复文件”文件夹后才释放）")
        if result.errors:
            text += f" · {len(result.errors)} 项读不了已跳过（见日志）"
        if result.skipped_links:
            text += f" · 跳过链接/联接点 {result.skipped_links} 个"
        if result.hardlinks:
            text += f" · 忽略硬链接 {result.hardlinks} 个"
        self.summary.setText(self._all_marked_note() + text)

    def _changed(self, item: QTreeWidgetItem, column: int):
        top = item.parent()
        if top is None or column != 0 or self.result_data is None:
            return
        if all(c.checkState(0) == Qt.CheckState.Checked for c in self._children(top)):
            self.tree.blockSignals(True)
            try:
                item.setCheckState(0, Qt.CheckState.Unchecked)
            finally:
                self.tree.blockSignals(False)
            self._show_summary("每组至少保留一个文件。")
        else:
            self._show_summary()
        self.refresh_state()

    def keep_selected(self):
        item = self.tree.currentItem()
        if self.app.busy or item is None or item.parent() is None:
            return
        self.tree.blockSignals(True)
        try:
            for child in self._children(item.parent()):
                child.setCheckState(0, Qt.CheckState.Unchecked if child is item else Qt.CheckState.Checked)
        finally:
            self.tree.blockSignals(False)
        self._show_summary()
        self.refresh_state()

    # ---------------------------------------------------------------- 移动
    def move(self):
        if self.app.busy_blocked() or self.result_data is None:
            return
        chosen = self.selections()
        count, size = self.selected_count()
        note = self._all_marked_note()
        if not count:
            if note:
                prompts.messagebox.showinfo("没有可移动的文件", note, parent=self)
            return
        root = self._check(str(self.result_data.root))
        if root is None:
            return
        message = (f"将把 {count} 个文件（{model.fmt_size(size)}）移到：\n{os.path.join(root, dedup.DUP_DIR)}\n\n"
                   "每组保留至少一个；不删除、不覆盖任何文件；移动清单 (CSV) 保存在同一文件夹。")
        if note:
            message += f"\n\n{note}"
        if self.is_removable(root):
            message += f"\n\n{_REMOVABLE_WARNING}"
        if not prompts.messagebox.askokcancel("确认移动", message, parent=self):
            return
        cancel = self.app.cancel

        def work(report):
            return dedup.move_duplicates(root, chosen, cancel, report)

        self.app.run("正在移动重复文件", work, self._moved, cancellable=True)
        self.refresh_state()

    def _moved(self, result: dedup.MoveResult):
        summary = (f"{'已停止。' if result.cancelled else '移动完成。'}已移动 {len(result.moved)} 个，"
                   f"跳过 {len(result.skipped)} 个。\n清单：{result.manifest}")
        self.clear_results()  # 列表已过时，需要重新扫描
        self.summary.setText(summary)
        for path, reason in result.skipped[:50]:
            self.app.log(f"警告：未移动：{path}（{reason}）")
        self.app.log(summary)
        self.app.status.set(summary.split("\n")[0])
        prompts.messagebox.showinfo("查找重复文件", summary, parent=self)
