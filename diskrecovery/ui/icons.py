"""全部图标（含应用标志）用 QPainter 在 64×64 设计坐标上现画，均为本项目原创。

应用标志“盘片 + 找回弧箭头”按尺寸分三档细节；重新生成 assets 下的 .ico 与预览图：
    .\\.venv\\Scripts\\python.exe -m diskrecovery.ui.icons
"""

from __future__ import annotations

import math
import struct
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import (QBrush, QColor, QFont, QIcon, QImage, QLinearGradient, QPainter, QPainterPath, QPen,
                           QPixmap, QPolygonF, QRadialGradient)

ASSETS = Path(__file__).resolve().parents[2] / "assets"
APP_ICO = ASSETS / "app.ico"
LOGO_PREVIEW = ASSETS / "logo.png"
ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def _grad(y0, y1, *colors) -> QBrush:
    g = QLinearGradient(0, y0, 0, y1)
    for i, color in enumerate(colors):
        g.setColorAt(i / (len(colors) - 1), QColor(color))
    return QBrush(g)


def _hgrad(x0, x1, *colors) -> QBrush:
    g = QLinearGradient(x0, 0, x1, 0)
    for i, color in enumerate(colors):
        g.setColorAt(i / (len(colors) - 1), QColor(color))
    return QBrush(g)


def _pen(color, width=1.6) -> QPen:
    pen = QPen(QColor(color), width)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    return pen


def _shape(p, brush, pen, points=None, rect=None, radius=0.0, ellipse=None):
    p.setBrush(brush)
    p.setPen(pen)
    if points is not None:
        p.drawPolygon(QPolygonF([QPointF(x, y) for x, y in points]))
    elif rect is not None:
        p.drawRoundedRect(QRectF(*rect), radius, radius)
    else:
        p.drawEllipse(QRectF(*ellipse))


def _line(p, color, width, *points):
    p.setPen(_pen(color, width))
    p.setBrush(Qt.BrushStyle.NoBrush)
    path = QPainterPath(QPointF(*points[0]))
    for point in points[1:]:
        path.lineTo(QPointF(*point))
    p.drawPath(path)


def _shadow(p, cx=32, cy=57, rx=30, ry=7, alpha=80):
    """物体脚下的软阴影。"""
    p.save()
    p.translate(cx, cy)
    p.scale(rx, ry)
    g = QRadialGradient(0, 0, 1)
    g.setColorAt(0, QColor(20, 30, 50, alpha))
    g.setColorAt(.6, QColor(20, 30, 50, alpha // 2))
    g.setColorAt(1, QColor(20, 30, 50, 0))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(g))
    p.drawEllipse(QRectF(-1, -1, 2, 2))
    p.restore()


def _badge(p, cx, cy, r, light, dark, mark):
    """右下角的圆形操作标记：plus / cross / down / equal。"""
    _shape(p, _grad(cy - r, cy + r, light, dark), _pen("#ffffff", 2.4), ellipse=(cx - r, cy - r, 2 * r, 2 * r))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(255, 255, 255, 70))
    p.drawEllipse(QRectF(cx - r * .65, cy - r * .85, r * 1.3, r * .8))
    a = r * .55
    if mark == "plus":
        _line(p, "#ffffff", 4, (cx - a, cy), (cx + a, cy))
        _line(p, "#ffffff", 4, (cx, cy - a), (cx, cy + a))
    elif mark == "cross":
        _line(p, "#ffffff", 4, (cx - a * .8, cy - a * .8), (cx + a * .8, cy + a * .8))
        _line(p, "#ffffff", 4, (cx - a * .8, cy + a * .8), (cx + a * .8, cy - a * .8))
    elif mark == "down":
        _line(p, "#ffffff", 4, (cx, cy - a), (cx, cy + a))
        _line(p, "#ffffff", 4, (cx - a * .8, cy + a * .2), (cx, cy + a), (cx + a * .8, cy + a * .2))
    else:
        _line(p, "#ffffff", 3.6, (cx - a, cy - 3), (cx + a, cy - 3))
        _line(p, "#ffffff", 3.6, (cx - a, cy + 3), (cx + a, cy + 3))


