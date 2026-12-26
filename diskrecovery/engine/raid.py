"""只读 RAID 虚拟读取器（JBOD / RAID0 / RAID1 / RAID5）。

成员是任何提供 ``size`` 与 ``read(offset, length)`` 的对象；本模块不打开文件
或设备，也没有写入接口。成员的第 0 字节即阵列数据区起点：若磁盘上有 RAID
超级块/控制器元数据等前导偏移，调用方须先切掉再传入。

参数含义:
  stripe_size  单个成员上的条带单元字节数（mdadm / 控制器界面里的 "chunk"）。
  chunk_size   单次向成员发起读取（含 XOR 重建）的最大字节数，只影响 I/O
               分块，不影响数据布局。
  missing      缺失/损坏成员的下标；缺失成员的位置可以直接填 None。

RAID5 布局与 Linux md（drivers/md/raid5.c raid5_compute_sector）一致。
n 个成员、第 r 个条带行、行内第 i 个数据单元 (0 <= i < n-1)：
  校验盘 p:  left-*  -> n-1 - r%n      right-* -> r%n
  数据盘:    *-symmetric  -> (p+1+i) % n
             *-asymmetric -> i if i < p else i+1
"""

JBOD = -1  # 与 md 的 LEVEL_LINEAR 同值；level 也接受字符串 "jbod"

LAYOUTS = ("left-symmetric", "left-asymmetric",
           "right-symmetric", "right-asymmetric")


class RaidError(Exception):
    pass


class RaidFormatError(RaidError):
    pass


class RaidDegradedError(RaidError):
    pass


def _positive_int(name, value):
    if not isinstance(value, int) or value <= 0:
        raise RaidFormatError(f"{name} 必须是正整数: {value!r}")
    return value


class RaidReader:
    def __init__(self, members, level: int, *, chunk_size=65536,
                 stripe_size=65536, layout="left-symmetric", missing=()):
        if isinstance(level, str) and level.lower() == "jbod":
            level = JBOD
        if level not in (JBOD, 0, 1, 5):
            raise RaidFormatError(f"不支持的 RAID 级别: {level!r}")
        self._level = level
        self._chunk = _positive_int("chunk_size", chunk_size)
        self._stripe = _positive_int("stripe_size", stripe_size)
        if level == 5 and layout not in LAYOUTS:
            raise RaidFormatError(f"未知的 RAID5 布局: {layout!r}")
        self._layout = layout

        self._members = list(members)
        count = len(self._members)
        if count == 0:
            raise RaidFormatError("阵列没有成员")
        if level == 5 and count < 2:
            raise RaidFormatError("RAID5 至少需要 2 个成员")

        bad = set(missing)
        if any(not isinstance(i, int) or not 0 <= i < count for i in bad):
            raise RaidFormatError(f"missing 下标无效: {missing!r}")
        bad.update(i for i, m in enumerate(self._members) if m is None)
        self._missing = frozenset(bad)

        tolerated = {JBOD: 0, 0: 0, 1: count - 1, 5: 1}[level]
        if len(bad) > tolerated:
            raise RaidDegradedError(
                f"缺失成员 {sorted(bad)}，超出可容忍数量 {tolerated}")

        self._sizes = {}
        for i, member in enumerate(self._members):
            if i in bad:
                continue
            size = getattr(member, "size", None)
            if (not isinstance(size, int) or size < 0
                    or not callable(getattr(member, "read", None))):
                raise RaidFormatError(f"成员 {i} 缺少有效的 size/read")
            self._sizes[i] = size

        smallest = min(self._sizes.values())
        if level == JBOD:
            self._size = sum(self._sizes.values())
        elif level == 1:
            self._size = smallest
        else:
            data_disks = count if level == 0 else count - 1
            self._size = smallest // self._stripe * self._stripe * data_disks

    @property
    def size(self) -> int:
        return self._size

    def read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0:
            raise ValueError("offset/length 不能为负")
        end = min(offset + length, self._size)
        out = bytearray()
        while offset < end:
            piece = self._read_piece(offset, end - offset)
            out += piece
            offset += len(piece)
        return bytes(out)

    def _read_piece(self, offset, want):
        """读取从 offset 起、位于单个成员单元内且不超过 chunk_size 的一段。"""
        want = min(want, self._chunk)
        if self._level == JBOD:
            for index in range(len(self._members)):
                size = self._sizes[index]
                if offset < size:
                    return self._member_read(index, offset,
                                             min(want, size - offset))
                offset -= size
        if self._level == 1:
            return self._member_read(min(self._sizes), offset, want)

        unit, inner = divmod(offset, self._stripe)
        want = min(want, self._stripe - inner)
        count = len(self._members)
        if self._level == 0:
            row, index = divmod(unit, count)
            return self._member_read(index, row * self._stripe + inner, want)

        row, data_index = divmod(unit, count - 1)
        index = self._raid5_disk(row, data_index)
        position = row * self._stripe + inner
        if index not in self._missing:
            return self._member_read(index, position, want)
        # 缺失盘 = 同一行其余所有成员（数据 + 校验）的异或
        value = 0
        for other in range(count):
            if other != index:
                value ^= int.from_bytes(
                    self._member_read(other, position, want), "little")
        return value.to_bytes(want, "little")

    def _raid5_disk(self, row, data_index):
        count = len(self._members)
        side, symmetry = self._layout.split("-")
        parity = row % count
        if side == "left":
            parity = count - 1 - parity
        if symmetry == "symmetric":
            return (parity + 1 + data_index) % count
        return data_index + (data_index >= parity)

    def _member_read(self, index, offset, length):
        try:
            data = self._members[index].read(offset, length)
        except OSError as exc:
            raise RaidDegradedError(
                f"成员 {index} 在偏移 {offset} 处读取失败: {exc}") from exc
        if len(data) != length:
            raise RaidFormatError(
                f"成员 {index} 在偏移 {offset} 处应返回 {length} 字节，"
                f"实际 {len(data)}")
        return bytes(data)
