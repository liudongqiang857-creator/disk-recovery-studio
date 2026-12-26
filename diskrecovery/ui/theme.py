"""配色与样式表。"""

from __future__ import annotations

from PySide6.QtGui import QColor, QFont, QPalette

PAPER = "#fffff0"

QSS = """
QMainWindow, QDialog { background: #f0f0f0; }
QMenuBar { background: #ffffff; border: 0; padding: 1px 4px; }
QMenuBar::item { padding: 3px 10px; background: transparent; border-radius: 3px; }
QMenuBar::item:selected { background: #dbeafd; }
QMenu { background: #ffffff; border: 1px solid #b9bfc9; padding: 4px; }
QMenu::item { padding: 4px 30px 4px 24px; border-radius: 3px; }
QMenu::item:selected { background: #d3e5fd; color: #000000; }
QMenu::item:disabled { color: #a0a5ad; }
QMenu::separator { height: 1px; background: #dcdfe4; margin: 4px 8px; }
QToolBar { background: #f0f0f0; border: 0; border-bottom: 1px solid #c9cdd4; spacing: 0; padding: 1px 3px; }
QToolBar::separator { width: 1px; background: #cfd3da; margin: 6px 4px; }
QToolButton { border: 1px solid transparent; border-radius: 4px; padding: 1px 2px 0 2px; color: #111111; }
QToolBar QToolButton { min-width: 52px; }
QToolBar QToolButton#mini { padding: 1px 5px; }
QToolButton:hover { background: #e2eefd; border-color: #a9c8f2; }
QToolButton:pressed { background: #cbe0fc; }
QToolButton:disabled { color: #9a9fa8; }
QWidget#barRow { background: #f0f0f0; }
QLabel#diskInfo { padding: 0 6px 2px 6px; color: #000000; border-bottom: 1px solid #c9cdd4; }
QToolButton#arrow { padding: 0; color: #4a5568; font-size: 7pt; background: transparent; border: 1px solid transparent; }
QToolButton#arrow:disabled { color: #c0c4cb; }
QToolButton#arrow:hover { background: #e2eefd; border-color: #7fabe8; }
QTreeWidget, QTreeView#tree { background: #fffff0; border: 1px solid #c4c8cf; outline: 0; }
QTableView { background: #ffffff; alternate-background-color: #fffdf2; border: 0; gridline-color: #e8e8e4;
    selection-background-color: #e2e0cd; selection-color: #000000; outline: 0; }
QHeaderView::section { background: #ffffff; border: 0; border-right: 1px solid #e3e3e3;
    border-bottom: 1px solid #d0d3d8; padding: 1px 6px; }
QHeaderView::section:hover { background: #eef5ff; }
QTabWidget::pane { border: 1px solid #c4c8cf; top: -1px; background: #f0f0f0; }
QTabBar::tab { background: #f0f0f0; border: 1px solid transparent; padding: 2px 8px; }
QTabBar::tab:selected { background: #ffffff; border: 1px solid #c4c8cf; border-bottom-color: #ffffff; }
QTabBar::tab:hover:!selected { background: #e2eefd; }
QScrollArea#params, QWidget#paramsBody { background: #f0f0f0; border: 0; }
QLabel#key { color: #10106a; }
QLabel#value { color: #0a0ae0; }
QLabel#note { color: #6b7686; }
QFrame#rule { background: #c9cbd0; max-height: 1px; min-height: 1px; border: 0; }
QPushButton { background: #fdfdfd; border: 1px solid #c3c7ce; border-radius: 4px; padding: 3px 14px; }
QPushButton:hover { background: #e2eefd; border-color: #7fabe8; }
QPushButton:pressed { background: #cbe0fc; }
QPushButton:disabled { color: #9a9fa8; background: #f3f3f3; }
QPushButton:default { border-color: #2f7ad9; }
QLineEdit, QComboBox { background: #ffffff; border: 1px solid #c3c7ce; border-radius: 3px; padding: 2px 5px; }
QLineEdit:focus, QComboBox:focus { border-color: #2f7ad9; }
QPlainTextEdit { background: #ffffff; border: 0; selection-background-color: #bcd8ff; selection-color: #000000; }
QPlainTextEdit#log { border: 1px solid #c4c8cf; color: #4d5a6d; }
QLabel#previewInfo { padding: 6px 10px; color: #222a36; background: #fafafa; border-right: 1px solid #e3e3e3; }
QLabel#previewView { background: #ffffff; color: #555f6d; padding: 4px; }
QStatusBar { background: #f0f0f0; border-top: 1px solid #c9cdd4; }
QStatusBar::item { border: 0; border-left: 1px solid #d6d9de; }
QStatusBar QLabel { padding: 0 6px; }
QProgressBar { border: 1px solid #bfc4cc; border-radius: 3px; background: #ffffff; max-height: 12px; }
QProgressBar::chunk { background: #38b34a; }
QSplitter::handle { background: #f0f0f0; }
QSplitter::handle:horizontal { width: 5px; }
QSplitter::handle:vertical { height: 5px; }
QSplitter#fileSplit::handle { background: #dfe3ea; border-top: 1px solid #c4c8cf; border-bottom: 1px solid #c4c8cf; }
QSplitter#fileSplit::handle:hover { background: #b9d4fb; }
QToolButton#up { padding: 0 7px; background: #fdfdfd; border: 1px solid #c3c7ce; }
QToolButton#up:disabled { background: #f3f3f3; }
QLabel#mode { color: #14498f; }
"""


def apply(app):
    app.setStyle("Fusion")
    font = QFont("Microsoft YaHei UI", 9)
    font.setFamilies(["Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI"])
    app.setFont(font)
    palette = QPalette()
    for role, color in (("Window", "#f0f0f0"), ("Base", "#ffffff"), ("AlternateBase", "#fffdf2"),
                        ("Text", "#000000"), ("WindowText", "#000000"), ("Button", "#f0f0f0"),
                        ("ButtonText", "#000000"), ("Highlight", "#2f7ad9"), ("HighlightedText", "#ffffff"),
                        ("ToolTipBase", "#fffbe6"), ("ToolTipText", "#000000")):
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(color))
    app.setPalette(palette)
    app.setStyleSheet(QSS)
