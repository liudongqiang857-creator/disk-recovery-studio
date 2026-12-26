"""carve_ext.py 合同测试；夹具全部在内存中按真实格式构造。"""
import io
import struct
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock


class R:
    """内存只读器，记录单次最大读取长度。"""

    def __init__(self, data):
        self.data = bytes(data)
        self.size = len(self.data)
        self.largest = 0

    def read(self, offset, length):
        self.largest = max(self.largest, length)
        return self.data[offset:offset + length]


def gif():
    return (b"GIF89a" + struct.pack("<HHBBB", 1, 1, 0x80, 0, 0) + b"\0\0\0\xff\xff\xff"
            + b"\x21\xf9\x04\0\0\0\0\0" + b"\x2c" + struct.pack("<HHHHB", 0, 0, 1, 1, 0)
            + b"\x02\x02\x44\x01\0" + b"\x3b")


def bmp():
    pixels = b"\x10\x20\x30\0" * 2
    return (b"BM" + struct.pack("<IHHI", 54 + len(pixels), 0, 0, 54)
            + struct.pack("<IiiHHIIiiII", 40, 1, 2, 1, 24, 0, len(pixels), 2835, 2835, 0, 0) + pixels)


def box(kind, body):
    return struct.pack(">I", 8 + len(body)) + kind + body


def mp4():
    large = struct.pack(">I", 1) + b"mdat" + struct.pack(">Q", 16 + 100) + b"\x11" * 100
    return box(b"ftyp", b"isom\0\0\x02\0isommp41") + box(b"moov", box(b"mvhd", b"\0" * 100)) + large


def mp3(frames=5):
    frame = b"\xff\xfb\x90\x00" + b"\0" * 413          # MPEG1 L3 128k 44.1k = 417 字节
    return b"ID3\x03\0\0\0\0\0\x0a" + b"\0" * 10 + frame * frames


def rar4_block(kind, flags, rest=b"", data=b""):
    body = struct.pack("<BHH", kind, flags, 7 + len(rest)) + rest
    return struct.pack("<H", zlib.crc32(body) & 0xFFFF) + body + data


def rar4():
    payload = b"hello rar4"
    fields = struct.pack("<IIBIIBBHI", len(payload), len(payload), 2, zlib.crc32(payload),
                         0, 29, 0x30, 5, 0x20) + b"a.txt"
    return (b"Rar!\x1a\x07\x00" + rar4_block(0x73, 0, b"\0" * 6)
            + rar4_block(0x74, 0x8000, fields, payload) + rar4_block(0x7B, 0x4000))


def rar5_block(fields, data=b""):
    body = bytes([len(fields)]) + fields
    return struct.pack("<I", zlib.crc32(body)) + body + data


def rar5():
    payload = b"hello rar5"
    file_block = bytes([2, 2, len(payload), 0, len(payload), 0, 0, 0, 5]) + b"a.txt"
    return (b"Rar!\x1a\x07\x01\x00" + rar5_block(b"\x01\x00\x00")
            + rar5_block(file_block, payload) + rar5_block(b"\x05\x00\x00"))


def sevenz():
    packed, header = b"\x55" * 40, b"\x01\x00"
    tail = struct.pack("<QQI", len(packed), len(header), zlib.crc32(header))
    return (b"7z\xbc\xaf\x27\x1c\x00\x04" + struct.pack("<I", zlib.crc32(tail)) + tail
            + packed + header)


class _Stream(io.RawIOBase):
    """不可 seek 的输出，迫使 zipfile 写数据描述符。"""

    def __init__(self):
        self.buf = bytearray()

    def writable(self):
        return True

    def write(self, data):
        self.buf += data
        return len(data)


def office(part, *, stream=False, comment=b""):
    out = _Stream() if stream else io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr(part, "<x>" + "data " * 200 + "</x>")
        archive.comment = comment
    return bytes(out.buf) if stream else out.getvalue()


FIXTURES = (
    ("gif", gif), ("bmp", bmp), ("mp4", mp4), ("mp3", mp3), ("rar", rar4), ("rar", rar5),
    ("7z", sevenz),
    ("docx", lambda: office("word/document.xml")),
    ("xlsx", lambda: office("xl/workbook.xml", stream=True)),
    ("pptx", lambda: office("ppt/presentation.xml", comment=b"note")),
)
PAD = b"\0" * 33


