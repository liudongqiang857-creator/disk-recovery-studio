"""界面无关的数据结构与常量。"""

from __future__ import annotations

import dataclasses
import os

from ..engine import carve_ext

APP_TITLE = "数据恢复工作台"
CLOSE_TIMEOUT = 10.0  # 关窗口时等待后台任务结束的秒数
PREVIEW_LIMIT = 8 * 1024 * 1024  # 超过此大小的文件不做预览
DEBOUNCE_ITEMS = 100_000  # 文件数超过此值时搜索框停顿一下再过滤
ADMIN_HINT = "请关闭本程序，右键“启动.bat”选择“以管理员身份运行”后重试。"


class Var:
    """一个可读写的值；界面层用 getter / setter 绑定到控件。"""

    def __init__(self, value="", getter=None, setter=None):
        self._value, self._getter, self._setter = value, getter, setter

    def get(self):
        return self._getter() if self._getter else self._value

    def set(self, value):
        self._value = value
        if self._setter:
            self._setter(value)


@dataclasses.dataclass
class Item:
    """文件列表中的一行：分区内文件或深度扫描结果。"""

    key: str
    name: str
    folder: str
    size: int
    kind: str  # 扩展名
    status: str  # 正常 / 已删除 / 扫描发现
    quality: str
    source: object

    @property
    def path(self) -> str:
        return self.folder.rstrip("/") + "/" + self.name


def fmt_size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{n} B" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024


def volume_item(row) -> Item:
    folder, _, name = row.path.rpartition("/")
    return Item(
        key=row.key, name=name, folder=folder or "/", size=row.size,
        kind=os.path.splitext(name)[1].lstrip(".").upper(),
        status="已删除" if row.deleted else "正常", quality=row.quality, source=row.source,
    )


def carved_item(c) -> Item:
    if isinstance(c, carve_ext.CarveCandidate):
        kind = c.extension.upper()
        return Item(
            key=f"carve:x:{c.offset}:{c.kind}", name=f"carved_{c.offset:012x}.{c.extension}",
            folder="/深度扫描/" + kind, size=c.length, kind=kind, status="扫描发现",
            quality="结构完整" if c.confidence >= 1 else f"低置信 {c.confidence:.0%}", source=c,
        )
    return Item(
        key=f"carve:{c.offset}", name=c.suggested_name, folder="/深度扫描/" + c.file_type.upper(),
        size=c.size, kind=c.file_type.upper(), status="扫描发现", quality="待验证", source=c,
    )
