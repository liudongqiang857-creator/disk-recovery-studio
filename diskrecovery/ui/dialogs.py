"""参数表单、磁盘选择、RAID 重组对话框。"""

from __future__ import annotations

from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QHeaderView,
                               QLineEdit, QListWidget, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout)

from ..engine import raid

from ..app.model import fmt_size
from ..app.writes import RAID_LEVELS
from . import prompts


def _buttons(dialog: QDialog, ok_text: str, accept) -> QDialogButtonBox:
    box = QDialogButtonBox()
    ok = box.addButton(ok_text, QDialogButtonBox.ButtonRole.AcceptRole)
    box.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
    ok.setDefault(True)
    box.accepted.connect(accept)
    box.rejected.connect(dialog.reject)
    dialog.ok_button = ok
    return box


class FormDialog(QDialog):
    """fields: (键, 标签, 默认值, 选项, 是否只能选)。"""

    def __init__(self, parent, title: str, fields):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(520)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setVerticalSpacing(8)
        layout.addLayout(form)
        self.widgets = {}
        for key, label, default, choices, readonly in fields:
            if choices:
                widget = QComboBox()
                widget.addItems([str(c) for c in choices])
                widget.setEditable(not readonly)
                widget.setCurrentText(str(default))
            else:
                widget = QLineEdit(str(default))
            self.widgets[key] = widget
            form.addRow(label, widget)
        layout.addWidget(_buttons(self, "下一步", self.accept))

    def values(self) -> dict:
        return {k: (w.currentText() if isinstance(w, QComboBox) else w.text()).strip()
                for k, w in self.widgets.items()}


class DeviceDialog(QDialog):
    def __init__(self, parent, disks):
        super().__init__(parent)
        self.setWindowTitle("选择磁盘/U盘（只读打开）")
        self.resize(640, 300)
        layout = QVBoxLayout(self)
        self.paths = [(d.device_path, f"磁盘 {d.number} {d.model}".strip()) for d in disks]
        self.table = QTableWidget(len(disks), 5)
        self.table.setHorizontalHeaderLabels(["编号", "型号", "容量", "接口", "盘符"])
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        for row, d in enumerate(disks):
            for column, value in enumerate((d.number, d.model or "未知", fmt_size(d.size), d.bus_type,
                                            " ".join(d.volumes))):
                self.table.setItem(row, column, QTableWidgetItem(str(value)))
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.doubleClicked.connect(lambda _i: self.choose())
        layout.addWidget(self.table)
        layout.addWidget(_buttons(self, "只读打开", self.choose))
        self.chosen: tuple | None = None
        self.on_choose = None

    def choose(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        self.chosen = self.paths[rows[0].row()]
        self.accept()
        if self.on_choose:
            self.on_choose(*self.chosen)


class RaidDialog(QDialog):
    def __init__(self, parent, open_raid):
        super().__init__(parent)
        self.setWindowTitle("RAID 重组（只读）")
        self.setMinimumWidth(620)
        self.open_raid, self.members = open_raid, []
        layout = QVBoxLayout(self)
        self.box = QListWidget()
        layout.addWidget(self.box)
        row = QHBoxLayout()
        for text, command in (("添加镜像…", self.add), ("添加缺失盘", self.add_missing),
                              ("上移", lambda: self.move_member(-1)), ("下移", lambda: self.move_member(1)),
                              ("移除", self.remove)):
            button = QPushButton(text)
            button.setAutoDefault(False)
            button.clicked.connect(lambda _=False, f=command: f())
            row.addWidget(button)
        row.addStretch()
        layout.addLayout(row)
        form = QFormLayout()
        self.level, self.stripe, self.layout_box = QComboBox(), QLineEdit("64"), QComboBox()
        self.level.addItems(list(RAID_LEVELS))
        self.level.setCurrentText("RAID 5")
        self.layout_box.addItems(list(raid.LAYOUTS))
        form.addRow("级别", self.level)
        form.addRow("条带大小 (KiB)", self.stripe)
        form.addRow("RAID5 布局", self.layout_box)
        layout.addLayout(form)
        layout.addWidget(_buttons(self, "重组并打开", self.ok))

    def refresh(self, select=None):
        self.box.clear()
        self.box.addItems([f"盘 {i}: {p or '（缺失）'}" for i, p in enumerate(self.members)])
        if select is not None:
            self.box.setCurrentRow(select)

    def add(self):
        self.members.extend(prompts.filedialog.askopenfilenames(parent=self, title="选择成员镜像", filetypes=[
            ("磁盘镜像", "*.img *.bin *.raw *.dd *.vhd *.vmdk *.vdi"), ("所有文件", "*.*")]))
        self.refresh()

    def add_missing(self):
        self.members.append(None)
        self.refresh()

    def move_member(self, delta: int):
        i = self.box.currentRow()
        j = i + delta
        if i >= 0 and 0 <= j < len(self.members):
            self.members[i], self.members[j] = self.members[j], self.members[i]
            self.refresh(j)

    def remove(self):
        i = self.box.currentRow()
        if i >= 0:
            del self.members[i]
            self.refresh()

    def ok(self):
        try:
            size = int(self.stripe.text()) * 1024
            if not self.members or not any(self.members):
                raise ValueError("请至少添加一个成员镜像")
        except ValueError as exc:
            prompts.messagebox.showerror("参数错误", str(exc), parent=self)
            return
        if self.open_raid(list(self.members), RAID_LEVELS[self.level.currentText()], size,
                          self.layout_box.currentText()):
            self.accept()
