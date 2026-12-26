"""扩展特征扫描。

reader 只需提供 ``size`` 与 ``read(offset, length)``；本模块只读源数据，
任何一次读取都不超过 chunk_size。

confidence 含义：1.0 = 结构完整且有明确结束点（仅结构校验，不解码内容）；
小于 1.0 = 格式本身无结束标记，或数据截断/损坏，此时 length 只到已验证边界。
"""
from __future__ import annotations

import heapq
import os
import re
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path


class CarveError(Exception):
    """扫描/恢复错误基类。"""


class CarveFormatError(CarveError):
    """候选与数据源不符。"""


class CarvePathError(CarveError):
    """输出路径非法或越出输出目录。"""


@dataclass(frozen=True)
class CarveCandidate:
    offset: int
    length: int
    kind: str
    confidence: float
    extension: str


SUPPORTED_KINDS = ("gif", "bmp", "mp4", "mp3", "rar", "7z", "docx", "xlsx", "pptx")
_OFFICE = {
    "docx": b"word/document.xml",
    "xlsx": b"xl/workbook.xml",
    "pptx": b"ppt/presentation.xml",
}

_MAX_BLOCKS = 1_000_000          # 单个文件内 box/block/子块链的上限
_MAX_CD_SIZE = 64 << 20          # ZIP central directory
_MAX_CD_ENTRIES = 100_000
_MAX_7Z_HEADER = 64 << 20
_MAX_RAR5_HEADER = 2 << 20       # RAR5 技术说明规定的头上限
_MAX_EOCD_INDEX = 100_000


class _Source:
    """带单块缓存的只读视图；read 在 end 处截短。"""

    def __init__(self, reader, end, chunk_size):
        self.reader = reader
        self.end = end
        self.chunk = chunk_size
        self._base = 0
        self._buf = b""

    def raw(self, offset, length):
        length = min(length, self.chunk, self.end - offset)
        if length <= 0:
            return b""
        return bytes(self.reader.read(offset, length))[:length]

    def read(self, offset, length):
        length = max(0, min(length, self.end - offset))
        out = bytearray()
        while len(out) < length:
            pos = offset + len(out)
            i = pos - self._base
            if not 0 <= i < len(self._buf):
                self._base, self._buf = pos, self.raw(pos, self.chunk)
                i = 0
                if not self._buf:
                    break
            out += self._buf[i:i + length - len(out)]
        return bytes(out)

    def crc32(self, offset, length):
        crc = 0
        while length > 0:
            data = self.raw(offset, length)
            if not data:
                return None
            crc = zlib.crc32(data, crc)
            offset += len(data)
            length -= len(data)
        return crc


def _result(length, kind, confidence, extension=None):
    return (length, kind, confidence, extension or kind)


# --------------------------------------------------------------------------- GIF