class TestCarveExtContract(unittest.TestCase):
    def test_public_api(self):
        from diskrecovery.engine import carve_ext
        for name in ("scan", "iter_recovered", "recover_candidate", "CarveCandidate"):
            self.assertTrue(hasattr(carve_ext, name), name)

    def test_real_format_lengths_and_chunking(self):
        from diskrecovery.engine import carve_ext
        blob, expected = bytearray(PAD), []
        for kind, make in FIXTURES:
            data = make()
            expected.append((len(blob), len(data), kind))
            blob += data + PAD
        for chunk in (1, 5, 64, 65536):          # 含 magic 跨 chunk
            reader = R(blob)
            found = list(carve_ext.scan(reader, chunk_size=chunk))
            self.assertEqual([(c.offset, c.length, c.kind) for c in found], expected, chunk)
            self.assertLessEqual(reader.largest, chunk)
            for c in found:
                if c.kind == "mp3":              # MP3 无结束标记，不得声称完整
                    self.assertLess(c.confidence, 1)
                else:
                    self.assertEqual(c.confidence, 1.0, c)
                pieces = list(carve_ext.iter_recovered(reader, c, chunk_size=chunk))
                self.assertTrue(all(len(p) <= chunk for p in pieces))
                self.assertEqual(b"".join(pieces), bytes(blob[c.offset:c.offset + c.length]))

    def test_adjacent_mp4_are_not_merged(self):
        from diskrecovery.engine import carve_ext
        first, n = mp4(), len(mp4())
        found = list(carve_ext.scan(R(first + mp4())))
        self.assertEqual([(c.offset, c.length, c.kind, c.confidence) for c in found],
                         [(0, n, "mp4", 1.0), (n, n, "mp4", 1.0)])

    def test_full_eocd_index_does_not_lose_later_archives(self):
        from diskrecovery.engine import carve_ext
        parts = [("docx", office("word/document.xml")), ("xlsx", office("xl/workbook.xml")),
                 ("pptx", office("ppt/presentation.xml"))]
        blob, expected = bytearray(), []
        for kind, data in parts:
            expected.append((len(blob), len(data), kind))
            blob += data
        for cap in (1, 2):
            for chunk in (7, 65536):
                with self.subTest(cap=cap, chunk=chunk), mock.patch.object(carve_ext, "_MAX_EOCD_INDEX", cap):
                    found = list(carve_ext.scan(R(blob), chunk_size=chunk))
                    self.assertEqual([(c.offset, c.length, c.kind) for c in found], expected)

    def test_many_small_zips_do_bounded_work(self):
        from diskrecovery.engine import carve_ext
        one, count = office("word/document.xml"), 1500      # 超过旧的 1024 裁剪阈值
        reader = R(one * count)
        record, lookup = carve_ext._EocdIndex._record, carve_ext._EocdIndex.lookup
        calls, sizes, tables = [], [], []

        def counted_record(index, at):
            calls.append(at)
            return record(index, at)

        def watched_lookup(index, start, limit):
            info = lookup(index, start, limit)
            sizes.append(len(index.found))
            tables.append(index.found)          # 持有引用，避免 id 被复用
            return info

        with mock.patch.object(carve_ext._EocdIndex, "_record", counted_record), \
                mock.patch.object(carve_ext._EocdIndex, "lookup", watched_lookup), \
                mock.patch.object(reader, "read", wraps=reader.read) as read:
            found = list(carve_ext.scan(reader, chunk_size=4096))
        self.assertEqual([c.offset for c in found], [i * len(one) for i in range(count)])
        self.assertEqual(len(calls), count)                 # 每个 EOCD 只解析一次
        self.assertEqual(len({id(t) for t in tables}), 1)   # 增量淘汰，不整表重建
        self.assertLessEqual(max(sizes), 4096 // len(one) + 2)
        total = sum(call.args[1] for call in read.call_args_list)
        self.assertLessEqual(total, 6 * reader.size)

    def test_full_eocd_index_does_not_reread(self):
        from diskrecovery.engine import carve_ext
        one = office("word/document.xml")
        reader = R(b"\0" * 10 + one + one)
        with mock.patch.object(carve_ext, "_MAX_EOCD_INDEX", 1):
            index = carve_ext._EocdIndex(carve_ext._Source(reader, reader.size, 65536), 0)
            self.assertIsNone(index.lookup(0, reader.size))
            with mock.patch.object(reader, "read", wraps=reader.read) as read:
                for start in range(10):
                    self.assertIsNone(index.lookup(start, reader.size))
                self.assertEqual(read.call_count, 0)
            self.assertIsNotNone(index.lookup(10, reader.size))
            self.assertIsNotNone(index.lookup(10 + len(one), reader.size))

    def test_truncated_is_low_confidence_and_bounded(self):
        from diskrecovery.engine import carve_ext
        for kind, make in FIXTURES:
            data = make()
            for cut in (1, len(data) // 3):
                with self.subTest(kind=kind, cut=cut):
                    short = data[:-cut]
                    for c in carve_ext.scan(R(short)):
                        self.assertLess(c.confidence, 1)
                        self.assertLessEqual(c.offset + c.length, len(short))
                    if kind in ("docx", "xlsx", "pptx"):
                        self.assertEqual(list(carve_ext.scan(R(short))), [])

    def test_wrong_lengths_and_bad_structures(self):
        from diskrecovery.engine import carve_ext
        bad_bmp = bytearray(bmp())
        struct.pack_into("<I", bad_bmp, 2, 20)
        bad_7z = bytearray(sevenz())
        bad_7z[12] ^= 1
        plain = io.BytesIO()
        with zipfile.ZipFile(plain, "w") as archive:
            archive.writestr("a.txt", "x")
        for data in (bytes(bad_bmp), bytes(bad_7z), plain.getvalue(), b"\xff\xfb\x90\x00" + b"x" * 999,
                     b"BM" + b"\xff" * 100, b"PK\x03\x04" + b"\xff" * 100):
            self.assertEqual(list(carve_ext.scan(R(data))), [], data[:8])

    def test_corrupted_bytes_never_break_bounds(self):
        from diskrecovery.engine import carve_ext
        for kind, make in FIXTURES:
            data = make()
            for i in range(0, len(data), 3):
                bad = bytearray(data)
                bad[i:i + 4] = b"\xff\xff\xff\xff"
                for c in carve_ext.scan(R(bad), chunk_size=64, max_file_size=1 << 16):
                    self.assertGreater(c.length, 0, (kind, i))
                    self.assertLessEqual(c.offset + c.length, len(bad), (kind, i))

    def test_size_range_and_count_limits(self):
        from diskrecovery.engine import carve_ext
        for kind, make in FIXTURES:
            data = make()
            limit = len(data) - 1
            for c in carve_ext.scan(R(data), max_file_size=limit):
                self.assertLessEqual(c.length, limit, kind)
                self.assertLess(c.confidence, 1, kind)
            for c in carve_ext.scan(R(data), end=limit):
                self.assertLessEqual(c.offset + c.length, limit, kind)
        two = R(gif() + gif())
        self.assertEqual(len(list(carve_ext.scan(two, max_candidates=1))), 1)
        self.assertEqual([c.offset for c in carve_ext.scan(two, start=1)], [len(gif())])
        self.assertEqual(list(carve_ext.scan(two, kinds=["bmp"])), [])

    def test_recover_safely(self):
        from diskrecovery.engine import carve_ext
        reader = R(gif())
        candidate = next(carve_ext.scan(reader))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            path = carve_ext.recover_candidate(reader, candidate, out)
            self.assertEqual(path.read_bytes(), gif())
            with self.assertRaises(FileExistsError):
                carve_ext.recover_candidate(reader, candidate, out)
            other = carve_ext.recover_candidate(reader, candidate, out, on_conflict="rename")
            self.assertNotEqual(path, other)
            evil = carve_ext.CarveCandidate(0, 1, "gif", 1.0, "/../../x")
            with self.assertRaises(carve_ext.CarvePathError):
                carve_ext.recover_candidate(reader, evil, out)

    def test_limits_are_rejected(self):
        from diskrecovery.engine import carve_ext
        class R:
            size = 0
            def read(self, offset, length):
                return b""
        with self.assertRaises(ValueError):
            list(carve_ext.scan(R(), chunk_size=0))
        for kwargs in ({"start": -1}, {"end": -1}, {"max_file_size": -1}, {"max_candidates": -1}):
            with self.assertRaises(ValueError):
                list(carve_ext.scan(R(), **kwargs))


if __name__ == "__main__":
    unittest.main()
