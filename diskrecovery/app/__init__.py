"""界面无关的应用逻辑：安全确认、只读保护、后台任务与各项操作流程。

不导入任何界面库。界面层继承 AppLogic，实现显示接口并提供对话框。
"""

from __future__ import annotations

import threading

from . import prompts
from .browse import BrowseFlow
from .model import Var
from .output import OutputFlow
from .shell import ShellFlow
from .tasks import TaskFlow
from .writes import WriteFlow


class AppLogic(TaskFlow, BrowseFlow, OutputFlow, WriteFlow, ShellFlow):
    """全部业务流程。对话框默认“一律拒绝”：没有界面层接管时什么都不会被确认或写入。"""

    messagebox, filedialog, simpledialog = prompts.messagebox, prompts.filedialog, prompts.simpledialog

    def ask_form(self, title: str, fields) -> dict | None:
        return None

    def _init_state(self, backend=None):
        """backend 为 None 表示使用 rawdisk 的默认 Win32 后端。"""
        self.backend = backend
        self.source = None
        self.is_device = False
        self.imaging = False  # 制镜像/写镜像线程直接访问数据源，期间界面不得并发读取
        self.writing = False  # 正在写镜像：不允许关闭窗口
        self.busy = self.closing = False
        self.volume = None
        self.dirs: list = []
        self.cancel = threading.Event()
        self.worker = None
        self.image = None
        self.image_title = ""
        self.partitions: list = []
        self.current_part = None
        self.items: list = []  # 当前分区的文件
        self.carved: list = []  # 深度扫描结果
        self.rows: dict = {}
        self.node_filter: dict = {}
        self._dir_index: dict = {}  # 父目录路径 -> {子目录名: 子目录路径}
        self._bad_seen: tuple = (None, 0)
        self.checked: set = set()
        self.view = ("fs", "/")
        self.sort_key, self.sort_desc = "name", False
        self.disks: list = []
        self.disk_state, self.disk_message = "idle", ""  # idle / loading / ready / error
        self.opened_images: list = []
        self.selected: tuple | None = None  # ("part", i) 或 ("free", k)
        self.segments: list = []
        self.writable, self.write_reason = False, ("", "")
        self.fs_info: dict = {}
        self.scheme, self.entries = "", {}
        self.carve_types: dict = {}  # 类型 -> 可 get() 的开关
        for name in ("search", "status_filter", "lba", "status", "counter", "write_hint", "output_dir", "scan_lost"):
            if name not in self.__dict__:  # 界面层先建好的绑定不覆盖
                setattr(self, name, Var())


__all__ = ["AppLogic"]
