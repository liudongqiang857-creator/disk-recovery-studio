"""主窗口。安全与业务流程在 diskrecovery.app 里，这里只做 Qt 界面与线程。"""

from __future__ import annotations

import ctypes
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QBrush, QColor, QFont, QKeySequence, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel,
                               QLineEdit, QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
                               QScrollArea,
                               QSizePolicy, QSplitter, QTableWidget, QTableWidgetItem, QToolBar, QToolButton,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from ..app import AppLogic
from ..app.layout import CHS_HEADS, CHS_SECTORS, FS_COLORS, OTHER_COLOR, chs, disk_segments
from ..app.model import APP_TITLE, DEBOUNCE_ITEMS, Var, fmt_size
from ..app.tasks import _stuck
from ..engine import carve_ext, disk_recovery as dr, rawdisk
from . import icons, prompts, theme
from .dedup_dialog import DedupDialog
from .dialogs import DeviceDialog, FormDialog, RaidDialog
from .widgets import DiskBar, FileModel, FileView, HexHighlighter, NodeTree, Notebook, fs_color

EAGER_DIRS = 2000  # 目录不超过此数时一次建全目录树，否则展开到哪建到哪


class Task(QThread):
    """执行一个函数；函数内部只通过信号与界面通信。"""

    def __init__(self, function):
        super().__init__()
        self.function = function

    def run(self):
        self.function()

    # 应用逻辑按 threading.Thread 的接口使用工作线程
    def join(self, timeout: float):
        self.wait(int(timeout * 1000))

    def is_alive(self) -> bool:
        return self.isRunning()