def _drive(p, y=16, light="#fbfcfe", mid="#c3ccda", front="#8b98ab", led="#35d46a"):
    """斜俯视的立体硬盘，占 y..y+40。"""
    _shadow(p, 32, y + 39, 31, 7)
    _shape(p, _grad(y, y + 21, light, mid), _pen("#66748a", 1.4),
           points=[(13, y + 1), (51, y + 1), (60, y + 21), (4, y + 21)])
    _shape(p, _grad(y + 3, y + 19, "#e6ebf3", "#b4bfd0"), _pen("#9aa7ba", 1), ellipse=(17, y + 3.5, 30, 15))
    _shape(p, _grad(y + 8, y + 14, "#8794a8", "#eef2f8"), Qt.PenStyle.NoPen, ellipse=(28, y + 8.5, 8, 4.5))
    _shape(p, _grad(y + 21, y + 38, front, "#48556a"), _pen("#3d4859", 1.4), rect=(4, y + 21, 56, 17), radius=3.5)
    _line(p, "#ffffff", 1.2, (6, y + 22.5), (58, y + 22.5))
    for x in (11, 17, 23, 29):
        _line(p, "#d5dce7", 2.4, (x, y + 27), (x, y + 33))
    _shape(p, _grad(y + 26, y + 34, "#d6ffe2", led), _pen("#14703a", 1), ellipse=(48, y + 26.5, 7, 7))


def _disc(p, cx, cy, r):
    g = QLinearGradient(cx - r, cy - r, cx + r, cy + r)
    for pos, color in ((0, "#f4f8ff"), (0.3, "#8fb8f2"), (0.5, "#fbeaff"), (0.68, "#9ce8c6"), (0.85, "#fff0a8"),
                       (1, "#aab8cc")):
        g.setColorAt(pos, QColor(color))
    _shape(p, QBrush(g), _pen("#56667e"), ellipse=(cx - r, cy - r, 2 * r, 2 * r))
    _shape(p, _grad(cy - r / 3, cy + r / 3, "#c6cfdc", "#ffffff"), _pen("#56667e", 1.2),
           ellipse=(cx - r / 3.2, cy - r / 3.2, r / 1.6, r / 1.6))
    _shape(p, QColor("#8b98ab"), Qt.PenStyle.NoPen, ellipse=(cx - r / 8, cy - r / 8, r / 4, r / 4))


def _cube(p, cx, top, half, depth, colors):
    """等轴立方块；colors = (顶面浅, 顶面深, 左面, 右面)。"""
    h = half / 2
    light, dark, left, right = colors
    edge = _pen("#33415a", 1.3)
    _shape(p, _grad(top + h, top + 2 * h + depth, left, QColor(left).darker(130).name()), edge,
           points=[(cx - half, top + h), (cx, top + 2 * h), (cx, top + 2 * h + depth), (cx - half, top + h + depth)])
    _shape(p, _grad(top + h, top + 2 * h + depth, right, QColor(right).darker(135).name()), edge,
           points=[(cx + half, top + h), (cx, top + 2 * h), (cx, top + 2 * h + depth), (cx + half, top + h + depth)])
    _shape(p, _grad(top, top + 2 * h, light, dark), edge,
           points=[(cx - half, top + h), (cx, top), (cx + half, top + h), (cx, top + 2 * h)])
    _line(p, "#ffffff", 1.2, (cx - half + 3, top + h), (cx, top + 1.8))


def _page(p, x, y, w, h, face=("#ffffff", "#dde7f7"), edge="#5b6d8c", width=1.8):
    fold = w * .3
    _shape(p, _grad(y, y + h, *face), _pen(edge, width),
           points=[(x, y), (x + w - fold, y), (x + w, y + fold), (x + w, y + h), (x, y + h)])
    _shape(p, _grad(y, y + fold, "#eef3fc", "#a9bcdc"), _pen(edge, width * .8),
           points=[(x + w - fold, y), (x + w, y + fold), (x + w - fold, y + fold)])


