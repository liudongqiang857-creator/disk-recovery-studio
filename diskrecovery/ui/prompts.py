"""应用逻辑所需对话框的 Qt 实现（确认框默认“取消”）。"""

from __future__ import annotations

import os
import types

from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QLineEdit, QMessageBox


def _parent(parent=None):
    from PySide6.QtWidgets import QWidget

    if isinstance(parent, QWidget):
        return parent
    return QApplication.activeModalWidget() or QApplication.activeWindow()


# ---------------------------------------------------------------- messagebox
def _box(icon, title, message, parent, buttons) -> QMessageBox:
    box = QMessageBox(_parent(parent))
    box.setIcon(icon)
    box.setWindowTitle(str(title))
    box.setTextFormat(box.textFormat().PlainText)  # 路径、卷标等一律按纯文本显示
    box.setText(str(message))
    for role, text in buttons:
        box.addButton(role).setText(text)
    return box


def _showerror(title, message, parent=None, **_k):
    _box(QMessageBox.Icon.Critical, title, message, parent, [(QMessageBox.StandardButton.Ok, "确定")]).exec()


def _showinfo(title, message, parent=None, **_k):
    box = _box(QMessageBox.Icon.Information, title, message, parent, [(QMessageBox.StandardButton.Ok, "确定")])
    if title == "支持范围与限制":  # “关于”性质的说明框用应用标志
        from . import icons

        box.setIconPixmap(icons.pixmap("app", 64))
    box.exec()


def confirm_box(title, message, parent=None) -> QMessageBox:
    """警告确认框，默认按钮与 Esc 都是“取消”。"""
    box = _box(QMessageBox.Icon.Warning, title, message, parent,
               [(QMessageBox.StandardButton.Ok, "确定"), (QMessageBox.StandardButton.Cancel, "取消")])
    box.setDefaultButton(QMessageBox.StandardButton.Cancel)
    box.setEscapeButton(QMessageBox.StandardButton.Cancel)
    return box


def _askokcancel(title, message, parent=None, **_k) -> bool:
    return confirm_box(title, message, parent).exec() == QMessageBox.StandardButton.Ok


# ---------------------------------------------------------------- filedialog / simpledialog
def _filters(filetypes) -> str:
    return ";;".join(f"{name} ({'*' if pattern == '*.*' else pattern})" for name, pattern in filetypes or ())


def _norm(path: str) -> str:
    return os.path.normpath(path) if path else ""


def _askopenfilename(title="", filetypes=(), initialdir="", parent=None, **_k) -> str:
    return _norm(QFileDialog.getOpenFileName(_parent(parent), title, initialdir, _filters(filetypes))[0])


def _askopenfilenames(title="", filetypes=(), initialdir="", parent=None, **_k) -> list[str]:
    return [_norm(p) for p in QFileDialog.getOpenFileNames(_parent(parent), title, initialdir, _filters(filetypes))[0]]


def save_dialog(title="", filetypes=(), defaultextension="", confirmoverwrite=True, parent=None) -> QFileDialog:
    dialog = QFileDialog(_parent(parent), title, "", _filters(filetypes))
    dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
    dialog.setDefaultSuffix(defaultextension.lstrip("."))
    # 不覆盖已有文件的场景由调用方自己拒绝，不能让对话框先问“是否覆盖”
    dialog.setOption(QFileDialog.Option.DontConfirmOverwrite, not confirmoverwrite)
    return dialog


def _asksaveasfilename(**options) -> str:
    dialog = save_dialog(**{k: v for k, v in options.items()
                            if k in ("title", "filetypes", "defaultextension", "confirmoverwrite", "parent")})
    return _norm(dialog.selectedFiles()[0]) if dialog.exec() else ""


def _askdirectory(title="", parent=None, window=None, initialdir="", **_k) -> str:
    if window is not None:  # 输出目录：用自带新建/重命名按钮的对话框
        from .folder_dialog import FolderDialog

        dialog = FolderDialog(_parent(parent), window, title, initialdir)
        chosen = dialog.selected_path() if dialog.exec() else ""
        dialog.deleteLater()
        return _norm(chosen)
    return _norm(QFileDialog.getExistingDirectory(_parent(parent), title))


def _askstring(title, prompt, parent=None, initialvalue="", **_k) -> str | None:
    text, ok = QInputDialog.getText(_parent(parent), title, prompt, QLineEdit.EchoMode.Normal, initialvalue)
    return text if ok else None


messagebox = types.SimpleNamespace(showerror=_showerror, showinfo=_showinfo, askokcancel=_askokcancel)
filedialog = types.SimpleNamespace(askopenfilename=_askopenfilename, askopenfilenames=_askopenfilenames,
                                   asksaveasfilename=_asksaveasfilename, askdirectory=_askdirectory)
simpledialog = types.SimpleNamespace(askstring=_askstring)