class MainWindow(AppLogic, QMainWindow):
    taskEvent = Signal(str, object, object)
    messagebox, filedialog, simpledialog = prompts.messagebox, prompts.filedialog, prompts.simpledialog

    # (键, 文字, 方法名)；None 为分隔；列表为上下叠放的一组小按钮
    TOOLBAR = (("recover", "恢复文件", "recover"), ("analyze", "搜索分区", "search_partitions"),
               ("scan", "深度扫描", "deep_scan"), None,
               ("new_part", "新建分区", "tool_create"), ("format", "格式化", "tool_format"),
               ("delete_part", "删除分区", "tool_delete"), ("backup", "备份分区", "tool_backup"),
               ("make_image", "制作镜像", "make_image"), None,
               ("dedup", "查找重复文件", "find_duplicates"), None,
               [("open_image", "打开镜像", "pick_image"), ("open_disk", "打开磁盘", "pick_device")],
               [("output", "输出目录", "pick_output"), ("stop", "停止", "stop")])
    WRITE_KEYS = ("new_part", "delete_part", "format", "backup")
    ICON_SIZE = 36

    def __init__(self, image: str | None = None, backend=None, auto_list: bool = False):
        """auto_list: 启动后在后台列出本机磁盘（仅 main() 开启；测试须注入假后端）。"""
        super().__init__()
        self._init_state(backend)
        self._tasks: set = set()
        self._nodes: dict = {}
        self._lazy_dirs: dict = {}  # 节点号 -> 尚未建出子节点的目录路径
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(300)
        self._search_timer.timeout.connect(lambda: self.refresh_list())
        self.context_menu = None
        self.device_dialog = self.raid_dialog = self.dedup_dialog = None
        self.setWindowTitle(APP_TITLE)
        self.setWindowIcon(icons.app_icon())
        self.setAcceptDrops(True)
        self.taskEvent.connect(self._on_task_event)

        self._build_vars()
        self._build_menu()
        self._build_toolbar()
        self._build_central()
        self._build_status()
        self._fit_to_screen()
        self.status.set("就绪。请打开磁盘镜像文件（Ctrl+O）或磁盘/U盘，也可把镜像拖进窗口。")
        self.fill_part_table()
        self.rebuild_tree()
        self.refresh_list()
        self.draw_map()
        self.show_params()
        self.update_tool_state()
        self.log("程序启动。源镜像和磁盘全程以只读方式访问。")
        if auto_list:
            self.refresh_disks()
        if image:
            self.open_image(image)

    def _fit_to_screen(self):
        available = QApplication.primaryScreen().availableGeometry()
        width, height = min(1280, available.width() - 20), min(860, available.height() - 40)
        self.resize(width, height)
        self.setMinimumSize(min(900, width), min(600, height))

    # ---------------------------------------------------------------- 搭界面
    def _build_vars(self):
        self.search_entry = QLineEdit()
        self.status_combo = QComboBox()
        self.status_combo.addItems(["全部", "正常", "已删除", "扫描发现"])
        self.lba_entry = QLineEdit("0")
        self.status_label, self.counter_label, self.hint_label = QLabel(), QLabel(), QLabel()
        self.output_label = QLabel()
        self.search = Var(getter=self.search_entry.text, setter=self.search_entry.setText)
        self.status_filter = Var(getter=self.status_combo.currentText, setter=self.status_combo.setCurrentText)
        self.lba = Var(getter=self.lba_entry.text, setter=self.lba_entry.setText)
        self.status = Var(setter=self.status_label.setText)
        self.counter = Var(setter=self.counter_label.setText)
        self.write_hint = Var(setter=self.hint_label.setText)
        self.output_dir = Var(setter=self._show_output)

    def _show_output(self, path: str):
        self.output_label.setText(f"输出目录：{Path(path).name or path}" if path else "输出目录：未设置")
        self.output_label.setToolTip(path)

    def _action(self, menu, text, slot, shortcut=None, checkable=False, checked=False):
        action = QAction(text, self)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        if checkable:
            action.setCheckable(True)
            action.setChecked(checked)
        if slot is not None:  # triggered 带 checked 参数，不能直接传给 recover(items) 之类
            action.triggered.connect((lambda value: slot(value)) if checkable else (lambda _=False: slot()))
        menu.addAction(action)
        return action

    def _build_menu(self):
        bar = self.menuBar()
        file_menu = self.file_menu = bar.addMenu("文件(&F)")
        self._action(file_menu, "打开磁盘镜像…", self.pick_image, "Ctrl+O")
        self._action(file_menu, "设置恢复输出目录…", self.pick_output)
        self._action(file_menu, "打开输出目录", self.open_output)
        self._action(file_menu, "导出当前文件清单 (CSV)…", self.export_list)
        file_menu.addSeparator()
        self._action(file_menu, "退出", self.close)

        disk = bar.addMenu("磁盘(&D)")
        self._action(disk, "打开磁盘/U盘…", self.pick_device)
        self._action(disk, "刷新磁盘列表", self.refresh_disks)
        self._action(disk, "上一个磁盘", lambda: self.step_disk(-1))
        self._action(disk, "下一个磁盘", lambda: self.step_disk(1))
        disk.addSeparator()
        self._action(disk, "RAID 重组向导…", self.raid_wizard)
        self._action(disk, "制作磁盘镜像…", self.make_image)

        partition = self.tools_menu = bar.addMenu("分区(&P)")
        self.write_actions = []
        for group in ((("新建分区表…", "tool_new_table"), ("新建分区…", "tool_create"),
                       ("删除分区…", "tool_delete"), ("修改分区类型…", "tool_type"),
                       ("设为活动分区…", "tool_active"), ("调整分区大小…", "tool_resize"),
                       ("从备份恢复分区表…", "tool_restore_table")),
                      (("格式化分区…", "tool_format"), ("备份分区…", "tool_backup"), ("还原分区…", "tool_restore"),
                       ("克隆镜像…", "tool_clone"), ("安全擦除镜像…", "tool_erase"))):
            if self.write_actions:
                partition.addSeparator()
            for label, method in group:
                self.write_actions.append(self._action(partition, label, lambda m=method: getattr(self, m)()))

        tools = bar.addMenu("工具(&T)")
        self._action(tools, "恢复勾选文件…", self.recover)
        self._action(tools, "分析分区", self.analyze, "F5")
        scan_lost = self._action(tools, "分析时扫描丢失分区", None, checkable=True, checked=True)
        self.scan_lost = Var(getter=scan_lost.isChecked, setter=scan_lost.setChecked)
        tools.addSeparator()
        self.carve_types = {}
        for kind in (*dr.SUPPORTED_CARVE_TYPES, *carve_ext.SUPPORTED_KINDS):
            action = self._action(tools, f"深度扫描类型：{kind.upper()}", None, checkable=True, checked=True)
            self.carve_types[kind] = Var(getter=action.isChecked, setter=action.setChecked)
        tools.addSeparator()
        self._action(tools, "开始深度扫描", self.deep_scan)
        tools.addSeparator()
        self._action(tools, "查找重复文件…", self.find_duplicates)

        view = bar.addMenu("查看(&V)")
        for label, tab in (("分区参数", "params_tab"), ("浏览文件", "files_tab"), ("扇区查看", "sector_tab")):
            self._action(view, label, lambda n=tab: self.notebook.select(getattr(self, n)))
        view.addSeparator()
        self.log_action = self._action(view, "显示日志", self.set_log_visible, checkable=True)
        self.log_visible = Var(getter=self.log_action.isChecked, setter=self.log_action.setChecked)

        help_menu = bar.addMenu("帮助(&H)")
        self._action(help_menu, "支持范围与限制", self.show_about)
        self._action(help_menu, "关于…", self.about_app)
        stop = QAction(self)
        stop.setShortcut(QKeySequence("Esc"))
        stop.triggered.connect(lambda _=False: self.stop())
        self.addAction(stop)

    def _build_toolbar(self):
        bar = self.toolbar = QToolBar()
        bar.setMovable(False)
        bar.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        bar.setIconSize(QSize(self.ICON_SIZE, self.ICON_SIZE))
        self.addToolBar(bar)
        self.toolbar_buttons = {}

        def make(key, text, method, size, style):
            button = QToolButton()
            button.setText(text)
            button.setIcon(icons.icon(key, size))
            button.setIconSize(QSize(size, size))
            button.setToolButtonStyle(style)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.clicked.connect(lambda _=False, m=method: getattr(self, m)())
            self.toolbar_buttons[key] = button
            return button

        for entry in self.TOOLBAR:
            if entry is None:
                bar.addSeparator()
            elif isinstance(entry, list):
                group = QWidget()
                group.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
                layout = QVBoxLayout(group)
                layout.setContentsMargins(1, 0, 1, 0)
                layout.setSpacing(1)
                for item in entry:
                    button = make(*item, 20, Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
                    button.setObjectName("mini")
                    button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
                    layout.addWidget(button)
                bar.addWidget(group)
            else:
                bar.addWidget(make(*entry, self.ICON_SIZE, Qt.ToolButtonStyle.ToolButtonTextUnderIcon))
        self.stop_button = self.toolbar_buttons["stop"]

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "tree"):
            QTimer.singleShot(0, self._fit_tree)  # 等分隔条按新尺寸排好

    def _build_central(self):
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.setCentralWidget(central)

        row = QWidget()
        row.setObjectName("barRow")
        bar_layout = QHBoxLayout(row)
        bar_layout.setContentsMargins(2, 4, 6, 1)
        side = QWidget()
        side.setFixedWidth(76)
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(0)
        arrows = QHBoxLayout()
        arrows.addStretch()
        self.arrow_buttons = []
        for text, delta, tip in (("◀", -1, "上一个磁盘/镜像"), ("▶", 1, "下一个磁盘/镜像")):
            button = QToolButton()
            button.setObjectName("arrow")
            button.setText(text)
            button.setToolTip(tip)
            button.setFixedSize(22, 18)
            button.clicked.connect(lambda _=False, d=delta: self.step_disk(d))
            arrows.addWidget(button)
            self.arrow_buttons.append(button)
        arrows.addStretch()
        side_layout.addLayout(arrows)
        self.scheme_label = QLabel()
        self.scheme_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        side_layout.addWidget(self.scheme_label, 1)
        bar_layout.addWidget(side)
        self.map = DiskBar()
        self.map.placeholder = "磁盘分区图（打开镜像或磁盘后显示）"
        self.map.clicked.connect(self.click_segment)
        self.map.doubleClicked.connect(self.browse_selected)
        self.map.menuRequested.connect(self._map_menu)
        bar_layout.addWidget(self.map, 1)
        layout.addWidget(row)
        self.disk_info = QLabel()
        self.disk_info.setObjectName("diskInfo")
        self.disk_info.setTextFormat(Qt.TextFormat.PlainText)
        self.disk_info.setWordWrap(True)
        layout.addWidget(self.disk_info)

        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(3, 3, 3, 1)
        layout.addWidget(body, 1)
        split = self.body = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        body_layout.addWidget(split, 1)
        self.tree = NodeTree()
        self.tree.setObjectName("tree")
        self.tree.setMinimumWidth(200)
        self.tree.nodeChosen.connect(self.activate_node)
        self.tree.menuRequested.connect(self._tree_menu)
        self.tree.itemExpanded.connect(self._fill_dir)
        split.addWidget(self.tree)
        self.notebook = Notebook()
        self.notebook.setDocumentMode(False)
        split.addWidget(self.notebook)
        split.setStretchFactor(1, 1)
        split.setSizes([310, 970])
        self._tree_dragged = False
        split.splitterMoved.connect(lambda *_: setattr(self, "_tree_dragged", True))
        self.params_tab = self._params_page()
        self.files_tab = self._files_page()
        self.sector_tab = self._sector_page()
        for page, title in ((self.params_tab, "分区参数"), (self.files_tab, "浏览文件"),
                            (self.sector_tab, "扇区查看")):
            self.notebook.addTab(page, title)

        self.log_text = QPlainTextEdit()
        self.log_text.setObjectName("log")
        self.log_text.setReadOnly(True)
        self.log_text.setMaximumBlockCount(5000)
        self.log_text.setFixedHeight(74)
        self.log_text.hide()
        body_layout.addWidget(self.log_text)

    PART_COLUMNS = (("卷标", 190), ("序号", 46), ("文件系统", 72), ("标识", 42), ("起始柱面", 70), ("磁头", 42),
                    ("扇区", 42), ("终止柱面", 70), ("磁头", 42), ("扇区", 42), ("容量", 84), ("属性", 56))

    def _params_page(self):
        page = QSplitter(Qt.Orientation.Vertical)
        page.setChildrenCollapsible(False)
        table = self.part_table = QTableWidget(0, len(self.PART_COLUMNS))
        table.setHorizontalHeaderLabels([c[0] for c in self.PART_COLUMNS])
        table.verticalHeader().hide()
        table.verticalHeader().setMinimumSectionSize(10)
        table.verticalHeader().setDefaultSectionSize(table.fontMetrics().height() + 5)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setAlternatingRowColors(True)
        table.horizontalHeader().setHighlightSections(False)
        for i, (_title, width) in enumerate(self.PART_COLUMNS):
            table.setColumnWidth(i, width)
        table.horizontalHeader().setStretchLastSection(True)
        table.currentCellChanged.connect(lambda row, *_: self._table_select(row))
        table.cellDoubleClicked.connect(lambda row, _c: None if self.busy else self.browse_partition(row))
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(self._table_menu)
        page.addWidget(table)
        self.param_area = QScrollArea()
        self.param_area.setObjectName("params")
        self.param_area.setWidgetResizable(True)
        self.param_area.setFrameShape(QFrame.Shape.NoFrame)
        page.addWidget(self.param_area)
        page.setStretchFactor(1, 1)
        page.setSizes([150, 420])
        return page

    def _files_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(3)
        row = QHBoxLayout()
        row.addWidget(QLabel("搜索"))
        self.search_entry.setPlaceholderText("文件名或路径")
        self.search_entry.setClearButtonEnabled(True)
        self.search_entry.setMaximumWidth(240)
        row.addWidget(self.search_entry)
        row.addSpacing(8)
        row.addWidget(QLabel("状态"))
        row.addWidget(self.status_combo)
        row.addStretch()
        self.check_buttons = []
        for text, slot in (("全部勾选", lambda: self.check_all(True)), ("取消勾选", lambda: self.check_all(False)),
                           ("恢复勾选文件…", self.recover)):
            button = QPushButton(text)
            button.clicked.connect(lambda _=False, f=slot: f())
            row.addWidget(button)
            self.check_buttons.append(button)
        layout.addLayout(row)

        path_row = QHBoxLayout()
        path_row.setSpacing(6)
        self.up_button = QToolButton()
        self.up_button.setObjectName("up")
        self.up_button.setText("↑ 上级")
        self.up_button.clicked.connect(lambda _=False: self.go_up())
        path_row.addWidget(self.up_button)
        self.path_label = QLabel()
        self.path_label.setTextFormat(Qt.TextFormat.PlainText)
        self.path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        path_row.addWidget(self.path_label, 1)
        layout.addLayout(path_row)

        split = QSplitter(Qt.Orientation.Vertical)
        split.setObjectName("fileSplit")
        split.setHandleWidth(7)
        self.file_split = split
        layout.addWidget(split, 1)
        self.model = FileModel(lambda: self.checked, self.set_checked, self._meta_of)
        self.files = FileView(self.model)
        self.files.spacePressed.connect(self._toggle_selected)
        self.files.menuRequested.connect(self._files_menu)
        self.files.previewRequested.connect(self.show_preview)
        self.files.horizontalHeader().sectionClicked.connect(lambda i: self.sort_by(FileModel.COLUMNS[i][0]))
        split.addWidget(self.files)
        self.preview = Notebook()
        info = QWidget()
        info_layout = QHBoxLayout(info)
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.setSpacing(0)
        self.preview_info = QLabel()
        self.preview_info.setObjectName("previewInfo")
        self.preview_info.setTextFormat(Qt.TextFormat.PlainText)
        self.preview_info.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.preview_info.setWordWrap(True)
        self.preview_info.setFixedWidth(230)
        self.preview_view = QLabel()
        self.preview_view.setObjectName("previewView")
        self.preview_view.setTextFormat(Qt.TextFormat.PlainText)
        self.preview_view.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_view.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        info_layout.addWidget(self.preview_info)
        info_layout.addWidget(self.preview_view, 1)
        self.preview.addTab(info, "预览")
        self.preview_text, self.preview_hex = self._mono(), self._mono()
        self._hex_highlights = [HexHighlighter(self.preview_hex.document())]
        self.preview.addTab(self.preview_text, "文本")
        self.preview.addTab(self.preview_hex, "十六进制")
        self.preview.setMinimumHeight(110)
        split.addWidget(self.preview)
        split.setStretchFactor(0, 1)
        split.setSizes([330, 190])
        split.setCollapsible(0, False)
        split.setCollapsible(1, True)  # 预览区向下拖到底即收起，再向上拖回来
        split.handle(1).setToolTip("拖动调整预览高度，拖到底部收起")
        self.search_entry.textChanged.connect(lambda _t: self._search_changed())
        self.status_combo.currentTextChanged.connect(lambda _t: self.refresh_list())
        return page

    def _search_changed(self):
        if len(self.items) > DEBOUNCE_ITEMS:
            self._search_timer.start()
        else:
            self.refresh_list()

    def _mono(self) -> QPlainTextEdit:
        widget = QPlainTextEdit()
        widget.setReadOnly(True)
        widget.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        widget.setStyleSheet('font-family: Consolas, "Microsoft YaHei UI"; font-size: 10pt;')
        return widget

    def _sector_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(6, 6, 6, 4)
        row = QHBoxLayout()
        row.addWidget(QLabel("扇区号 (LBA)"))
        self.lba_entry.setFixedWidth(130)
        self.lba_entry.returnPressed.connect(self.read_sector)
        row.addWidget(self.lba_entry)
        self.sector_buttons = []
        for text, slot in (("跳转", self.read_sector), ("上一扇区", lambda: self.step_sector(-1)),
                           ("下一扇区", lambda: self.step_sector(1))):
            button = QPushButton(text)
            button.clicked.connect(lambda _=False, f=slot: f())
            row.addWidget(button)
            self.sector_buttons.append(button)
        row.addStretch()
        note = QLabel("只读 · 每扇区 512 字节")
        note.setObjectName("note")
        row.addWidget(note)
        layout.addLayout(row)
        self.sector_text = self._mono()
        self._hex_highlights.append(HexHighlighter(self.sector_text.document()))
        layout.addWidget(self.sector_text, 1)
        return page

    def _build_status(self):
        bar = self.statusBar()
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        bar.addWidget(self.status_label, 1)
        self.hint_label.setObjectName("mode")  # 当前数据源能否写入
        self.hint_label.setTextFormat(Qt.TextFormat.PlainText)
        for label in (self.counter_label, self.hint_label, self.output_label):
            bar.addPermanentWidget(label)
        self.progress_bar = QProgressBar()
        self.progress_bar.setFixedWidth(120)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0)
        bar.addPermanentWidget(self.progress_bar)
        self._show_output("")

    # ---------------------------------------------------------------- 应用逻辑的界面接口
    def emit_task_event(self, kind: str, payload, done):
        self.taskEvent.emit(kind, payload, done)

    def set_title(self, text: str):
        self.setWindowTitle(text)

    def start_progress(self):
        self.progress_bar.setRange(0, 0)
        self.progress_bar.show()

    def show_progress(self, current, total):
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(int(current * 1000 / max(total, 1)))
        self.progress_bar.show()

    def reset_progress(self):
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0)

    def set_stop_enabled(self, enabled: bool):
        self.stop_button.setEnabled(enabled)

    def stop_enabled(self) -> bool:
        return self.stop_button.isEnabled()

    def restore_highlight(self):
        """忙碌期间点过树或分区表时高亮已移走而选中对象没变，这里拨回来。"""
        self.sync_tree(scroll=False)
        self.sync_table()

    def show_files_tab(self):
        self.notebook.setCurrentWidget(self.files_tab)

    def show_sector_tab(self):
        self.notebook.setCurrentWidget(self.sector_tab)

    def show_params_tab(self):
        self.notebook.setCurrentWidget(self.params_tab)

    def show_sector_dump(self, text: str):
        self.sector_text.setPlainText(text)

    def show_preview_info(self, text: str):
        self.preview_info.setText(text)

    def show_preview_message(self, text: str):
        self.preview_view.setText(text)

    # ---------------------------------------------------------------- 日志与任务
    def set_log_visible(self, visible: bool):
        self.log_visible.set(visible)
        self.log_text.setVisible(visible)

    def log(self, text: str):
        if text.startswith(("警告", "错误")):  # 日志默认收起，有问题时自动展开
            self.set_log_visible(True)
        self.log_text.appendPlainText(f"{time.strftime('%H:%M:%S')}  {text}")

    def _start(self, function) -> Task:
        task = Task(function)
        self._tasks.add(task)
        task.finished.connect(self._reap)
        task.start()
        return task

    def _reap(self):
        self._tasks -= {t for t in self._tasks if t.isFinished()}

    def _on_task_event(self, kind: str, payload, done):
        if self.closing:
            return
        try:
            self._handle(kind, payload, done)
        except Exception as exc:  # done() 等出错也要上报
            self._task_failed(exc)

    def closeEvent(self, event):
        if self.may_close():
            event.accept()
        else:
            event.ignore()

    # ---------------------------------------------------------------- 拖放
    @staticmethod
    def _dropped_file(mime) -> str:
        for url in mime.urls() if mime.hasUrls() else ():
            if url.isLocalFile():
                return os.path.normpath(url.toLocalFile())
        return ""

    def dragEnterEvent(self, event):
        if self._dropped_file(event.mimeData()) and not self.busy and QApplication.activeModalWidget() is None:
            event.acceptProposedAction()

    def dropEvent(self, event):
        path = self._dropped_file(event.mimeData())
        if not path or QApplication.activeModalWidget() is not None or self.busy_blocked():
            return
        event.acceptProposedAction()
        QTimer.singleShot(0, lambda: self.open_image(path))  # 先结束拖放，再弹可能的错误框

    # ---------------------------------------------------------------- 工具状态
    def update_tool_state(self):
        writable = self.compute_write_state()
        for action in self.write_actions:
            action.setEnabled(writable)
        ready = not self.busy and self.source is not None
        enabled = {"recover": ready, "scan": ready, "analyze": ready, "stop": False,
                   **{k: writable for k in self.WRITE_KEYS}}
        for key, button in self.toolbar_buttons.items():
            button.setEnabled(enabled.get(key, not self.busy))
            button.setToolTip(self.tooltip_text(key))
        for button in self.arrow_buttons:
            button.setEnabled(not self.busy and bool(self.disk_targets()))
        title, text = self.source_mode()
        self.write_hint.set(self.write_reason[0] or title)
        self.hint_label.setToolTip("\n".join(t for t in (title, text, self.write_reason[1]) if t))

    # ---------------------------------------------------------------- 盘符卷
    # ---------------------------------------------------------------- 读取目录
    # ---------------------------------------------------------------- 写到别处之前
    def tooltip_text(self, key: str) -> str:
        button = self.toolbar_buttons[key]
        if button.isEnabled():
            if key == "analyze":
                return "分析分区表并扫描丢失的 FAT32 分区（只读；整盘扫描可能较慢，可随时停止）。"
            return ""
        if key in self.WRITE_KEYS:
            return self.write_reason[1]
        if key == "stop":
            return "当前没有可停止的任务。"
        return "任务进行中。" if self.busy else "请先打开磁盘镜像或磁盘。"

    def search_partitions(self):
        """工具栏“搜索分区”：本次分析一定扫描丢失分区，菜单里的勾选保持原样。"""
        if self.busy:
            return
        previous = self.scan_lost.get()
        self.scan_lost.set(True)
        try:
            self.analyze()  # 开始时即读取该开关
        finally:
            self.scan_lost.set(previous)

    def about_app(self):
        box = prompts._box(QMessageBox.Icon.NoIcon, "关于", f"{APP_TITLE}\n\n分区识别、文件浏览与数据恢复。\n"
                          "应用标志与图标为本项目原创绘制。", self, [(QMessageBox.StandardButton.Ok, "确定")])
        box.setIconPixmap(icons.pixmap("app", 72))
        box.exec()

    # ---------------------------------------------------------------- 磁盘列表与树
    def refresh_disks(self):
        """后台列出本机磁盘（只取设备信息，不读取任何盘内容）。"""
        if self.disk_state == "loading":
            return
        self.disk_state, self.disk_message = "loading", ""
        backend = self.device_backend()
        emit = self.taskEvent.emit

        def body():
            try:
                result = rawdisk.list_disks(backend), None
            except Exception as exc:  # 权限不足等：在树上如实提示
                result = [], exc
            emit("disks", result, None)

        self.rebuild_tree(keep_dirs=True)
        self._start(body)

    def rebuild_tree(self, dirs: list | None = None, keep_dirs: bool = False):
        if dirs is not None:
            self.dirs = sorted(dirs, key=str.lower)
        elif not keep_dirs:
            self.dirs = []
        if dirs is not None or not keep_dirs:
            self._dir_index = self._index_dirs(self.dirs)
        tree = self.tree
        tree.setUpdatesEnabled(False)
        tree.clear()
        self.node_filter, self._nodes, self._lazy_dirs = {}, {}, {}
        bold = QFont(tree.font())
        bold.setBold(True)
        fmt = fmt_size
        expanded = []

        def add(parent, text, value, icon=None, open_=True):
            node, item = self._new_node(text, value, icon)
            tree.addTopLevelItem(item) if parent is None else self._nodes[parent].addChild(item)
            if open_:
                expanded.append(item)
            return node

        def style(node, color=None):
            self._nodes[node].setFont(0, bold)
            if color:
                self._nodes[node].setForeground(0, QBrush(QColor(color)))

        current = None
        if self.disk_state != "idle" or self.disks:
            top = add(None, "本机磁盘", ("root", None), "disk")
            style(top)
            if self.disk_state == "loading":
                add(top, "正在列出磁盘…", ("root", None))
            elif self.disk_message:
                add(top, self.disk_message, ("root", None))
            for d in self.disks:
                text = f"磁盘{d.number}: {d.model or '未知'} ({fmt(d.size)})  {d.bus_type}  {' '.join(d.volumes)}"
                node = add(top, text.strip(), ("disk", d), "usb" if d.bus_type == "USB" else "disk")
                if self.is_device and self.image and self.image.lower() == d.device_path.lower():
                    current = node
                for letter in d.volumes:
                    child = add(node, f"按盘符打开 {letter}", ("volume", letter), "partition")
                    if current is None and self.volume_letter == letter:
                        current = child
                        self._nodes[child].setText(0, f"盘符卷 {letter}（当前）")
        for path in self.opened_images:
            if path != self.image:
                add(None, f"镜像  {Path(path).name}（点击打开）", ("image", path), "open_image")
        if self.image:
            if current is None:
                kind = "磁盘" if self.is_device else "磁盘镜像"
                current = add(None, f"{kind}  {self.image_title}", ("source", None),
                              "disk" if self.is_device else "open_image")
            else:
                self.node_filter[current] = ("source", None)
            style(current)
            self._tree_partitions(current, add, style)
        for item in expanded:
            item.setExpanded(True)
        tree.setUpdatesEnabled(True)
        if self.image:
            self.sync_tree()
        self._fit_tree()

    def _new_node(self, text: str, value: tuple, icon=None):
        node = len(self._nodes) + 1
        item = QTreeWidgetItem([text])
        item.setData(0, Qt.ItemDataRole.UserRole, node)
        item.setToolTip(0, text)
        if icon:
            item.setIcon(0, icons.icon(icon, 18))
        self._nodes[node], self.node_filter[node] = item, value
        return node, item

    @staticmethod
    def _index_dirs(dirs: list) -> dict:
        index: dict = {}
        for d in dirs:
            path = ""
            for name in d.strip("/").split("/"):  # 缺失的上级目录一并补上
                parent, path = path, f"{path}/{name}"
                index.setdefault(parent, {}).setdefault(name, path)
        return index

    def _add_dirs(self, item: QTreeWidgetItem, path: str, everything: bool):
        """给 item 挂上 path 的子目录；everything 为假时只建一层，更深的展开时再建。"""
        stack = [(item, path)]
        while stack:
            parent, parent_path = stack.pop()
            children = []
            for name, child_path in self._dir_index.get(parent_path, {}).items():
                node, child = self._new_node(name, ("dir", child_path), "folder")
                children.append(child)
                if child_path in self._dir_index:
                    if everything:
                        stack.append((child, child_path))
                    else:
                        self._lazy_dirs[node] = child_path
                        child.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
            parent.addChildren(children)

    def _fill_dir(self, item: QTreeWidgetItem):
        path = self._lazy_dirs.pop(item.data(0, Qt.ItemDataRole.UserRole), None)
        if path is not None:
            item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.DontShowIndicatorWhenChildless)
            self._add_dirs(item, path, False)

    def _find_node(self, value):
        return next((n for n, v in self.node_filter.items() if v == value), None)

    def node_for(self, value):
        node = self._find_node(value)
        if node is None and value[0] == "dir" and self._lazy_dirs:
            path = ""
            for name in value[1].strip("/").split("/")[:-1]:  # 把祖先节点逐层建出来
                path = f"{path}/{name}"
                parent = self._find_node(("dir", path))
                if parent is None:
                    return None
                self._fill_dir(self._nodes[parent])
            node = self._find_node(value)
        return node

    def _fit_tree(self):
        """默认把树栏加宽到节点名显示完整（最多占 42%）；用户拖过分隔条后不再自动调整。"""
        tree, split = self.tree, self.body
        total = sum(split.sizes())
        if self._tree_dragged or total <= 0:
            return
        need = (tree.sizeHintForColumn(0) + 2 * tree.frameWidth() + tree.verticalScrollBar().sizeHint().width() + 4)
        width = min(need, total * 42 // 100)
        if width > split.sizes()[0]:
            split.setSizes([width, total - width])

    def _tree_partitions(self, current, add, style):
        fmt = fmt_size
        for segment in disk_segments(self.partitions, self.source.size) if self.partitions else []:
            if segment.kind == "free":
                add(current, f"未分配  [{fmt(segment.size)}]", ("free", segment.index), "free")
                continue
            i, p = segment.index, self.partitions[segment.index]
            label = p.volume_label.strip() or "分区"  # 与分区条、分区表一致
            node = add(current, f"{label}({i})  [{p.type_name}, {fmt(p.size_bytes)}]", ("part", i), "partition")
            style(node, FS_COLORS.get(p.type_name, OTHER_COLOR))
            if i != self.current_part:
                continue
            self._add_dirs(self._nodes[node], "", len(self.dirs) <= EAGER_DIRS)
        if self.carved:
            top = add(current, f"深度扫描结果 ({len(self.carved)})", ("carve", None), "scan")
            counts: dict = {}
            for c in self.carved:
                counts[c.kind] = counts.get(c.kind, 0) + 1
            for kind in sorted(counts):
                add(top, f"{kind} ({counts[kind]})", ("carve", kind), "file")

    def node_item(self, value) -> QTreeWidgetItem | None:
        node = self.node_for(value)
        return self._nodes.get(node)

    def sync_tree(self, scroll: bool = True):
        """让树的选中项反映当前状态；不因此触发读取。"""
        kind, value = self.view
        node = None
        if self.selected and (self.selected[0] == "free" or self.selected[1] != self.current_part):
            node = self.node_for(self.selected)
        if node is None:
            if kind == "carve":
                node = self.node_for(("carve", value))
            elif self.selected is None:
                node = self.node_for(("source", None))
            elif value != "/":
                node = self.node_for(("dir", value))
            else:
                node = self.node_for(("part", self.current_part))
        if node is None:
            node = self.node_for(("source", None))
        if node is None:
            self.tree.setCurrentItem(None)
            self.tree.clearSelection()
            return
        self.tree.setCurrentItem(self._nodes[node])
        if scroll:
            self.tree.scrollToItem(self._nodes[node])

    def activate_node(self, item: QTreeWidgetItem):
        """用户在树上选了一个节点。"""
        node = item.data(0, Qt.ItemDataRole.UserRole)
        if node not in self.node_filter or self.busy:
            return
        kind, value = self.node_filter[node]
        if kind == "root":
            return
        if kind == "disk":
            self.open_listed_disk(value)
        elif kind == "volume":
            self.open_volume(value)
        elif kind == "image":
            self.open_image(value)
        elif kind in ("source", "free"):
            self.selected = None if kind == "source" else (kind, value)
            self.draw_map()
            self.show_params()
        else:
            if kind == "part":
                self.selected = (kind, value)
                self.draw_map()
                self.show_params()
                if value != self.current_part:
                    self.load_partition(value)
                    return
                self.view = ("fs", "/")
            else:
                self.select_view(kind)
                self.view = ("fs", value) if kind == "dir" else ("carve", value)
                self.notebook.select(self.files_tab)
            self.refresh_list()

    # ---------------------------------------------------------------- 分区条与参数
    def draw_map(self):
        self.scheme_label.setText(self.scheme_text())
        self.disk_info.setText(self.disk_summary())
        if self.source is None:
            self.segments = []
            self.map.set_data([], None)
            return
        self.segments = disk_segments(self.partitions, self.source.size)
        data = []
        for segment in self.segments:
            color = used = None
            if segment.kind == "part":
                p = self.partitions[segment.index]
                color = fs_color(p.type_name)
                bytes_used = self.fs_info.get(segment.index, {}).get("used_bytes")
                if bytes_used and p.size_bytes:
                    used = bytes_used / p.size_bytes
            data.append((segment, self.segment_lines(segment), color, used))
        self.map.set_data(data, self.selected)

    def fill_part_table(self):
        table = self.part_table
        table.blockSignals(True)
        table.setRowCount(len(self.partitions))
        bold = QFont(table.font())
        bold.setBold(True)
        for i, p in enumerate(self.partitions):
            entry = self.entries.get(p.offset_bytes)
            flag = f"{entry.mbr_type:02X}" if entry and entry.mbr_type is not None else ""
            attrs = ["活动"] if p.bootable else []
            if entry and entry.attributes:
                attrs.append(f"0x{entry.attributes:X}")
            start = p.offset_bytes // 512
            end = start + max(p.size_bytes // 512, 1) - 1
            values = (f"{p.volume_label.strip() or '分区'}({i})", i, p.type_name, flag, *chs(start), *chs(end),
                      fmt_size(p.size_bytes), " ".join(attrs))
            for column, value in enumerate(values):
                cell = QTableWidgetItem(str(value))
                if column == 0:
                    cell.setFont(bold)
                    cell.setIcon(icons.icon("partition", 18))
                    cell.setForeground(QColor(FS_COLORS.get(p.type_name, OTHER_COLOR)))
                elif column == 10:
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                else:
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    if 4 <= column <= 6:
                        cell.setForeground(QColor("#a3089a"))
                    elif 7 <= column <= 9:
                        cell.setForeground(QColor("#a00d0d"))
                table.setItem(i, column, cell)
        table.blockSignals(False)

    def show_params(self):
        body = QWidget()
        body.setObjectName("paramsBody")
        grid = QGridLayout(body)
        grid.setContentsMargins(8, 6, 12, 8)
        grid.setVerticalSpacing(1)
        grid.setHorizontalSpacing(10)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        grid.setColumnMinimumWidth(0, 110)
        line, short = 0, []

        def label(text, name):
            widget = QLabel(text)
            widget.setTextFormat(Qt.TextFormat.PlainText)
            widget.setObjectName(name)
            if name == "value":
                widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            return widget

        def flush():
            nonlocal line
            for i in range(0, len(short), 2):
                for column, pair in zip((0, 2), short[i:i + 2]):
                    grid.addWidget(label(pair[0] + ":", "key"), line, column)
                    grid.addWidget(label(pair[1], "value"), line, column + 1, Qt.AlignmentFlag.AlignRight)
                line += 1
            short.clear()

        def rule():
            nonlocal line
            frame = QFrame()
            frame.setObjectName("rule")
            grid.addWidget(frame, line, 0, 1, 4)
            grid.setRowMinimumHeight(line, 9)
            line += 1

        rows = self.parameters()
        groups = 0
        for row in rows:
            if row is None:
                flush()
                if groups == 0:
                    line = self._usage_row(grid, line)
                groups += 1
                rule()
            elif len(row[1]) <= 24:
                short.append(row)
            else:
                flush()
                grid.addWidget(label(row[0] + ":", "key"), line, 0)
                value = label(row[1], "value")
                value.setWordWrap(True)
                grid.addWidget(value, line, 1, 1, 3)
                line += 1
        flush()
        if rows:
            if groups == 0:
                line = self._usage_row(grid, line)
            rule()
            note = label(f"表中柱面/磁头/扇区按 {CHS_HEADS} 磁头 × {CHS_SECTORS} 扇区由扇区号换算。", "note")
            grid.addWidget(note, line, 0, 1, 4)
            line += 1
        else:
            hint = label("打开磁盘镜像或磁盘后，这里显示分区与文件系统参数。", "note")
            grid.addWidget(hint, line, 0, 1, 4, Qt.AlignmentFlag.AlignCenter)
            line += 1
        grid.setRowStretch(line, 1)
        self.param_area.setWidget(body)  # 旧内容由 QScrollArea 释放
        self.sync_table()

    def sync_table(self):
        table = self.part_table
        table.blockSignals(True)
        if self.selected and self.selected[0] == "part" and self.selected[1] < table.rowCount():
            table.selectRow(self.selected[1])
        else:
            table.setCurrentCell(-1, -1)
            table.clearSelection()
        table.blockSignals(False)

    def _usage_row(self, grid, line: int) -> int:
        """选中分区时给出“分析”按钮与空间分配条（读得到分配信息才填色）。"""
        if not (self.selected and self.selected[0] == "part" and self.selected[1] < len(self.partitions)):
            return line
        button = QPushButton("分析")
        button.setToolTip("重新分析分区结构 (F5)")
        button.setEnabled(not self.busy)
        button.clicked.connect(lambda _=False: self.analyze())
        grid.addWidget(button, line, 0)
        info = self.fs_info.get(self.selected[1], {})
        size = self.partitions[self.selected[1]].size_bytes
        holder = QWidget()
        layout = QHBoxLayout(holder)
        layout.setContentsMargins(0, 6, 0, 2)
        layout.addWidget(QLabel("数据分配情况图："))
        used = info.get("used_bytes")
        bar = QProgressBar()
        bar.setRange(0, 1000)
        bar.setValue(int(used * 1000 / size) if used is not None and size else 0)
        bar.setTextVisible(False)
        bar.setStyleSheet("QProgressBar { max-height: 16px; min-height: 16px; background: #e4f6ff; }"
                          "QProgressBar::chunk { background: #2f7ad9; }")
        layout.addWidget(bar, 1)
        layout.addWidget(QLabel(f"已用 {used * 100 / size:.1f}%" if used is not None and size else "无法读取分配信息"))
        grid.addWidget(holder, line, 1, 1, 3)
        return line + 1

    def _table_select(self, row: int):
        if 0 <= row < len(self.partitions) and self.selected != ("part", row) and not self.busy:
            self.select_target("part", row)

    # ---------------------------------------------------------------- 文件列表
    def _meta_of(self, key: str) -> tuple:
        """(属性, 修改时间)；引擎没有提供时为 ("", None)。"""
        return self.volume.meta.get(key, ("", None)) if self.volume is not None else ("", None)

    def visible_items(self) -> list:
        key = self.sort_key
        if (key == "name" and not self.sort_desc and self.view == ("fs", "/") and not self.search.get().strip()
                and self.status_filter.get() == "全部" and len(self.items) > DEBOUNCE_ITEMS):
            return sorted(self.items, key=lambda i: i.name.lower())  # 载入时已排好，近似只剩取键成本
        if key not in ("attr", "mtime"):
            return super().visible_items()
        self.sort_key = "name"  # 过滤沿用通用逻辑，再按属性/时间排序
        try:
            items = super().visible_items()
        finally:
            self.sort_key = key
        oldest = datetime.min.replace(tzinfo=timezone.utc)
        value = ((lambda i: self._meta_of(i.key)[0]) if key == "attr"
                 else (lambda i: self._meta_of(i.key)[1] or oldest))
        return sorted(items, key=value, reverse=self.sort_desc)

    def go_up(self):
        kind, value = self.view
        if self.busy:
            return
        if kind == "carve":
            self.view = ("carve", None)
        else:
            self.view = ("fs", value.rstrip("/").rpartition("/")[0] or "/")
        self.refresh_list()
        self.sync_tree()

    def _update_columns(self):
        """属性、修改时间只在引擎给得出时显示；路径栏跟随当前目录。"""
        kind, value = self.view
        meta = self.volume.meta.values() if self.volume is not None and kind == "fs" else ()
        for index, column in enumerate(c[0] for c in FileModel.COLUMNS):
            if column in ("attr", "mtime"):
                slot = 0 if column == "attr" else 1
                self.files.setColumnHidden(index, not any(m[slot] for m in meta))
        if kind == "carve":
            self.path_label.setText("当前位置：深度扫描结果" + (f" / {value}" if value else ""))
            self.up_button.setEnabled(value is not None)
        else:
            self.path_label.setText(f"当前位置：{value}（含子目录）" if self.volume is not None else "当前位置：—")
            self.up_button.setEnabled(value != "/")

    def refresh_list(self):
        self._update_columns()
        items = self.visible_items()
        self.rows = dict(enumerate(items))
        self.model.reset_items(items)
        header = self.files.horizontalHeader()
        header.setSortIndicatorShown(True)
        header.setSortIndicator(next(i for i, c in enumerate(FileModel.COLUMNS) if c[0] == self.sort_key),
                                Qt.SortOrder.DescendingOrder if self.sort_desc else Qt.SortOrder.AscendingOrder)
        self.update_counter()
        self.clear_preview()

    def update_counter(self):
        count = total = 0
        for group in (self.items, self.carved) if self.checked else ():
            for item in group:
                if item.key in self.checked:
                    count += 1
                    total += item.size
        self.counter.set(f"列表 {len(self.rows)} 项 · 已勾选 {count} 项（{fmt_size(total)}）")

    def _apply_checks(self, items, value: bool):
        keys = [i.key for i in items]
        self.checked.update(keys) if value else self.checked.difference_update(keys)
        self.model.checks_changed()
        self.update_counter()

    def set_checked(self, row: int, value: bool):
        item = self.rows.get(row)
        if item is None:  # 列表已刷新（如右键菜单打开期间任务完成）
            return
        self.checked.add(item.key) if value else self.checked.discard(item.key)
        self.model.checks_changed(row, row)
        self.update_counter()

    def check_all(self, value: bool):
        self._apply_checks(self.rows.values(), value)

    def check_under(self, value: tuple, checked: bool):
        """勾选/取消某目录或扫描类型下的全部文件（不受搜索和状态过滤影响）。"""
        kind, what = value
        if kind == "carve":
            items = [i for i in self.carved if what is None or i.kind == what]
        else:
            prefix = what.rstrip("/") + "/"
            items = [i for i in self.items if (i.folder.rstrip("/") + "/").startswith(prefix)]
        self._apply_checks(items, checked)

    def _toggle_selected(self):
        rows = self.files.selected_rows()
        if not rows:
            return
        add = [self.rows[r] for r in rows if self.rows[r].key not in self.checked]
        remove = [self.rows[r] for r in rows if self.rows[r].key in self.checked]
        self.checked.update(i.key for i in add)
        self.checked.difference_update(i.key for i in remove)
        self.model.checks_changed()
        self.update_counter()

    # ---------------------------------------------------------------- 预览
    def clear_preview(self):
        self.preview_info.setText("")
        self.preview_view.setPixmap(QPixmap())
        self.preview_view.setText("选中文件后在此预览")
        self.preview_text.setPlainText("")
        self.preview_hex.setPlainText("")

    def _selected_item(self):
        rows = self.files.selected_rows()
        return self.rows.get(min(rows)) if rows else None

    def render_preview(self, data: bytes | None, error: Exception | None):
        if error is not None:
            self.preview_view.setText(f"读取失败：{error}")
            return
        self.preview_hex.setPlainText(dr.format_hex_dump(data[:4096]))
        sample = data[:64 * 1024]
        text = None
        if b"\x00" not in sample:
            for encoding in ("utf-8", "gbk"):
                try:
                    text = sample.decode(encoding)
                    break
                except UnicodeDecodeError:
                    pass
        self.preview_text.setPlainText(text if text is not None else "（二进制内容，请查看“十六进制”页）")
        if data.startswith((b"\x89PNG", b"GIF8", b"\xff\xd8\xff", b"BM")):
            picture = QPixmap()
            if not picture.loadFromData(data):
                self.preview_view.setText("图片数据已损坏，无法显示")
                return
            room = self.preview_view.size().expandedTo(QSize(240, 120))
            if picture.width() > room.width() or picture.height() > room.height():
                picture = picture.scaled(room, Qt.AspectRatioMode.KeepAspectRatio,
                                         Qt.TransformationMode.SmoothTransformation)
            self.preview_view.setPixmap(picture)
        elif text is not None:
            self.preview_view.setText(text[:600])
        else:
            self.preview_view.setText("此类型不支持图形预览\n（支持图片和文本）")

    # ---------------------------------------------------------------- 右键菜单
    def menu_entries(self, kind: str, value=None) -> list:
        """右键菜单内容：[(文字, 回调, 是否可用) 或 None]。非文件列表的项由应用逻辑给出。"""
        if kind != "files":
            return super().menu_entries(kind, value)
        idle = not self.busy
        ready = idle and self.source is not None
        listing = self.model.items
        rows = self.files.selected_rows()
        chosen = [self.rows[r] for r in rows]

        def current() -> bool:  # 菜单打开期间列表可能已刷新
            return self.model.items is listing

        def mark(flag):
            if current():
                self._apply_checks(chosen, flag)

        return [("恢复选中文件…", lambda: self.recover(chosen if current() else []), ready and bool(chosen)),
                ("恢复已勾选文件…", self.recover, ready), None,
                ("勾选选中项", lambda: mark(True), bool(chosen)),
                ("取消勾选选中项", lambda: mark(False), bool(chosen)),
                ("全部勾选", lambda: self.check_all(True), bool(self.rows)),
                ("全部取消", lambda: self.check_all(False), bool(self.rows)), None,
                ("导出文件清单 (CSV)…", self.export_list, bool(self.rows)),
                ("设置恢复输出目录…", self.pick_output, idle)]

    def build_menu(self, entries) -> QMenu:
        if self.context_menu is not None:
            self.context_menu.deleteLater()
        menu = self.context_menu = QMenu(self)
        for entry in entries:
            if entry is None:
                menu.addSeparator()
            else:
                label, command, enabled = entry
                action = menu.addAction(label)
                action.setEnabled(bool(enabled))
                action.triggered.connect(lambda _=False, f=command: f())
        return menu

    def popup(self, entries, position):
        self.build_menu(entries).exec(position)

    def _map_menu(self, segment, position):
        if not self.busy:
            self.select_target(segment.kind, segment.index)
            self.popup(self.menu_entries(segment.kind, segment.index), position)

    def _table_menu(self, point):
        row = self.part_table.rowAt(point.y())
        if row >= 0 and not self.busy:
            self.select_target("part", row)
            self.popup(self.menu_entries("part", row), self.part_table.viewport().mapToGlobal(point))

    def _tree_menu(self, item, position):
        node = item.data(0, Qt.ItemDataRole.UserRole)
        if node not in self.node_filter or self.busy:
            return
        self.tree.setCurrentItem(item)  # 右键只选中，不读取
        kind, value = self.node_filter[node]
        if kind in ("part", "free", "source", "carve", "dir"):
            if kind in ("part", "free"):
                self.selected = (kind, value)
            elif kind == "dir":
                self.selected = ("part", self.current_part)
            else:
                self.selected = None
            self.draw_map()
            self.show_params()
        self.popup(self.menu_entries(kind, value), position)

    def _files_menu(self, row: int, position):
        if self.busy:
            return
        if row not in self.files.selected_rows():
            blocked = self.files.blockSignals(True)  # 预览任务会让菜单项全部变灰，菜单关掉后再读
            try:
                self.files.selectRow(row)
            finally:
                self.files.blockSignals(blocked)
        self.popup(self.menu_entries("files"), position)
        if not self.busy:  # 右键选中时没有读预览，菜单关掉后补上
            self.show_preview()

    # ---------------------------------------------------------------- 对话框
    def find_duplicates(self):
        if self.busy_blocked():
            return
        if self.dedup_dialog is not None:
            self.dedup_dialog.close()
            self.dedup_dialog.deleteLater()
        dialog = self.dedup_dialog = DedupDialog(self)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.show()

    def ask_form(self, title: str, fields) -> dict | None:
        dialog = FormDialog(self, title, fields)
        return dialog.values() if dialog.exec() else None

    def show_device_dialog(self, disks):
        self.disks = list(disks)
        if self.disk_state != "loading":
            self.disk_state, self.disk_message = "ready", ""
        self.rebuild_tree(keep_dirs=True)
        self.update_tool_state()
        if not disks:
            prompts.messagebox.showinfo("没有磁盘", "没有发现可读取的磁盘或 U 盘。")
            return
        if self.device_dialog is not None:
            self.device_dialog.close()
        dialog = self.device_dialog = DeviceDialog(self, disks)
        dialog.on_choose = self.open_device
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.show()

    def raid_wizard(self):
        if self.busy:
            return
        if self.raid_dialog is not None:
            self.raid_dialog.close()
            self.raid_dialog.deleteLater()
        dialog = self.raid_dialog = RaidDialog(self, self.open_raid)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)  # 显示前设置才生效
        dialog.show()


def _report_crash(kind, value, tb):
    """pythonw 没有控制台：未捕获的异常弹窗显示。"""
    text = "".join(traceback.format_exception(kind, value, tb))
    if sys.stderr:
        sys.stderr.write(text)
    prompts.messagebox.showerror("程序内部错误", text[-2000:])


def main(argv: list | None = None):
    argv = sys.argv if argv is None else argv
    if sys.platform == "win32":  # 任务栏按本程序归组并显示自己的图标，而不是 pythonw
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("DiskRecoveryWorkbench.Qt")
    app = QApplication(argv[:1])
    theme.apply(app)
    app.setWindowIcon(icons.app_icon())
    sys.excepthook = _report_crash
    window = MainWindow(auto_list=True)
    window.show()
    if len(argv) > 1:
        QTimer.singleShot(0, lambda: window.open_image(argv[1]))
    code = app.exec()
    window.shutdown()
    if _stuck:  # 后台读取卡死：不等线程析构，直接结束进程
        os._exit(code)
    sys.exit(code)
