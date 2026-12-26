"""选择恢复输出目录：可新建、重命名文件夹，不提供删除。

列目录用 os.scandir 按需展开（不用 QFileSystemModel：它的目录监视会妨碍改名）。
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from PySide6.QtCore import QDir, Qt, Signal
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout)

from ..engine import dedup
from ..engine import rawdisk
from ..engine import volumes

from . import icons, prompts

_PATH = Qt.ItemDataRole.UserRole
_LOADED = Qt.ItemDataRole.UserRole + 1
_RESERVED = {"CON", "PRN", "AUX", "NUL", "CLOCK$", *(f"{p}{n}" for p in ("COM", "LPT") for n in "123456789¹²³")}
_KNOWN = ("desktop", "documents", "downloads", "pictures", "music", "videos")  # 用户配置根下的系统目录


def name_problem(name: str) -> str:
    """Windows 文件夹名的问题说明；合法时返回空串。"""
    if not name:
        return "名称不能为空。"
    if name in (".", ".."):
        return "名称不能是“.”或“..”。"
    if any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name):
        return '名称不能包含 < > : " / \\ | ? * 或控制字符。'
    if name.endswith((".", " ")):
        return "名称不能以点或空格结尾。"
    if name.split(".")[0].rstrip().upper() in _RESERVED:
        return "这是 Windows 保留名称，请换一个。"
    if len(name) > 255:
        return "名称太长（最多 255 个字符）。"
    return ""


def protected_reason(path: Path) -> str:
    """磁盘根目录和系统目录不允许改名；返回原因。"""
    if path == Path(path.anchor):
        return "磁盘根目录"
    for candidate in (path, path.resolve()):
        reason = dedup.system_reason(candidate)
        if reason:
            return reason.split("（")[0]
    if path.name.casefold() in _KNOWN:
        home = Path(os.environ.get("USERPROFILE") or Path.home())
        parent = path.parent
        if parent.resolve() == home.resolve() or parent.parent.name.casefold() == "users":
            return "系统用户文件夹"
    return ""


def _same(a, b) -> bool:
    return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _subfolders(path: str) -> list[str]:
    result = []
    with os.scandir(path) as listing:
        for entry in listing:
            try:
                hidden = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
                both = stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM
                if entry.is_dir() and hidden & both != both:
                    result.append(entry.name)
            except OSError:
                continue
    return sorted(result, key=str.casefold)


class _Tree(QTreeWidget):
    renamePressed = Signal()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_F2:
            self.renamePressed.emit()
            return
        super().keyPressEvent(event)


class FolderDialog(QDialog):
    def __init__(self, parent, window, title: str = "选择恢复输出目录", initialdir: str = ""):
        super().__init__(parent)
        self.app = window
        self.created: set[str] = set()  # 本次在对话框里新建的文件夹（normcase）
        self.setWindowTitle(title)
        self.resize(600, 520)
        layout = QVBoxLayout(self)

        row = QHBoxLayout()
        self.new_button = self._button(row, "新建文件夹", self.new_folder, "folder")
        self.rename_button = self._button(row, "重命名", self.rename_folder)
        for button in (self.new_button, self.rename_button):
            button.setMinimumHeight(36)
        row.addStretch()
        layout.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(QLabel("当前路径"))
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("可直接输入路径后按回车")
        self.path_edit.returnPressed.connect(self._typed)
        row.addWidget(self.path_edit, 1)
        layout.addLayout(row)

        self.tree = _Tree()
        self.tree.setHeaderHidden(True)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.tree.itemExpanded.connect(self._load)
        self.tree.currentItemChanged.connect(lambda *_: self._current_changed())
        self.tree.renamePressed.connect(self.rename_folder)
        layout.addWidget(self.tree, 1)

        row = QHBoxLayout()
        row.addStretch()
        self.ok_button = self._button(row, "选择此文件夹", self.accept)
        self.cancel_button = self._button(row, "取消", self.reject)
        layout.addLayout(row)

        for drive in QDir.drives():
            self._add(None, os.path.normpath(drive.absoluteFilePath()))
        self._current_changed()
        start = initialdir if initialdir and os.path.isdir(initialdir) else os.path.expanduser("~")
        self.navigate(start)

    def _button(self, row, text, slot, icon=None) -> QPushButton:
        button = QPushButton(text)
        if icon:
            button.setIcon(icons.icon(icon, 22))
        button.setAutoDefault(False)  # 路径框里回车只用于跳转，不能顺带确定对话框
        button.clicked.connect(lambda _=False: slot())
        row.addWidget(button)
        return button

    # ---------------------------------------------------------------- 树
    def selected_path(self) -> str:
        item = self.tree.currentItem()
        return item.data(0, _PATH) if item is not None else ""

    def _add(self, parent: QTreeWidgetItem | None, path: str) -> QTreeWidgetItem:
        item = QTreeWidgetItem([os.path.basename(path) or path])
        item.setData(0, _PATH, path)
        item.setIcon(0, icons.icon("folder" if parent else "disk", 18))
        item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
        self.tree.addTopLevelItem(item) if parent is None else parent.addChild(item)
        return item

    def _load(self, item: QTreeWidgetItem):
        if item.data(0, _LOADED):
            return
        item.setData(0, _LOADED, True)
        path = item.data(0, _PATH)
        try:
            names = _subfolders(path)
        except OSError:
            names = []
        for name in names:
            self._add(item, os.path.join(path, name))
        if not item.childCount():
            item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.DontShowIndicator)

    def _child(self, item: QTreeWidgetItem | None, path: str) -> QTreeWidgetItem | None:
        count = self.tree.topLevelItemCount() if item is None else item.childCount()
        for i in range(count):
            child = self.tree.topLevelItem(i) if item is None else item.child(i)
            if _same(child.data(0, _PATH), path):
                return child
        return None

    def navigate(self, path: str) -> bool:
        """展开并选中 path。"""
        target = Path(os.path.abspath(path))
        if not target.is_dir():
            return False
        current = target.anchor
        item = self._child(None, current) or self._add(None, current)
        for part in target.parts[1:]:
            self._load(item)
            item.setExpanded(True)
            current = os.path.join(current, part)
            item = self._child(item, current) or self._add(item, current)  # 隐藏文件夹按需补上
        self.tree.setCurrentItem(item)
        self.tree.scrollToItem(item)
        return True

    def _typed(self):
        if not self.navigate(self.path_edit.text().strip()):
            self._error("文件夹不存在。")

    def _current_changed(self):
        path = self.selected_path()
        self.path_edit.setText(path)
        for button in (self.new_button, self.rename_button, self.ok_button):
            button.setEnabled(bool(path))

    def build_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.addAction("新建文件夹").triggered.connect(lambda _=False: self.new_folder())
        menu.addAction("重命名 (F2)").triggered.connect(lambda _=False: self.rename_folder())
        return menu

    def _menu(self, point):
        item = self.tree.itemAt(point)
        if item is None:
            return
        self.tree.setCurrentItem(item)
        self.build_menu().exec(self.tree.viewport().mapToGlobal(point))

    # ---------------------------------------------------------------- 新建与改名
    def _error(self, message: str):
        prompts.messagebox.showerror("无法完成", message, parent=self)

    def _on_source(self, *paths: Path) -> bool:
        """目标在当前打开的源盘上时提示并返回 True。"""
        if self.app.source is None:
            return False
        backend = self.app.device_backend() if self.app.is_device else None
        try:
            for path in paths:
                volumes.check_destination(self.app.source.raw, path, backend)
        except (rawdisk.RawDiskError, OSError) as exc:
            self._error(f"不能在当前打开的源盘上新建或改名：{exc}")
            return True
        return False

    def _ask_name(self, title: str, initial: str = "") -> str | None:
        name = prompts.simpledialog.askstring(title, "文件夹名称：", parent=self, initialvalue=initial)
        if name is None:
            return None
        name = name.lstrip()
        problem = name_problem(name)
        if problem:
            self._error(problem)
            return None
        return name

    @staticmethod
    def _taken(parent: Path, name: str) -> bool:
        with os.scandir(parent) as listing:
            return any(e.name.casefold() == name.casefold() for e in listing)

    def new_folder(self):
        base = self.selected_path()
        if not base:
            return
        name = self._ask_name("新建文件夹")
        if name is None:
            return
        parent = Path(base)
        target = parent / name
        try:
            reason = dedup.system_reason(parent.resolve() / name)
            if reason:
                self._error(f"不能在这里新建：{reason}")
                return
            if self._on_source(parent, target):
                return
            if self._taken(parent, name):
                self._error(f"已存在同名的文件或文件夹：{name}")
                return
            target.mkdir()
        except OSError as exc:
            self._error(f"新建失败：{exc}")
            return
        self.created.add(os.path.normcase(str(target)))
        item = self.tree.currentItem()
        if item.data(0, _LOADED):
            item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
            self._add(item, str(target))
        self.navigate(str(target))

    def rename_folder(self):
        item = self.tree.currentItem()
        if item is None:
            return
        source = Path(item.data(0, _PATH))
        try:
            reason = protected_reason(source)
        except OSError as exc:
            reason = str(exc)
        if reason:
            self._error(f"不能重命名{reason}：{source}")
            return
        name = self._ask_name("重命名", source.name)
        if name is None or name == source.name:
            return
        target = source.parent / name
        try:
            reason = protected_reason(target)
            if reason:
                self._error(f"不能改成这个名称（{reason}）。")
                return
            if self._on_source(source.parent, source, target):
                return
            if (self.app.image and not self.app.is_device
                    and Path(self.app.image).resolve().is_relative_to(source.resolve())):
                self._error("当前打开的镜像在这个文件夹里，请先打开别的数据源再改名。")
                return
            if name.casefold() != source.name.casefold() and self._taken(source.parent, name):
                self._error(f"已存在同名的文件或文件夹：{name}")
                return
            if not self._free_to_rename(source) and not prompts.messagebox.askokcancel(
                    "确认重命名", f"这个文件夹不是空的或原本就存在，改名可能影响引用它的程序和快捷方式。\n\n"
                    f"{source}\n改名为：{name}\n\n确定改名吗？", parent=self):
                return
            os.rename(source, target)
        except OSError as exc:
            self._error(f"重命名失败（可能正在被使用或没有权限）：{exc}")
            return
        self._renamed(item, source, target)

    def _free_to_rename(self, path: Path) -> bool:
        """本次新建的或空文件夹可直接改名；看不出内容时按非空处理。"""
        if os.path.normcase(str(path)) in self.created:
            return True
        try:
            with os.scandir(path) as listing:
                return next(listing, None) is None
        except OSError:
            return False

    def _renamed(self, item: QTreeWidgetItem, source: Path, target: Path):
        old = os.path.normcase(str(source))

        def moved(path: str) -> str:
            key = os.path.normcase(path)
            if key == old or key.startswith(old + os.sep):
                return str(target) + path[len(str(source)):]
            return path

        self.created = {os.path.normcase(moved(p)) for p in self.created}
        pending = [item]
        while pending:
            node = pending.pop()
            node.setData(0, _PATH, moved(node.data(0, _PATH)))
            pending.extend(node.child(i) for i in range(node.childCount()))
        item.setText(0, target.name)
        self._current_changed()
        output = self.app.output_dir.get()
        if output and moved(output) != output:  # 原输出目录跟着改名
            self.app.output_dir.set(moved(output))
            self.app.log(f"输出目录随改名更新：{moved(output)}")