def _folder(p, front=("#ffefae", "#f7c440", "#dd9a16"), back="#c98a14"):
    _shadow(p, 32, 55, 31, 7)
    _shape(p, _grad(10, 50, "#f0c052", back), _pen("#8a5c0a", 1.4),
           points=[(5, 11), (23, 11), (29, 17), (57, 17), (57, 52), (5, 52)])
    _shape(p, QColor("#fffdf2"), _pen("#b39a5c", 1), rect=(10, 20, 43, 20), radius=1)
    _shape(p, _grad(26, 56, *front), _pen("#8a5c0a", 1.4), points=[(3, 27), (61, 27), (56, 55), (8, 55)])
    _line(p, "#fff8d8", 1.8, (6, 29), (58, 29))


# ---------------------------------------------------------------- 工具栏与树
def _draw_recover(p):
    """打开的纸箱里升起一份文件和回升箭头。"""
    _shadow(p, 32, 57, 31, 7)
    _shape(p, _grad(22, 36, "#8d5a20", "#6b4214"), _pen("#59360e", 1.3),
           points=[(12, 34), (32, 25), (52, 34), (32, 44)])
    _page(p, 9, 10, 24, 30)
    for y in (20, 26, 32):
        _line(p, "#88a0cc", 2.4, (14, y), (27, y))
    path = QPainterPath(QPointF(26, 38))
    path.cubicTo(QPointF(26, 24), QPointF(32, 16), QPointF(42, 15))
    path.lineTo(QPointF(41, 5))
    path.lineTo(QPointF(61, 19))
    path.lineTo(QPointF(45, 34))
    path.lineTo(QPointF(44, 25))
    path.cubicTo(QPointF(39, 26), QPointF(37, 31), QPointF(37, 39))
    path.closeSubpath()
    p.setBrush(_grad(5, 39, "#a5f07c", "#2fae3d", "#127a2c"))
    p.setPen(_pen("#ffffff", 2.2))
    p.drawPath(path)
    _shape(p, _grad(34, 60, "#eeb566", "#b9782b"), _pen("#59360e", 1.3),
           points=[(8, 34), (32, 44), (32, 61), (10, 50)])
    _shape(p, _grad(34, 60, "#d4933f", "#925a18"), _pen("#59360e", 1.3),
           points=[(56, 34), (32, 44), (32, 61), (54, 50)])
    _shape(p, _grad(34, 46, "#ffd699", "#dc9c48"), _pen("#59360e", 1.3),
           points=[(8, 34), (32, 44), (27, 50), (3, 40)])
    _shape(p, _grad(34, 46, "#f7c57c", "#c4832f"), _pen("#59360e", 1.3),
           points=[(56, 34), (32, 44), (37, 50), (61, 40)])


def _draw_analyze(p):
    """搜索分区：分段的磁盘条上压一只放大镜。"""
    _shadow(p, 32, 57, 31, 6)
    for x, w, light, dark in ((3, 22, "#a9d4ff", "#2371d6"), (25, 17, "#b8f0a8", "#2f9e44"),
                              (42, 19, "#ffd9a0", "#e07f12")):
        _shape(p, _grad(36, 56, light, dark), _pen("#33415a", 1.3), rect=(x, 38, w, 19), radius=2)
        _line(p, "#ffffff", 1.6, (x + 3, 41), (x + w - 3, 41))
    _line(p, "#6b3f12", 10, (40, 33), (55, 49))
    _line(p, "#d59443", 5, (41, 34), (54, 48))
    g = QRadialGradient(20, 15, 30)
    g.setColorAt(0, QColor(255, 255, 255, 250))
    g.setColorAt(.6, QColor(170, 222, 255, 235))
    g.setColorAt(1, QColor(80, 160, 235, 235))
    _shape(p, QBrush(g), _pen("#4a566c", 6), ellipse=(7, 4, 38, 38))
    _shape(p, Qt.BrushStyle.NoBrush, _pen("#dfe6f0", 2.4), ellipse=(7, 4, 38, 38))
    _line(p, "#ffffff", 3.6, (15, 20), (18, 14), (25, 11))


