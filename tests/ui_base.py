"""界面测试公用部分：offscreen 平台、合成数据、内存假设备；真实 Win32 后端被封死。

没有安装 PySide6 的解释器整体跳过。
"""

import importlib.util
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

if importlib.util.find_spec("PySide6") is None:
    raise unittest.SkipTest("没有安装 PySide6")

os.environ["QT_QPA_PLATFORM"] = "offscreen"
if sys.platform == "win32":  # offscreen 平台不带字体，指向系统字体才能按真实字宽排版
    os.environ.setdefault("QT_QPA_FONTDIR", os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"))

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from diskrecovery.engine import rawdisk  # noqa: E402
from diskrecovery.ui import prompts, theme  # noqa: E402
from diskrecovery.ui.window import MainWindow  # noqa: E402

QT = QApplication.instance() or QApplication([])
theme.apply(QT)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.out = self.tmp / "out"
        self.errors, self.infos, self.confirms, self.menus, self.dialogs = [], [], [], [], []
        self.answer, self.phrase = True, "ERASE IMAGE"

        def forbidden(*_a, **_k):
            raise AssertionError("测试不得访问真实硬件")

        self.patch(rawdisk, "get_default_backend", forbidden)
        for name in ("open_device", "list_disks"):
            self.patch(rawdisk.Win32Backend, name, forbidden)
        self.patch(prompts.messagebox, "showerror", lambda *a, **k: self.errors.append(a))
        self.patch(prompts.messagebox, "showinfo", lambda *a, **k: self.infos.append(a))
        self.patch(prompts.messagebox, "askokcancel", lambda *a, **k: self.confirms.append(a) or self.answer)
        self.patch(prompts.simpledialog, "askstring", lambda *a, **k: self.phrase)
        for name, value in (("askopenfilename", ""), ("askopenfilenames", []), ("asksaveasfilename", ""),
                            ("askdirectory", "")):
            self.picker(name, value)

    def patch(self, owner, name, value):
        self.addCleanup(setattr, owner, name, getattr(owner, name))
        setattr(owner, name, value)

    def picker(self, name, value):
        """文件对话框替身：记录调用并返回固定值。"""
        self.patch(prompts.filedialog, name, lambda **k: self.dialogs.append(name) or value)

    def make_app(self, backend=None, auto_list=False, output=True):
        app = MainWindow(backend=backend, auto_list=auto_list)
        self.addCleanup(self.dispose, app)
        if output:
            app.output_dir.set(str(self.out))
        app.popup = lambda entries, _pos: self.menus.append(entries)  # exec() 会阻塞
        self.app = app
        return app

    @staticmethod
    def dispose(app):
        app.writing = False
        app.shutdown()
        app.hide()
        app.deleteLater()
        QT.processEvents()

    def show(self, width=1280, height=860):
        self.app.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.app.resize(width, height)
        self.app.show()
        for _ in range(3):
            QT.processEvents()

    def wait(self):
        for _ in range(3000):
            QT.processEvents()
            if not self.app.busy and self.app.disk_state != "loading":
                QT.processEvents()
                if not self.app.busy:
                    return
            time.sleep(0.005)
        self.fail("后台任务超时")

    def open_bytes(self, data: bytes, name="disk.img"):
        path = self.tmp / name
        path.write_bytes(data)
        app = self.app if hasattr(self, "app") else self.make_app()
        app.open_image(str(path))
        self.wait()
        return app, path

    def item(self, path):
        return next(i for i in self.app.items if i.path == path)

    def row(self, path):
        return next(r for r, i in self.app.rows.items() if i.path == path)

    def recover(self, *paths):
        self.app.checked = {self.item(p).key for p in paths}
        self.app.recover()
        self.wait()

    def writable(self) -> bool:
        states = {a.isEnabled() for a in self.app.write_actions}
        states |= {self.app.toolbar_buttons[k].isEnabled() for k in MainWindow.WRITE_KEYS}
        self.assertEqual(len(states), 1)
        return states.pop()

    def form(self, **values):
        def ask(_title, fields):
            result = {}
            for key, _label, default, choices, readonly in fields:
                value = str(values.get(key, default))
                if key in values and choices and readonly:
                    value = next(c for c in choices if c.startswith(value))
                result[key] = value
            return result

        self.app.ask_form = ask

    def run_tool(self, tool):
        tool()
        self.wait()

    def occupy(self, **flags):
        """占住后台任务；返回放行函数。"""
        release = threading.Event()
        self.addCleanup(release.set)
        for name, value in flags.items():
            setattr(self.app, name, value)
        self.app.run("占位任务", lambda _r: release.wait(10), lambda _v: None, cancellable=True)

        def finish():
            release.set()
            self.wait()

        return finish

    @staticmethod
    def entries(menu_entries):
        return {e[0]: e[2] for e in menu_entries if e is not None}

    def texts(self):
        def walk(item):
            yield item.text(0)
            for i in range(item.childCount()):
                yield from walk(item.child(i))

        tree = self.app.tree
        return [t for i in range(tree.topLevelItemCount()) for t in walk(tree.topLevelItem(i))]

    def click_node(self, value, button=Qt.MouseButton.LeftButton):
        tree = self.app.tree
        item = self.app.node_item(value)
        tree.scrollToItem(item)
        rect = tree.visualItemRect(item)
        point = QPoint(rect.left() + 8, rect.center().y())
        QTest.mouseClick(tree.viewport(), button, Qt.KeyboardModifier.NoModifier, point)
        if button == Qt.MouseButton.RightButton:  # 合成点击不会产生右键菜单事件
            self.app._tree_menu(item, tree.viewport().mapToGlobal(point))
        QT.processEvents()

    def click_bar(self, index, button=Qt.MouseButton.LeftButton):
        bar = self.app.map
        point = bar.rect_of(index).center().toPoint()
        if button == Qt.MouseButton.RightButton:
            self.app._map_menu(self.app.segments[index], point)
        else:
            QTest.mouseClick(bar, button, Qt.KeyboardModifier.NoModifier, point)
        self.wait()