def _gif(src, start, limit):
    head = src.read(start, 13)
    if len(head) < 13 or head[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    pos = start + 13
    if head[10] & 0x80:
        pos += 3 << ((head[10] & 7) + 1)
    if pos > limit:
        return None
    good, images, steps = None, 0, 0

    def take(n):
        nonlocal pos
        if pos + n > limit:
            return None
        data = src.read(pos, n)
        if len(data) != n:
            return None
        pos += n
        return data

    def skip_sub_blocks():
        nonlocal pos, steps
        while steps < _MAX_BLOCKS:
            steps += 1
            n = take(1)
            if n is None:
                return False
            if n[0] == 0:
                return True
            if pos + n[0] > limit:
                return False
            pos += n[0]
        return False

    while steps < _MAX_BLOCKS:
        steps += 1
        tag = take(1)
        if tag is None:
            break
        if tag == b"\x3b":
            return _result(pos - start, "gif", 1.0 if images else 0.5)
        if tag == b"\x21":
            if take(1) is None or not skip_sub_blocks():
                break
        elif tag == b"\x2c":
            desc = take(9)
            if desc is None:
                break
            if desc[8] & 0x80:
                pos += 3 << ((desc[8] & 7) + 1)
            code = take(1)
            if code is None or not 1 <= code[0] <= 11 or not skip_sub_blocks():
                break
            images += 1
        else:
            break
        good = pos
    return None if good is None else _result(good - start, "gif", 0.3)


# --------------------------------------------------------------------------- BMP

def _bmp(src, start, limit, max_size):
    head = src.read(start, 70)
    if len(head) < 26 or head[:2] != b"BM":
        return None
    size, reserved, off_bits, dib = struct.unpack_from("<IIII", head, 2)
    if reserved or dib not in (12, 16, 40, 52, 56, 64, 108, 124):
        return None
    header_end = 14 + dib
    if not header_end <= off_bits < size <= max_size or len(head) < min(header_end, 34):
        return None
    compression = 0
    if dib == 12:
        width, height, planes, bpp = struct.unpack_from("<HHHH", head, 18)
    else:
        width, height, planes, bpp = struct.unpack_from("<iiHH", head, 18)
        if dib >= 20:
            compression = struct.unpack_from("<I", head, 30)[0]
    if planes != 1 or width <= 0 or height == 0:
        return None
    if bpp not in (1, 4, 8, 16, 24, 32) and not (bpp == 0 and compression in (4, 5)):
        return None
    stride = 0
    if compression in (0, 3, 6):
        stride = (width * bpp + 31) // 32 * 4
        if off_bits + stride * abs(height) > size:
            return None
    avail = limit - start
    if size <= avail:
        return _result(size, "bmp", 1.0)
    if off_bits > avail:
        return None
    rows = (avail - off_bits) // stride if stride else 0
    return _result(off_bits + rows * stride, "bmp", 0.3)


# --------------------------------------------------------------------------- MP4

_TOP_BOXES = frozenset(
    b.encode("latin-1") for b in (
        "moov mdat free skip wide uuid meta mfra moof pdin sidx ssix styp "
        "prft emsg udta pnot PICT junk"
    ).split()
)


def _box(src, pos):
    """(size, type, header_len)；数据不足返回 None。size==0 表示“到文件尾”。"""
    head = src.read(pos, 16)
    if len(head) < 8:
        return None
    size, kind, header = struct.unpack_from(">I", head)[0], head[4:8], 8
    if size == 1:
        if len(head) < 16:
            return (-1, kind, 16)
        size, header = struct.unpack_from(">Q", head, 8)[0], 16
    return size, kind, header


def _mp4(src, start, limit):
    first = _box(src, start)
    if first is None:
        return None
    size, kind, header = first
    if kind != b"ftyp" or not header + 8 <= size <= 4096 or (size - header) % 4:
        return None
    if start + size > limit:
        return None
    brand = src.read(start + header, 4)
    if len(brand) != 4 or not all(32 <= c < 127 for c in brand):
        return None
    pos, seen, broken = start + size, set(), False
    for _ in range(_MAX_BLOCKS):
        box = _box(src, pos)
        if box is None:
            # 末尾不足一个 box 头：若像是被截掉的头则视为截断
            tail = src.read(pos, 8)
            broken = len(tail) >= 4 and tail[:3] == b"\x00\x00\x00" and tail[3] != 0
            break
        size, kind, header = box
        if kind not in _TOP_BOXES:
            break                      # 别的数据，或下一个文件的 ftyp
        if size < header or pos + size > limit:
            broken = True              # 含 size==0（到 EOF，长度不可证）
            break
        pos += size
        seen.add(kind)
    else:
        broken = True
    complete = b"moov" in seen and (b"mdat" in seen or b"moof" in seen)
    confidence = 0.4 if broken else (1.0 if complete else 0.5)
    ext = {b"qt  ": "mov", b"M4A ": "m4a", b"heic": "heic", b"avif": "avif"}.get(brand, "mp4")
    return _result(pos - start, "mp4", confidence, ext)


# --------------------------------------------------------------------------- MP3

_BITRATES = {
    (1, 1): (32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
    (1, 2): (32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
    (1, 3): (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    (2, 1): (32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
    (2, 2): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
    (2, 3): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


def _mp3_frame(head):
    """(frame_len, stream_key) 或 None。free-format（码率索引 0）不支持。"""
    if len(head) < 4 or head[0] != 0xFF or head[1] & 0xE0 != 0xE0:
        return None
    version, layer_bits = (head[1] >> 3) & 3, (head[1] >> 1) & 3
    br_index, sr_index = head[2] >> 4, (head[2] >> 2) & 3
    if version == 1 or layer_bits == 0 or br_index in (0, 15) or sr_index == 3 or head[3] & 3 == 2:
        return None
    layer, major = 4 - layer_bits, 1 if version == 3 else 2
    bitrate = _BITRATES[(major, layer)][br_index - 1] * 1000
    rate, padding = _RATES[version][sr_index], (head[2] >> 1) & 1
    if layer == 1:
        length = (12 * bitrate // rate + padding) * 4
    elif layer == 3 and major == 2:
        length = 72 * bitrate // rate + padding
    else:
        length = 144 * bitrate // rate + padding
    return length, (version, layer, sr_index)


def _mp3(src, start, limit):
    pos, tagged = start, False
    head = src.read(start, 10)
    if head[:3] == b"ID3":
        if len(head) < 10 or head[3] not in (2, 3, 4) or head[4] == 0xFF or any(c & 0x80 for c in head[6:10]):
            return None
        size = (head[6] << 21) | (head[7] << 14) | (head[8] << 7) | head[9]
        pos += 10 + size + (10 if head[3] == 4 and head[5] & 0x10 else 0)
        tagged = True
        if pos > limit:
            return None
    frames, key, truncated = 0, None, False
    while pos + 4 <= src.end:
        frame = _mp3_frame(src.read(pos, 4))
        if frame is None or (key is not None and frame[1] != key):
            break
        if pos + frame[0] > limit:
            truncated = True
            break
        pos, key, frames = pos + frame[0], frame[1], frames + 1
    if frames < 3:                      # 少于 3 个连续帧不足以排除随机 sync
        return None
    if not truncated and pos + 128 <= limit and src.read(pos, 3) == b"TAG":
        pos, tagged = pos + 128, True   # ID3v1
    confidence = 0.4 if truncated else (0.8 if tagged else 0.7)
    return _result(pos - start, "mp3", confidence)


# --------------------------------------------------------------------------- RAR

def _rar4(src, start, limit):
    pos, blocks, main_seen = start + 7, 0, False
    for _ in range(_MAX_BLOCKS):
        head = src.read(pos, 7)
        if len(head) < 7:
            break
        crc, btype, flags, hsize = struct.unpack("<HBHH", head)
        if not 0x72 < btype <= 0x7B or hsize < 7 or pos + hsize > limit:
            break
        full = src.read(pos, hsize)
        if len(full) != hsize or (not main_seen and btype != 0x73):
            break
        if btype in (0x73, 0x74, 0x7A, 0x7B):
            covered = full[2:13] if btype == 0x73 and flags & 0x02 else full[2:]
            if zlib.crc32(covered) & 0xFFFF != crc:
                break
        data = 0
        if flags & 0x8000 or btype in (0x74, 0x7A):
            if hsize < 11:
                break
            data = struct.unpack_from("<I", full, 7)[0]
            if btype in (0x74, 0x7A) and flags & 0x100:
                if hsize < 36:
                    break
                data |= struct.unpack_from("<I", full, 32)[0] << 32
        if pos + hsize + data > limit:
            break
        pos += hsize + data
        if btype == 0x7B:
            return _result(pos - start, "rar", 1.0)
        if btype == 0x73:
            main_seen = True
            if flags & 0x80:            # 头部加密，后续无法解析
                return _result(pos - start, "rar", 0.2)
        else:
            blocks += 1
    return _result(pos - start, "rar", 0.5 if blocks else 0.2) if main_seen else None


def _vint(data, i):
    value = 0
    for shift in range(0, 70, 7):
        if i >= len(data):
            break
        value |= (data[i] & 0x7F) << shift
        if not data[i] & 0x80:
            return value, i + 1
        i += 1
    raise ValueError("bad vint")


def _rar5(src, start, limit):
    pos, blocks, main_seen = start + 8, 0, False
    for _ in range(_MAX_BLOCKS):
        head = src.read(pos, 7)
        if len(head) < 6:
            break
        try:
            hsize, i = _vint(head[:7], 4)
            if i > 7 or not 2 <= hsize <= _MAX_RAR5_HEADER or pos + i + hsize > limit:
                break
            block = src.read(pos, i + hsize)
            if len(block) != i + hsize or zlib.crc32(block[4:]) != struct.unpack_from("<I", block)[0]:
                break
            btype, j = _vint(block, i)
            flags, j = _vint(block, j)
            if flags & 1:
                _, j = _vint(block, j)
            data = 0
            if flags & 2:
                data, j = _vint(block, j)
        except ValueError:
            break
        if pos + len(block) + data > limit:
            break
        pos += len(block) + data
        if btype == 5:
            return _result(pos - start, "rar", 1.0 if main_seen else 0.5)
        if btype == 4:                  # 归档加密头，后续无法解析
            return _result(pos - start, "rar", 0.2)
        if btype == 1:
            main_seen = True
        else:
            blocks += 1
    return _result(pos - start, "rar", 0.5 if blocks else 0.2) if main_seen else None


def _rar(src, start, limit):
    sig = src.read(start, 8)
    if sig[:7] == b"Rar!\x1a\x07\x00":
        return _rar4(src, start, limit)
    if sig == b"Rar!\x1a\x07\x01\x00":
        return _rar5(src, start, limit)
    return None


# --------------------------------------------------------------------------- 7z

def _7z(src, start, limit, max_size):
    head = src.read(start, 32)
    if len(head) < 32 or start + 32 > limit or head[:6] != b"7z\xbc\xaf\x27\x1c" or head[6] != 0:
        return None
    if zlib.crc32(head[12:32]) != struct.unpack_from("<I", head, 8)[0]:
        return None
    next_off, next_size, next_crc = struct.unpack_from("<QQI", head, 12)
    total = 32 + next_off + next_size
    if total > max_size or next_size > _MAX_7Z_HEADER:
        return None
    if start + total > limit:
        return _result(32, "7z", 0.3)
    ok = src.crc32(start + 32 + next_off, next_size) == next_crc
    return _result(total, "7z", 1.0 if ok else 0.5)


# --------------------------------------------------------------------------- ZIP / OOXML

class _EocdIndex:
    """增量扫描 EOCD，按其推算出的归档起点建索引，避免每个 PK 头重复向后搜索。"""

    def __init__(self, src, origin):
        self.src = src
        self.pos = origin
        self.tail = b""
        self.found = {}
        self.starts = []        # found 键的最小堆，用于增量淘汰

    def _record(self, at):
        """EOCD 位于 at：返回 (archive_start, info) 或 None。"""
        src = self.src
        rec = src.read(at, 22)
        if len(rec) < 22:
            return None
        disk, cd_disk, n_disk, count, cd_size, cd_off, comment = struct.unpack_from("<HHHHIIH", rec, 4)
        cd_end = at
        if count == 0xFFFF or cd_size == 0xFFFFFFFF or cd_off == 0xFFFFFFFF:
            z64 = src.read(at - 76, 76) if at >= 76 else b""
            if len(z64) == 76 and z64[:4] == b"PK\x06\x06" and z64[56:60] == b"PK\x06\x07":
                disk, cd_disk, n_disk, count, cd_size, cd_off = struct.unpack_from("<IIQQQQ", z64, 16)
                cd_end = at - 76
        if disk or cd_disk or n_disk != count:
            return None
        start = cd_end - cd_size - cd_off
        if start < 0 or cd_size > _MAX_CD_SIZE or not 0 < count <= _MAX_CD_ENTRIES:
            return None
        return start, (at + 22 + comment, cd_end - cd_size, cd_size, count)

    def lookup(self, start, limit):
        while self.starts and self.starts[0] < start:
            del self.found[heapq.heappop(self.starts)]
        if self.pos < start:
            self.pos, self.tail = start, b""
        while start not in self.found and len(self.found) < _MAX_EOCD_INDEX and self.pos < limit:
            data = self.src.raw(self.pos, self.src.chunk)
            if not data:
                break
            buf = self.tail + data
            base = self.pos - len(self.tail)
            self.pos += len(data)
            i = buf.find(b"PK\x05\x06")
            while i >= 0:
                rec = self._record(base + i)
                if rec and rec[0] >= start and rec[0] not in self.found:
                    if len(self.found) >= _MAX_EOCD_INDEX:
                        # 索引已满：停在这条未入表的记录上，裁剪后从这里继续
                        self.pos, self.tail = base + i, b""
                        return self.found.get(start)
                    self.found[rec[0]] = rec[1]
                    heapq.heappush(self.starts, rec[0])
                i = buf.find(b"PK\x05\x06", i + 1)
            self.tail = buf[-3:]
        return self.found.get(start)


def _zip64_fields(extra, values):
    """按 usize, csize, offset 顺序用 zip64 extra 替换 0xFFFFFFFF。"""
    i = 0
    while i + 4 <= len(extra):
        tag, size = struct.unpack_from("<HH", extra, i)
        if tag == 1:
            body, j = extra[i + 4:i + 4 + size], 0
            for k, v in enumerate(values):
                if v == 0xFFFFFFFF:
                    if j + 8 > len(body):
                        return None
                    values[k] = struct.unpack_from("<Q", body, j)[0]
                    j += 8
            break
        i += 4 + size
    return values


def _office(src, start, limit, eocds):
    head = src.read(start, 30)
    if len(head) < 30 or head[:4] != b"PK\x03\x04":
        return None
    if head[4] > 63 or not 0 < struct.unpack_from("<H", head, 26)[0] <= 4096:
        return None
    info = eocds.lookup(start, limit)
    if info is None:
        return None
    end, cd_pos, cd_size, count = info
    if end > limit:
        return None
    pos, cd_end, names = cd_pos, cd_pos + cd_size, set()
    wanted = set(_OFFICE.values()) | {b"[Content_Types].xml"}
    for _ in range(count):
        rec = src.read(pos, 46)
        if len(rec) < 46 or rec[:4] != b"PK\x01\x02":
            return None
        csize, usize, nlen, elen, clen = struct.unpack_from("<IIHHH", rec, 20)
        offset = struct.unpack_from("<I", rec, 42)[0]
        if pos + 46 + nlen + elen + clen > cd_end:
            return None
        name = src.read(pos + 46, nlen)
        fields = _zip64_fields(src.read(pos + 46 + nlen, elen), [usize, csize, offset])
        if fields is None:
            return None
        _, csize, offset = fields
        local_pos = start + offset
        local = src.read(local_pos, 30)
        if len(local) < 30 or local[:4] != b"PK\x03\x04":
            return None
        lname, lextra = struct.unpack_from("<HH", local, 26)
        if lname != nlen or src.read(local_pos + 30, lname) != name:
            return None
        if local_pos + 30 + lname + lextra + csize > cd_pos:
            return None
        if name in wanted:
            names.add(name)
        pos += 46 + nlen + elen + clen
    if pos != cd_end:
        return None
    for kind, part in _OFFICE.items():
        if part in names:
            return _result(end - start, kind, 1.0 if b"[Content_Types].xml" in names else 0.7)
    return None


# --------------------------------------------------------------------------- scan

# (family, magic 正则, 文件起点相对命中位置的偏移)
_MAGICS = {
    "gif": (rb"GIF8[79]a", 0),
    "bmp": (rb"BM", 0),
    "mp4": (rb"ftyp", -4),
    "mp3": (rb"ID3|\xff[\xe2-\xff][\x10-\xeb]", 0),
    "rar": (rb"Rar!\x1a\x07", 0),
    "7z": (rb"7z\xbc\xaf\x27\x1c", 0),
    "zip": (rb"PK\x03\x04", 0),
}
_OVERLAP = 8


def scan(reader, *, kinds=None, start=0, end=None, chunk_size=65536,
         max_file_size=1 << 30, max_candidates=10000):
    """返回按 offset 升序的 CarveCandidate 迭代器。"""
    if chunk_size <= 0 or max_file_size <= 0:
        raise ValueError("chunk_size 和 max_file_size 必须为正数")
    if max_candidates < 0 or start < 0 or (end is not None and (end < 0 or end < start)):
        raise ValueError("start/end/max_candidates 无效")
    if kinds is None:
        wanted = set(SUPPORTED_KINDS)
    else:
        wanted = {kinds} if isinstance(kinds, str) else set(kinds)
        if not wanted or not wanted <= set(SUPPORTED_KINDS):
            raise ValueError("kinds 无效，支持: " + ",".join(SUPPORTED_KINDS))
    end = reader.size if end is None else min(end, reader.size)
    return _scan(reader, wanted, start, end, chunk_size, max_file_size, max_candidates)


def _scan(reader, wanted, start, end, chunk_size, max_file_size, max_candidates):
    if max_candidates == 0 or start >= end:
        return
    families = {"zip" if k in _OFFICE else k for k in wanted}
    patterns = [(f, re.compile(rb"(?=" + _MAGICS[f][0] + rb")"), _MAGICS[f][1])
                for f in _MAGICS if f in families]
    feed = _Source(reader, end, chunk_size)      # 只做顺序读取
    src = _Source(reader, end, chunk_size)       # 解析用缓存
    eocds = _EocdIndex(_Source(reader, end, chunk_size), start)
    parsers = {
        "gif": lambda s, lim: _gif(src, s, lim),
        "bmp": lambda s, lim: _bmp(src, s, lim, max_file_size),
        "mp4": lambda s, lim: _mp4(src, s, lim),
        "mp3": lambda s, lim: _mp3(src, s, lim),
        "rar": lambda s, lim: _rar(src, s, lim),
        "7z": lambda s, lim: _7z(src, s, lim, max_file_size),
        "zip": lambda s, lim: _office(src, s, lim, eocds),
    }
    covered_all, covered = start, {}
    pending, buf, base, searched, count = [], b"", start, start, 0
    read_pos, done = start, False
    while not done:
        data = feed.raw(read_pos, chunk_size)
        read_pos += len(data)
        done = not data or read_pos >= end
        buf += data
        # 只搜索能看到完整 magic 的位置
        upto = base + len(buf) - (0 if done else _OVERLAP)
        if upto > searched:
            for family, pattern, delta in patterns:
                for match in pattern.finditer(buf, searched - base):
                    hit = base + match.start()
                    if hit >= upto:
                        break
                    if hit + delta >= start:
                        heapq.heappush(pending, (hit + delta, family))
            searched = upto
            buf, base = buf[searched - base:], searched
        # 起点早于 ready 的命中不会再被后续数据插队，保证输出有序
        ready = end if done else searched - 4
        while pending and pending[0][0] < ready:
            offset, family = heapq.heappop(pending)
            if offset < covered_all or offset < covered.get(family, 0):
                continue
            found = parsers[family](offset, min(end, offset + max_file_size))
            if found is None:
                continue
            length, kind, confidence, extension = found
            if length <= 0 or kind not in wanted:
                continue
            covered[family] = offset + length
            if confidence >= 1.0:
                covered_all = max(covered_all, offset + length)
            yield CarveCandidate(offset, length, kind, confidence, extension)
            count += 1
            if count >= max_candidates:
                return


# --------------------------------------------------------------------------- recover

def iter_recovered(reader, candidate, *, chunk_size=65536):
    """分块产出候选内容；源数据短读时抛 CarveError。"""
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须为正数")
    if candidate.offset < 0 or candidate.length < 0:
        raise ValueError("offset/length 不能为负")
    if candidate.offset + candidate.length > reader.size:
        raise CarveFormatError("候选超出数据源范围")
    return _iter(reader, candidate.offset, candidate.length, chunk_size)


def _iter(reader, offset, remaining, chunk_size):
    while remaining > 0:
        want = min(chunk_size, remaining)
        data = bytes(reader.read(offset, want))[:want]
        if not data:
            raise CarveError(f"读取中断于偏移 {offset}")
        yield data
        offset += len(data)
        remaining -= len(data)


def recover_candidate(reader, candidate, output_dir, *, on_conflict="error"):
    """写入 output_dir，返回文件路径；从不覆盖。on_conflict: "error" | "rename"。"""
    if on_conflict not in ("error", "rename"):
        raise ValueError('on_conflict 只能是 "error" 或 "rename"')
    extension = candidate.extension
    if not isinstance(extension, str) or not re.fullmatch(r"[A-Za-z0-9]{1,8}", extension):
        raise CarvePathError(f"非法扩展名: {extension!r}")
    chunks = iter_recovered(reader, candidate)
    out = Path(output_dir)
    if out.exists() and not out.is_dir():
        raise CarvePathError(f"输出路径不是目录: {out}")
    out.mkdir(parents=True, exist_ok=True)
    out = out.resolve()
    stem = f"carved_{candidate.offset:012x}"
    target = out / f"{stem}.{extension}"
    number = 1
    while True:
        try:
            handle = open(target, "xb")
            break
        except FileExistsError:
            if on_conflict == "error":
                raise
            number += 1
            target = out / f"{stem}_{number}.{extension}"
    try:
        with handle:
            for data in chunks:
                handle.write(data)
    except BaseException:
        os.unlink(target)               # 只删除本次刚创建的半成品
        raise
    return target