def _draw_scan(p):
    """深度扫描：雷达盘。"""
    _shadow(p, 32, 58, 28, 6)
    _shape(p, _grad(3, 59, "#eef2f8", "#7f8da3"), _pen("#4a566c", 1.3), ellipse=(4, 3, 56, 56))
    g = QRadialGradient(26, 22, 36)
    g.setColorAt(0, QColor("#4fd98a"))
    g.setColorAt(.55, QColor("#12795a"))
    g.setColorAt(1, QColor("#063b3a"))
    _shape(p, QBrush(g), _pen("#063b3a", 1.2), ellipse=(9, 8, 46, 46))
    for r in (8, 16):
        _shape(p, Qt.BrushStyle.NoBrush, _pen("#8fe8b6", 1.2), ellipse=(32 - r, 31 - r, 2 * r, 2 * r))
    _line(p, "#8fe8b6", 1, (10, 31), (54, 31))
    _line(p, "#8fe8b6", 1, (32, 9), (32, 53))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(190, 255, 190, 120))
    p.drawPie(QRectF(9, 8, 46, 46), 20 * 16, 60 * 16)
    _line(p, "#eaffea", 2.6, (32, 31), (52, 22))
    for x, y in ((43, 19), (20, 38), (40, 42)):
        _shape(p, QColor("#fff27a"), Qt.PenStyle.NoPen, ellipse=(x, y, 5, 5))


def _draw_new_part(p):
    _shadow(p, 30, 56, 31, 7)
    _cube(p, 29, 5, 25, 22, ("#d6ecff", "#6fb0f7", "#3f86db", "#2868bb"))
    _badge(p, 48, 47, 14, "#7ce08c", "#14833a", "plus")


def _draw_delete_part(p):
    _shadow(p, 30, 56, 31, 7)
    _cube(p, 29, 5, 25, 22, ("#eef1f6", "#b3bdcd", "#8794a9", "#69768c"))
    _badge(p, 48, 47, 14, "#ff8a7a", "#bd1f18", "cross")


def _draw_format(p):
    """硬盘与扫过盘面的刷子。"""
    _drive(p, 22)
    p.save()
    p.translate(36, 24)
    p.rotate(40)
    _shape(p, _hgrad(-5, 5, "#f0bd72", "#a4641d"), _pen("#633a0c", 1.3), rect=(-4.5, -27, 9, 20), radius=4)
    _shape(p, _hgrad(-11, 11, "#f4f7fb", "#8a97ab"), _pen("#4a566c", 1.3), rect=(-11, -9, 22, 8), radius=1.5)
    _shape(p, _grad(-1, 17, "#ff9d55", "#d9341f"), _pen("#8c1c14", 1.3),
           points=[(-11, -1), (11, -1), (14, 16), (7, 12), (2, 17), (-4, 12), (-13, 16)])
    for x in (-5, 1, 6):
        _line(p, "#ffd9b0", 1.4, (x, 2), (x * 1.2, 9))
    p.restore()


def _draw_backup(p):
    """分区圆饼与导出的蓝色箭头。"""
    _shadow(p, 29, 57, 29, 6)
    for dy in (6, 0):
        for start, span, light, dark in ((0, 130, "#ffe08a", "#e59a0c"), (130, 110, "#9be58f", "#218c3b"),
                                         (240, 120, "#ff9bb4", "#c2305c")):
            p.setBrush(_grad(4, 56, light, dark) if dy == 0 else QColor(dark).darker(130))
            p.setPen(_pen("#ffffff" if dy == 0 else "#5a4020", 1.2))
            p.drawPie(QRectF(4, 6 + dy, 49, 42), start * 16, span * 16)
    _shape(p, _grad(20, 34, "#c8d2e0", "#ffffff"), _pen("#66748a", 1.2), ellipse=(21, 20, 15, 13))
    _badge(p, 48, 47, 14, "#73c2ff", "#1257b8", "down")


def _draw_make_image(p):
    """把磁盘装进光盘镜像。"""
    _shadow(p, 30, 56, 29, 6)
    _disc(p, 28, 29, 26)
    _badge(p, 48, 47, 14, "#c39bff", "#6233bd", "plus")


