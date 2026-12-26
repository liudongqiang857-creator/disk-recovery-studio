"""raid.py 合同测试；成员均为内存只读读取器。"""
import unittest


class Mem:
    """内存只读成员；记录单次最大读取长度。"""

    def __init__(self, data, short=0):
        self._data = bytes(data)
        self._short = short
        self.size = len(self._data)
        self.largest = 0

    def read(self, offset, length):
        self.largest = max(self.largest, length)
        chunk = self._data[offset:offset + length]
        return chunk[:len(chunk) - self._short]


S = 8  # 条带单元字节数

# 4 盘一个周期的真实布局（Linux md raid5.c），行=条带行，列=成员；数字=数据单元号
LAYOUT_TABLES = {
    "left-asymmetric":  ["0 1 2 P", "3 4 P 5", "6 P 7 8", "P 9 10 11"],
    "right-asymmetric": ["P 0 1 2", "3 P 4 5", "6 7 P 8", "9 10 11 P"],
    "left-symmetric":   ["0 1 2 P", "4 5 P 3", "8 P 6 7", "P 9 10 11"],
    "right-symmetric":  ["P 0 1 2", "5 P 3 4", "7 8 P 6", "9 10 11 P"],
}


def unit(n):
    return bytes((n * 37 + j * 11 + n * n + 1) % 256 for j in range(S))


def xor(blocks):
    out = bytearray(S)
    for block in blocks:
        for j, b in enumerate(block):
            out[j] ^= b
    return bytes(out)


def raid5_fixture(layout, periods=2):
    """按布局表生成 (4 个成员内容, 逻辑数据)。"""
    disks = [bytearray() for _ in range(4)]
    for period in range(periods):
        for row in LAYOUT_TABLES[layout]:
            cells = row.split()
            blocks = {c: unit(int(c) + 12 * period) for c in cells if c != "P"}
            parity = xor(blocks.values())
            for disk, cell in zip(disks, cells):
                disk += parity if cell == "P" else blocks[cell]
    logical = b"".join(unit(n) for n in range(12 * periods))
    return [bytes(d) for d in disks], logical


class TestRaidContract(unittest.TestCase):
    def test_public_module_and_reader(self):
        from diskrecovery.engine import raid
        self.assertTrue(hasattr(raid, "RaidReader"))
        self.assertTrue(hasattr(raid, "RaidDegradedError"))

    def check_reads(self, reader, expected):
        """整卷、任意 offset/length（含跨单元/跨成员/越界）逐字节比对。"""
        self.assertEqual(reader.size, len(expected))
        self.assertEqual(reader.read(0, len(expected)), expected)
        for offset in range(0, len(expected) + 3, 3):
            for length in (0, 1, 7, S, 29, len(expected) + 5):
                self.assertEqual(reader.read(offset, length),
                                 expected[offset:offset + length],
                                 (offset, length))

    def test_all_layouts_and_degraded_rebuild(self):
        from diskrecovery.engine import raid
        for layout in LAYOUT_TABLES:
            disks, logical = raid5_fixture(layout)
            for gone in (None, 0, 1, 2, 3):
                with self.subTest(layout=layout, gone=gone):
                    members = [Mem(d) for d in disks]
                    missing = () if gone is None else (gone,)
                    if gone is not None:
                        members[gone] = Mem(b"\xee" * len(disks[gone]))
                    reader = raid.RaidReader(
                        members, 5, stripe_size=S, chunk_size=4,
                        layout=layout, missing=missing)
                    self.check_reads(reader, logical)
                    self.assertLessEqual(max(m.largest for m in members), 4)
                    if gone is not None:
                        self.assertEqual(members[gone].largest, 0)
                        members[gone] = None  # 物理缺盘
                        self.check_reads(raid.RaidReader(
                            members, 5, stripe_size=S, layout=layout), logical)
            with self.subTest(layout=layout, gone="two"):
                with self.assertRaises(raid.RaidDegradedError):
                    raid.RaidReader([Mem(d) for d in disks], 5, stripe_size=S,
                                    layout=layout, missing=(0, 2)).read(0, 1)

    def test_jbod_raid0_raid1(self):
        from diskrecovery.engine import raid
        parts = [unit(1) + b"ab", b"", unit(2)[:5], unit(3) * 2]
        self.check_reads(raid.RaidReader([Mem(p) for p in parts], raid.JBOD),
                         b"".join(parts))

        # 最小成员只够 3 个整单元；多余尾部不得出现
        disks = [b"".join(unit(r * 3 + d) for r in range(3)) for d in range(3)]
        members = [Mem(disks[0] + b"tail"), Mem(disks[1] + unit(99)),
                   Mem(disks[2])]
        self.check_reads(raid.RaidReader(members, 0, stripe_size=S),
                         b"".join(unit(n) for n in range(9)))

        a, b = unit(4) * 3, unit(5) * 3
        mirrors = [Mem(a), Mem(b)]
        self.check_reads(raid.RaidReader(mirrors, 1), a)
        self.check_reads(raid.RaidReader(mirrors, 1, missing=(0,)), b)
        with self.assertRaises(raid.RaidDegradedError):
            raid.RaidReader(mirrors, 1, missing=(0, 1))
        with self.assertRaises(raid.RaidDegradedError):
            raid.RaidReader(mirrors, 0, missing=(0,))

    def test_short_member_read(self):
        from diskrecovery.engine import raid
        for level in (raid.JBOD, 0, 1, 5):
            members = [Mem(unit(i) * 2, short=1) for i in range(3)]
            with self.subTest(level=level), self.assertRaises(raid.RaidError):
                raid.RaidReader(members, level, stripe_size=S).read(0, S)

    def test_bounds_and_no_device_paths(self):
        from diskrecovery.engine import raid
        with self.assertRaises((ValueError, raid.RaidError)):
            raid.RaidReader([], 0, stripe_size=0)
        reader = raid.RaidReader([Mem(unit(0))], 0, stripe_size=S)
        for offset, length in ((-1, 1), (0, -1)):
            with self.assertRaises(ValueError):
                reader.read(offset, length)
        for kwargs in ({"stripe_size": 0}, {"chunk_size": 0}):
            with self.assertRaises(raid.RaidFormatError):
                raid.RaidReader([Mem(unit(0))], 0, **kwargs)
        with self.assertRaises(raid.RaidFormatError):
            raid.RaidReader([Mem(unit(0))] * 3, 5, layout="bogus")
        with self.assertRaises(raid.RaidFormatError):
            raid.RaidReader([], raid.JBOD)


if __name__ == "__main__":
    unittest.main()
