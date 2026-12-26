"""自绘分区条、磁盘树、文件列表模型等控件。"""

from __future__ import annotations

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (QColor, QFont, QFontMetrics, QLinearGradient, QPainter, QPalette, QPen,
                           QSyntaxHighlighter, QTextCharFormat)
from PySide6.QtWidgets import (QApplication, QStyledItemDelegate, QTableView, QTabWidget, QToolTip, QTreeWidget,
                               QWidget)

from ..app.layout import OTHER_COLOR, SELECT_COLOR, segment_widths
from ..app.model import fmt_size

from . import icons

BAR_COLORS = {"NTFS": "#a85a00", "FAT32": "#4a55d8", "exFAT": "#0b8a4d", "ext4": "#96349f"}


def format_time(value) -> str:
    """带时区的时间按本机时区显示；没有或超出范围时留空。"""
    if value is None:
        return ""
    try:
        return value.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


class Notebook(QTabWidget):
    def select(self, widget):
        self.setCurrentWidget(widget)


def _gradient(rect: QRectF, *stops) -> QLinearGradient:
    g = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
    for pos, color in stops:
        g.setColorAt(pos, QColor(color))
    return g


class DiskBar(QWidget):
    """整盘分区条：按容量比例画分区与未分配空间。"""

    clicked = Signal(object)
    doubleClicked = Signal()
    menuRequested = Signal(object, QPoint)

    MIN_WIDTH = 14  # 极小分区只画一条可点的窄块，说明放在悬停提示里
    TEXT_WIDTH = 84

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(self.fontMetrics().height() * 3 + 19)
        self.setMaximumHeight(self.minimumHeight())
        self.setMouseTracking(True)
        self.cells: list = []  # (Segment, QRectF, 三行文字, 颜色, 已用比例)
        self.selected = None
        self.placeholder = ""
        self._data: list = []

    def set_data(self, data, selected):
        """data: [(Segment, 三行文字, 顶条颜色或 None, 已用比例或 None)]"""
        self._data, self.selected = data, selected
        self._layout()
        self.update()

    def _layout(self):
        width = max(self.width() - 4, 1)
        sizes = [d[0].size for d in self._data]
        widths = segment_widths(sizes, width, self.MIN_WIDTH) if sizes else []
        # 分区尽量保证能放下文字：从最宽的段里匀给它们
        need = [self.TEXT_WIDTH if d[0].kind == "part" and d[0].size >= sum(sizes) // 50 else 0
                for d in self._data]
        short = sum(max(n - w, 0) for n, w in zip(need, widths))
        spare = sum(max(w - self.TEXT_WIDTH * 2, 0) for w in widths)
        if short and spare >= short:
            widths = [n if w < n else w - short * max(w - self.TEXT_WIDTH * 2, 0) / spare
                      for n, w in zip(need, widths)]
        x, self.cells = 2.0, []
        for (segment, lines, color, used), w in zip(self._data, widths):
            self.cells.append((segment, QRectF(x, 2, max(w - 2, 2), self.height() - 4), lines, color, used))
            x += w

    def resizeEvent(self, event):
        self._layout()
        super().resizeEvent(event)

    def cell_at(self, point):
        return next((c for c in self.cells if c[1].contains(point)), None)

    def rect_of(self, index: int) -> QRectF:
        return self.cells[index][1]

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.cells:
            box = QRectF(2, 2, self.width() - 4, self.height() - 4)
            p.setPen(QPen(QColor("#a9b0bb"), 1, Qt.PenStyle.DashLine))
            p.setBrush(QColor("#e9ebee"))
            p.drawRoundedRect(box, 5, 5)
            p.setPen(QColor("#6b7686"))
            p.drawText(box, Qt.AlignmentFlag.AlignCenter, self.placeholder)
            return
        bold = QFont(self.font())
        bold.setBold(True)
        p.setFont(bold)
        metrics = QFontMetrics(bold)
        chosen = None
        for segment, box, lines, color, used in self.cells:
            strip = 0 if color is None else 11
            p.save()
            p.setClipRect(box.adjusted(-.5, -.5, .5, .5))
            p.setPen(Qt.PenStyle.NoPen)
            if color is None:
                p.setBrush(_gradient(box, (0, "#f4f5f7"), (1, "#c2c8d2")))
                p.drawRoundedRect(box, 4, 4)
            else:
                body = box.adjusted(0, strip, 0, 0)
                p.setBrush(_gradient(body, (0, "#e4f0ff"), (.22, "#7db2ff"), (.5, "#62a8ff"), (1, "#63f6ff")))
                p.drawRoundedRect(box, 4, 4)
                if used:
                    fill = QRectF(body.left(), body.top(), body.width() * min(used, 1), body.height())
                    p.setBrush(_gradient(body, (0, "#c9dcff"), (.22, "#3f7dfa"), (.5, "#3c8cf5"), (1, "#2bd3f2")))
                    p.drawRect(fill)
                head = QRectF(box.left(), box.top(), box.width(), strip)
                p.setBrush(_gradient(head, (0, QColor(color).lighter(125).name()), (1, color)))
                p.drawRect(head)
            p.restore()
            p.setPen(QPen(QColor("#7d8798" if color is None else "#3b7f9e"), 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(box, 4, 4)
            if box.width() >= 40:
                p.setPen(QColor("#000000"))
                height = metrics.height()
                top = box.top() + strip + (box.height() - strip - height * 3) / 2
                for i, line in enumerate(lines):
                    p.drawText(QRectF(box.left() + 3, top + i * height, box.width() - 6, height),
                               Qt.AlignmentFlag.AlignCenter,
                               metrics.elidedText(line, Qt.TextElideMode.ElideRight, int(box.width() - 6)))
            if self.selected == (segment.kind, segment.index):
                chosen = box
        if chosen is not None:
            p.setPen(QPen(QColor(SELECT_COLOR), 3))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(chosen.adjusted(.5, .5, -.5, -.5), 4, 4)

    def mousePressEvent(self, event):
        cell = self.cell_at(event.position())
        if cell and event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(cell[0])

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.cell_at(event.position()):
            self.doubleClicked.emit()

    def contextMenuEvent(self, event):
        cell = self.cell_at(event.pos().toPointF())
        if cell:
            self.menuRequested.emit(cell[0], event.globalPos())

    def mouseMoveEvent(self, event):
        cell = self.cell_at(event.position())
        if cell:
            QToolTip.showText(event.globalPosition().toPoint(), "\n".join(cell[2]), self)
        else:
            QToolTip.hideText()


class _KeepColor(QStyledItemDelegate):
    """选中行保留分区本身的文字颜色。"""

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.palette.setColor(QPalette.ColorRole.HighlightedText, option.palette.color(QPalette.ColorRole.Text))


class NodeTree(QTreeWidget):
    """只有用户左键点击或键盘移动才发 nodeChosen；右键与程序同步选中都不触发读取。"""

    nodeChosen = Signal(object)
    menuRequested = Signal(object, QPoint)

    def __init__(self):
        super().__init__()
        self.setHeaderHidden(True)
        self.setIndentation(19)
        self.setUniformRowHeights(True)
        self.setExpandsOnDoubleClick(True)
        self.setIconSize(icons.pixmap("folder", 18).deviceIndependentSize().toSize())
        self.header().setStretchLastSection(False)
        self.header().setSectionResizeMode(self.header().ResizeMode.ResizeToContents)
        self.setItemDelegate(_KeepColor(self))
        self.setStyleSheet("QTreeView::item { padding: 0 2px; border-radius: 2px; }"
                           "QTreeView::item:selected { background: #dedcc8; }"
                           "QTreeView::branch:selected { background: #fffff0; }"
                           "QTreeView::item:hover:!selected { background: #f1efdc; }")

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if event.button() != Qt.MouseButton.LeftButton:
            return
        item = self.itemAt(event.position().toPoint())
        # 点在展开框上只展开，不读取
        if item is not None and event.position().x() >= self.visualItemRect(item).left():
            self.nodeChosen.emit(item)

    def keyPressEvent(self, event):
        before = self.currentItem()
        super().keyPressEvent(event)
        item = self.currentItem()
        enter = event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        if item is not None and (item is not before or enter):
            self.nodeChosen.emit(item)

    def contextMenuEvent(self, event):
        item = self.itemAt(event.pos())
        if item is not None:
            self.menuRequested.emit(item, event.globalPos())

    def drawBranches(self, painter, rect, index):
        """经典磁盘工具样式：点状连接线与 +/- 方框。"""
        painter.save()
        step = self.indentation()
        cy = rect.center().y()
        cx = rect.right() - step // 2
        dotted = QPen(QColor("#9c9c90"), 1, Qt.PenStyle.DotLine)
        painter.setPen(dotted)
        if index.parent().isValid():
            below = index.sibling(index.row() + 1, 0).isValid()
            painter.drawLine(cx, rect.top(), cx, rect.bottom() if below else cy)
            painter.drawLine(cx, cy, rect.right(), cy)
            node, x = index.parent(), cx - step
            while node.parent().isValid():
                if node.sibling(node.row() + 1, 0).isValid():
                    painter.drawLine(x, rect.top(), x, rect.bottom())
                node, x = node.parent(), x - step
        if self.model().hasChildren(index):
            box = QRectF(cx - 4.5, cy - 4.5, 10, 10)
            painter.setPen(QPen(QColor("#8b929e"), 1))
            painter.setBrush(QColor("#ffffff"))
            painter.drawRect(box)
            painter.setPen(QPen(QColor("#1d2733"), 1))
            painter.drawLine(cx - 2, cy, cx + 3, cy)
            if not self.isExpanded(index):
                painter.drawLine(cx, cy - 2, cx, cy + 3)
        painter.restore()


class FileModel(QAbstractTableModel):
    """直接引用 Item 列表；显示文字按需生成，几十万行也只建一个列表。"""

    COLUMNS = (("check", "", 30), ("name", "名称", 220), ("size", "大小", 82), ("kind", "文件类型", 96),
               ("attr", "属性", 46), ("mtime", "修改时间", 128), ("status", "状态", 60), ("quality", "恢复质量", 74),
               ("folder", "所在目录", 220))
    STATUS_COLORS = {"已删除": QColor("#c0261b"), "扫描发现": QColor("#12703f")}
    TYPE_NAMES = {"file_image": "图像", "file_text": "文本文件", "file_doc": "文档", "file_sheet": "表格",
                  "file_pdf": "文档", "file_zip": "压缩文件", "file_media": "媒体文件", "file_exe": "程序文件"}

    def __init__(self, checked_keys, toggle, meta):
        super().__init__()
        self.items: list = []
        self._checked, self._toggle, self._meta = checked_keys, toggle, meta

    @classmethod
    def type_name(cls, kind: str) -> str:
        """按扩展名给出的类型说明，例如“JPG 图像”。"""
        label = cls.TYPE_NAMES.get(icons.FILE_ICONS.get(kind), "文件")
        return f"{kind} {label}" if kind else label

    def reset_items(self, items: list):
        self.beginResetModel()
        self.items = items
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.items)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.COLUMNS[section][1]
        return None

    def flags(self, index):
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        return flags | Qt.ItemFlag.ItemIsUserCheckable if index.column() == 0 else flags

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        item, key = self.items[index.row()], self.COLUMNS[index.column()][0]
        if role == Qt.ItemDataRole.DisplayRole:
            if key == "check":
                return None
            if key == "kind":
                return self.type_name(item.kind)
            if key == "attr":
                return self._meta(item.key)[0]
            if key == "mtime":
                return format_time(self._meta(item.key)[1])
            return fmt_size(item.size) if key == "size" else getattr(item, key)
        if role == Qt.ItemDataRole.CheckStateRole and key == "check":
            return Qt.CheckState.Checked if item.key in self._checked() else Qt.CheckState.Unchecked
        if role == Qt.ItemDataRole.ForegroundRole:
            return self.STATUS_COLORS.get(item.status)
        if role == Qt.ItemDataRole.DecorationRole and key == "name":
            return icons.icon(icons.FILE_ICONS.get(item.kind, "file"), 18)
        if role == Qt.ItemDataRole.TextAlignmentRole and key == "size":
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if role == Qt.ItemDataRole.ToolTipRole and key in ("name", "folder"):
            return item.path
        return None

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if role != Qt.ItemDataRole.CheckStateRole or index.column() != 0:
            return False
        self._toggle(index.row(), Qt.CheckState(value) == Qt.CheckState.Checked)
        return True

    def checks_changed(self, first: int = 0, last: int | None = None):
        if self.items:
            last = len(self.items) - 1 if last is None else last
            self.dataChanged.emit(self.index(first, 0), self.index(last, 0), [Qt.ItemDataRole.CheckStateRole])


class FileView(QTableView):
    spacePressed = Signal()
    menuRequested = Signal(int, QPoint)
    previewRequested = Signal()

    def __init__(self, model: FileModel):
        super().__init__()
        self.setModel(model)
        self.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QTableView.SelectionMode.ExtendedSelection)
        self.setShowGrid(False)
        self.setAlternatingRowColors(True)
        self.setWordWrap(False)
        self.setIconSize(QSize(18, 18))
        rows = self.verticalHeader()
        rows.hide()
        rows.setSectionResizeMode(rows.ResizeMode.Fixed)
        rows.setMinimumSectionSize(10)
        rows.setDefaultSectionSize(self.fontMetrics().height() + 5)
        header = self.horizontalHeader()
        header.setMinimumSectionSize(28)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setHighlightSections(False)
        header.setSectionsClickable(True)
        header.setStretchLastSection(True)
        for i, (_key, _title, width) in enumerate(model.COLUMNS):
            self.setColumnWidth(i, width)

    def selectionChanged(self, selected, deselected):
        super().selectionChanged(selected, deselected)
        # 右键按下引起的选中不立刻读预览，否则物理磁盘上的读取任务会挡住右键菜单
        if not QApplication.mouseButtons() & Qt.MouseButton.RightButton:
            self.previewRequested.emit()

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.RightButton:
            super().mousePressEvent(event)
            return
        blocked = self.blockSignals(True)
        try:
            super().mousePressEvent(event)
        finally:
            self.blockSignals(blocked)

    def selected_rows(self) -> list[int]:
        return [i.row() for i in self.selectionModel().selectedRows()] if self.selectionModel() else []

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Space:
            self.spacePressed.emit()
        else:
            super().keyPressEvent(event)

    def contextMenuEvent(self, event):
        index = self.indexAt(event.pos())
        if index.isValid():
            self.menuRequested.emit(index.row(), event.globalPos())


class HexHighlighter(QSyntaxHighlighter):
    """format_hex_dump 的行：偏移灰色，字符区蓝色。"""

    def highlightBlock(self, text: str):
        gray, blue = QTextCharFormat(), QTextCharFormat()
        gray.setForeground(QColor("#8a5a10"))
        blue.setForeground(QColor("#1d4fc4"))
        first = text.find(" ")
        if first > 0:
            self.setFormat(0, first, gray)
        bar = text.find("|")
        if bar >= 0:
            self.setFormat(bar, len(text) - bar, blue)


def fs_color(type_name: str) -> str:
    return BAR_COLORS.get(type_name, OTHER_COLOR)