def _draw_dedup(p):
    _shadow(p, 32, 58, 30, 6)
    _page(p, 6, 4, 33, 43)
    for y in (17, 25, 33):
        _line(p, "#8aa2cf", 2.6, (12, y), (31, y))
    _page(p, 22, 15, 33, 43)
    for y in (28, 36):
        _line(p, "#8aa2cf", 2.6, (28, y), (47, y))
    _badge(p, 48, 47, 14, "#ffc766", "#d96a08", "equal")


def _draw_open_image(p):
    _folder(p)
    _disc(p, 40, 39, 19)


def _draw_open_disk(p):
    _drive(p, 18)
    path = QPainterPath(QPointF(20, 3))
    for point in ((34, 3), (34, 12), (42, 12), (27, 28), (12, 12), (20, 12)):
        path.lineTo(QPointF(*point))
    path.closeSubpath()
    p.setBrush(_grad(3, 28, "#8fd0ff", "#1765c4"))
    p.setPen(_pen("#ffffff", 2))
    p.drawPath(path)


def _draw_output(p):
    _folder(p)
    _badge(p, 46, 45, 14, "#73c2ff", "#1257b8", "down")


def _draw_stop(p):
    _shadow(p, 32, 58, 28, 6)
    points = [(21, 4), (43, 4), (60, 21), (60, 39), (43, 57), (21, 57), (4, 39), (4, 21)]
    _shape(p, _grad(4, 57, "#ff9488", "#e0332a", "#a81610"), _pen("#7d120d"), points=points)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(255, 255, 255, 60))
    p.drawPolygon(QPolygonF([QPointF(x, y) for x, y in ((22, 7), (42, 7), (55, 20), (55, 26), (9, 26), (9, 20))]))
    _shape(p, _grad(20, 42, "#ffffff", "#e8e8ee"), _pen("#ffffff"), rect=(21, 20, 22, 22), radius=4)


def _draw_disk(p):
    _drive(p, 12)


def _draw_usb(p):
    _shadow(p, 32, 60, 20, 5)
    _shape(p, _hgrad(22, 42, "#f7f9fc", "#97a3b5"), _pen("#566275"), rect=(22, 3, 20, 19), radius=2)
    for x in (26, 34):
        _shape(p, QColor("#4a566c"), Qt.PenStyle.NoPen, rect=(x, 8, 4, 6))
    _shape(p, _hgrad(15, 49, "#8cc9ff", "#2a78d8", "#14498f"), _pen("#103d78"), rect=(15, 19, 34, 42), radius=9)
    _line(p, "#e4f3ff", 3.4, (23, 28), (23, 48))


def _draw_partition(p):
    _shadow(p, 32, 46, 31, 6)
    _shape(p, _grad(18, 32, "#ffffff", "#c3cddc"), _pen("#66748a", 2),
           points=[(14, 18), (50, 18), (62, 32), (2, 32)])
    _shape(p, _grad(32, 46, "#97a4b8", "#4c596e"), _pen("#3d4859", 2), rect=(2, 32, 60, 13), radius=3)
    _shape(p, QColor("#46e07a"), Qt.PenStyle.NoPen, ellipse=(49, 35, 7, 7))


def _draw_free(p):
    pen = _pen("#8a93a3", 3)
    pen.setStyle(Qt.PenStyle.DashLine)
    _shape(p, _grad(18, 46, "#ffffff", "#dde2ea"), pen, rect=(5, 18, 54, 28), radius=4)


def _draw_folder(p):
    _folder(p)


# ---------------------------------------------------------------- 文件列表
def _file(p, band: str | None = None):
    _page(p, 10, 3, 44, 57, width=2.4)
    if band is None:
        for y in (27, 36, 45):
            _line(p, "#8aa2cf", 3.2, (18, y), (46, y))
    else:
        _shape(p, _grad(34, 54, QColor(band).lighter(140).name(), band), _pen(QColor(band).darker(140).name(), 1.6),
               rect=(5, 34, 46, 21), radius=4)


def _draw_file(p):
    _file(p)


def _draw_file_image(p):
    _page(p, 10, 3, 44, 57, width=2.4)
    _shape(p, _grad(22, 50, "#bfe5ff", "#e8f7ff"), _pen("#41618f", 1.8), rect=(15, 22, 34, 30), radius=2)
    _shape(p, QColor("#ffc31f"), Qt.PenStyle.NoPen, ellipse=(37, 26, 8, 8))
    _shape(p, _grad(32, 51, "#62c95f", "#1f7d37"), Qt.PenStyle.NoPen,
           points=[(16, 51), (27, 33), (35, 44), (39, 39), (48, 51)])


def _draw_file_text(p):
    _file(p)


def _draw_file_doc(p):
    _file(p, "#2765c9")
    for y in (41, 48):
        _line(p, "#ffffff", 2.8, (12, y), (44, y))
    for y in (17, 26):
        _line(p, "#8aa2cf", 3, (18, y), (44, y))


def _draw_file_sheet(p):
    _file(p, "#1f8f4e")
    for y in (41, 48):
        _line(p, "#ffffff", 2, (10, y), (46, y))
    for x in (22, 34):
        _line(p, "#ffffff", 2, (x, 37), (x, 52))


def _draw_file_pdf(p):
    _file(p, "#d63a2b")
    _line(p, "#ffffff", 3.2, (12, 50), (22, 40), (30, 50), (44, 40))


def _draw_file_zip(p):
    _page(p, 10, 3, 44, 57, ("#ffeeb0", "#e8ae32"), "#8a5c0a", 2.4)
    for i, y in enumerate(range(8, 40, 6)):
        _shape(p, QColor("#5d4310"), Qt.PenStyle.NoPen, rect=(24 if i % 2 else 29, y, 6, 4))
    _shape(p, _grad(40, 54, "#ffffff", "#aab6c8"), _pen("#4a566c", 2), rect=(23, 41, 13, 14), radius=3)


def _draw_file_media(p):
    _file(p, "#7b3fc4")
    _shape(p, QColor("#ffffff"), Qt.PenStyle.NoPen, points=[(22, 38), (37, 44.5), (22, 51)])


def _draw_file_exe(p):
    _shape(p, _grad(8, 56, "#ffffff", "#d7deea"), _pen("#4a566c", 2.4), rect=(5, 9, 54, 46), radius=5)
    _shape(p, _grad(9, 22, "#6db2ff", "#1c62c4"), Qt.PenStyle.NoPen, rect=(7, 11, 50, 11), radius=3)
    for x in (41, 48):
        _shape(p, QColor("#ffffff"), Qt.PenStyle.NoPen, ellipse=(x, 14, 5, 5))
    for y in (32, 42):
        _line(p, "#8aa2cf", 3.4, (14, y), (44, y))


FILE_ICONS = {
    **dict.fromkeys(("JPG", "JPEG", "PNG", "GIF", "BMP", "WEBP", "HEIC", "TIF", "TIFF", "ICO", "PSD"), "file_image"),
    **dict.fromkeys(("TXT", "LOG", "MD", "INI", "CSV", "JSON", "XML", "HTM", "HTML"), "file_text"),
    **dict.fromkeys(("DOC", "DOCX", "RTF", "ODT", "WPS", "PPT", "PPTX"), "file_doc"),
    **dict.fromkeys(("XLS", "XLSX", "ODS", "ET"), "file_sheet"),
    "PDF": "file_pdf",
    **dict.fromkeys(("ZIP", "RAR", "7Z", "GZ", "TAR", "CAB", "ISO"), "file_zip"),
    **dict.fromkeys(("MP3", "MP4", "AVI", "MKV", "MOV", "WAV", "FLAC", "WMV", "M4A", "FLV"), "file_media"),
    **dict.fromkeys(("EXE", "DLL", "MSI", "BAT", "CMD", "SYS"), "file_exe"),
}


# ---------------------------------------------------------------- 应用标志：盘片 + 找回弧箭头
def _draw_logo(p, size: int):
    """深青蓝圆角底 + 银色盘片 + 逆时针“找回”弧箭头；小尺寸单独简化。"""
    small, tiny = size <= 32, size <= 20
    edge = 0 if tiny else 2
    tile = QLinearGradient(0, 0, 64, 64)
    for pos, color in ((0, "#1fb5c9"), (.45, "#136c9e"), (1, "#172a63")):
        tile.setColorAt(pos, QColor(color))
    _shape(p, QBrush(tile), Qt.PenStyle.NoPen if small else _pen("#0f2150", 1),
           rect=(edge, edge, 64 - 2 * edge, 64 - 2 * edge), radius=15)
    if not small:  # 顶部高光
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(_grad(3, 30, QColor(255, 255, 255, 90).name(QColor.NameFormat.HexArgb), "#00ffffff"))
        p.drawRoundedRect(QRectF(4, 4, 56, 27), 13, 13)

    center = QPointF(32, 32)
    if not small:  # 盘片
        _shadow(p, 33, 36, 18, 18, 140)
        g = QLinearGradient(18, 18, 46, 46)
        for pos, color in ((0, "#ffffff"), (.35, "#b9c6da"), (.55, "#f6fbff"), (.8, "#9aabc6"), (1, "#e3ebf7")):
            g.setColorAt(pos, QColor(color))
        _shape(p, QBrush(g), _pen("#41557a", .8), ellipse=(16, 16, 32, 32))
        for r in (11.5, 8.5):
            _shape(p, Qt.BrushStyle.NoBrush, _pen("#8fa0bd", .5), ellipse=(32 - r, 32 - r, 2 * r, 2 * r))
        _shape(p, _grad(27, 37, "#6d7f9f", "#dfe7f3"), _pen("#41557a", .8), ellipse=(27, 27, 10, 10))
        _shape(p, QColor("#172a63"), Qt.PenStyle.NoPen, ellipse=(29.6, 29.6, 4.8, 4.8))
    else:
        r = 7.5 if tiny else 8.5
        _shape(p, QColor("#ffffff"), Qt.PenStyle.NoPen, ellipse=(32 - r, 32 - r, 2 * r, 2 * r))
        if not tiny:
            _shape(p, QColor("#172a63"), Qt.PenStyle.NoPen, ellipse=(29, 29, 6, 6))

    radius = 20 if tiny else 21.5 if small else 22.5
    width = 10 if tiny else 8.5 if small else 7.5
    start, sweep = 118.0, 275.0  # 角度：从左上起逆时针扫到右上方，缺口在顶部
    ring = QRectF(center.x() - radius, center.y() - radius, 2 * radius, 2 * radius)
    arc = QPainterPath()
    arc.arcMoveTo(ring, start)
    arc.arcTo(ring, start, sweep)
    end = math.radians(start + sweep)
    at = QPointF(center.x() + radius * math.cos(end), center.y() - radius * math.sin(end))
    forward = QPointF(-math.sin(end), -math.cos(end))  # 逆时针前进方向
    out = QPointF(math.cos(end), -math.sin(end))
    head = width * (1.15 if small else 1.2)
    arrow = QPolygonF([at + out * head, at + forward * head * 1.45, at - out * head])
    amber = QLinearGradient(8, 8, 56, 56)
    for pos, color in ((0, "#fff3a0"), (.5, "#ffc21f"), (1, "#ff8a14")):
        amber.setColorAt(pos, QColor(color))
    if not tiny:  # 深色描边让箭头从盘片和底色上跳出来
        outline = QPen(QColor("#10224f"), width + (2.6 if small else 2.2))
        outline.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(outline)
        p.drawPath(arc)
        _shape(p, QColor("#10224f"), _pen("#10224f", 3), points=[(q.x(), q.y()) for q in arrow])
    pen = QPen(QBrush(amber), width)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(pen)
    p.drawPath(arc)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(amber))
    p.drawPolygon(arrow)
    if not small:
        shine = QPainterPath()
        inner = ring.adjusted(-1.6, -1.6, 1.6, 1.6)
        shine.arcMoveTo(inner, 130)
        shine.arcTo(inner, 130, 95)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(_pen("#fffbe0", 1.4))
        p.drawPath(shine)


def logo_image(size: int) -> QImage:
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(size / 64, size / 64)
    _draw_logo(painter, size)
    painter.end()
    return image


@lru_cache(maxsize=None)
def app_icon() -> QIcon:
    result = QIcon()
    for size in ICO_SIZES:
        result.addPixmap(QPixmap.fromImage(logo_image(size)))
    return result


def save_ico(path: Path = APP_ICO) -> None:
    """多尺寸 .ico（各尺寸以 PNG 存储，Vista 起支持）。"""
    blobs = []
    for size in ICO_SIZES:
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        logo_image(size).save(buffer, "PNG")
        blobs.append(bytes(data))
    offset = 6 + 16 * len(blobs)
    entries = b""
    for size, blob in zip(ICO_SIZES, blobs):
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(blob), offset)
        offset += len(blob)
    path.write_bytes(struct.pack("<HHH", 0, 1, len(blobs)) + entries + b"".join(blobs))


def save_logo_preview(path: Path = LOGO_PREVIEW) -> None:
    image = QImage(640, 320, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("#f3f5f8"))
    p = QPainter(image)
    p.setFont(QFont("Microsoft YaHei UI", 10))
    p.fillRect(QRectF(300, 190, 320, 110), QColor("#202733"))
    spots = ((256, 20, 20), (48, 320, 60), (32, 420, 76), (16, 510, 92), (48, 320, 212), (32, 420, 228),
             (16, 510, 244))
    for size, x, y in spots:
        p.drawImage(x, y, logo_image(size))
        p.setPen(QColor("#e8ecf3" if y > 190 else "#333d4d"))
        label_y = 282 if size == 256 else (264 if y > 190 else 112)
        p.drawText(QRectF(x - 20, label_y, size + 40, 20), Qt.AlignmentFlag.AlignCenter, f"{size}px")
    p.setPen(QColor("#333d4d"))
    p.drawText(QRectF(300, 14, 320, 30), Qt.AlignmentFlag.AlignCenter, "数据恢复工作台 · 盘片 + 找回弧箭头")
    p.end()
    image.save(str(path), "PNG")


# ---------------------------------------------------------------- 对外接口
def pixmap(name: str, size: int, ratio: float = 2.0) -> QPixmap:
    if name == "app":
        result = QPixmap.fromImage(logo_image(round(size * ratio)))
        result.setDevicePixelRatio(ratio)
        return result
    result = QPixmap(round(size * ratio), round(size * ratio))
    result.fill(Qt.GlobalColor.transparent)
    painter = QPainter(result)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(size * ratio / 64, size * ratio / 64)
    globals()[f"_draw_{name}"](painter)
    painter.end()
    result.setDevicePixelRatio(ratio)
    return result


def _disabled(source: QPixmap) -> QPixmap:
    """不可用状态：保留明暗层次的灰色。"""
    image = source.toImage().convertToFormat(QImage.Format.Format_ARGB32)
    for y in range(image.height()):
        for x in range(image.width()):
            c = image.pixelColor(x, y)
            gray = 80 + (c.red() * 30 + c.green() * 59 + c.blue() * 11) // 100 * 3 // 5
            image.setPixelColor(x, y, QColor(gray, gray, gray, c.alpha() * 7 // 10))
    result = QPixmap.fromImage(image)
    result.setDevicePixelRatio(source.devicePixelRatio())
    return result


@lru_cache(maxsize=None)
def icon(name: str, size: int = 32) -> QIcon:
    normal = pixmap(name, size)
    result = QIcon(normal)
    result.addPixmap(_disabled(normal), QIcon.Mode.Disabled)
    result.addPixmap(normal, QIcon.Mode.Selected)
    return result


if __name__ == "__main__":
    from PySide6.QtGui import QGuiApplication

    _app = QGuiApplication([])
    ASSETS.mkdir(exist_ok=True)
    save_ico()
    save_logo_preview()
    print(APP_ICO, LOGO_PREVIEW)
