import argparse
import io
import itertools
import json
import struct
import tempfile
import unittest
import uuid
import zlib
from pathlib import Path

from diskrecovery.engine import exfat_gpt as m


SECTOR = 512


def put(buf, off, fmt, value):
    struct.pack_into(fmt, buf, off, value)


def mbr_entry(buf, slot, typ, start, count, status=0):
    off = 446 + slot * 16
    buf[off] = status
    buf[off + 4] = typ
    put(buf, off + 8, '<I', start)
    put(buf, off + 12, '<I', count)


def gpt_header(disk, lba, backup, first, last, entries_lba, entries, entry_size=128,
               disk_guid=None, corrupt=False):
    h = bytearray(SECTOR)
    h[:8] = b'EFI PART'
    put(h, 8, '<I', 0x00010000)
    put(h, 12, '<I', 92)
    put(h, 24, '<Q', lba)
    put(h, 32, '<Q', backup)
    put(h, 40, '<Q', first)
    put(h, 48, '<Q', last)
    h[56:72] = (disk_guid or uuid.UUID('12345678-1234-5678-9abc-def012345678')).bytes_le
    put(h, 72, '<Q', entries_lba)
    put(h, 80, '<I', len(entries) // entry_size)
    put(h, 84, '<I', entry_size)
    put(h, 88, '<I', zlib.crc32(entries) & 0xffffffff)
    put(h, 16, '<I', 0)
    put(h, 16, '<I', zlib.crc32(h[:92]) & 0xffffffff)
    if corrupt:
        h[16] ^= 1
    disk[lba * SECTOR:(lba + 1) * SECTOR] = h


def gpt_disk(backup_ok=False):
    disk = bytearray(80 * SECTOR)
    disk[510:512] = b'\x55\xaa'
    mbr_entry(disk, 0, 0xee, 1, 79)
    typ = uuid.UUID('ebd0a0a2-b9e5-4433-87c0-68b6b72699c7')
    unique = uuid.UUID('aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee')
    ent = bytearray(128)
    ent[:16] = typ.bytes_le
    ent[16:32] = unique.bytes_le
    put(ent, 32, '<Q', 34)
    put(ent, 40, '<Q', 40)
    put(ent, 48, '<Q', 7)
    ent[56:64] = 'DATA'.encode('utf-16le')
    entries = bytes(ent)
    gpt_header(disk, 1, 79, 34, 70, 2, entries, corrupt=True)
    disk[2 * SECTOR:2 * SECTOR + len(entries)] = entries
    if backup_ok:
        disk[78 * SECTOR:78 * SECTOR + len(entries)] = entries
        gpt_header(disk, 79, 1, 34, 70, 78, entries)
    return disk


def mbr_disk(with_ebr=True):
    disk = bytearray(40 * SECTOR)
    disk[510:512] = b'\x55\xaa'
    mbr_entry(disk, 0, 0x07, 2048, 100, 0x80)
    mbr_entry(disk, 1, 0x0f, 10, 20)
    if with_ebr:
        e = disk[10 * SECTOR:11 * SECTOR]
        e[510:512] = b'\x55\xaa'
        mbr_entry(e, 0, 0x83, 1, 3)
        mbr_entry(e, 1, 0x0f, 5, 10)
        disk[10 * SECTOR:11 * SECTOR] = e
        e2 = bytearray(SECTOR)
        e2[510:512] = b'\x55\xaa'
        mbr_entry(e2, 0, 0x83, 1, 2)
        disk[15 * SECTOR:16 * SECTOR] = e2
    return disk


class ReaderTests(unittest.TestCase):
    def test_bytes_and_slice_bounds(self):
        r = m.BytesReader(b'abcdef')
        self.assertEqual(r.read(4, 9), b'ef')
        self.assertEqual(r.read(9, 1), b'')
        with self.assertRaises(ValueError): r.read(-1, 1)
        s = m.SliceReader(r, 2, 3)
        self.assertEqual((s.size, s.read(0, 9)), (3, b'cde'))
        with self.assertRaises(ValueError): m.SliceReader(r, -1, 1)

    def test_file_reader_rejects_device_prefix(self):
        with self.assertRaises(ValueError): m.FileReader(r'\\.\PhysicalDrive0')


class PartitionTests(unittest.TestCase):
    def test_gpt_backup_fallback_and_guid_name(self):
        table = m.parse_partition_table(m.BytesReader(gpt_disk(True)))
        self.assertEqual((table.scheme, table.source), ('GPT', 'backup_gpt'))
        self.assertTrue(table.warnings)
        p = table.partitions[0]
        self.assertEqual((p.index, p.name, p.type_guid, p.unique_guid),
                         (1, 'DATA', 'ebd0a0a2-b9e5-4433-87c0-68b6b72699c7',
                          'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'))

    def test_gpt_both_bad(self):
        with self.assertRaises(m.PartitionTableError):
            m.parse_partition_table(m.BytesReader(gpt_disk(False)))

    def test_mbr_ebr_and_open_partition(self):
        table = m.parse_partition_table(m.BytesReader(mbr_disk()))
        self.assertEqual(table.scheme, 'MBR')
        self.assertEqual([p.kind for p in table.partitions], ['primary', 'extended', 'logical', 'logical'])
        self.assertEqual(table.partitions[2].start_lba, 11)
        first = table.partitions[0]
        source = bytearray((2048 + 100) * SECTOR)
        source[2048 * SECTOR:2048 * SECTOR + 4] = b'PART'
        view = m.open_partition(m.BytesReader(source), first)
        self.assertEqual((view.size, view.read(0, 4)), (first.size_bytes, b'PART'))
        # spec 3.3: a partition lying beyond the end of the source yields an empty view
        self.assertEqual(m.open_partition(m.BytesReader(b'x' * 4096), first).size, 0)

    def test_empty_mbr_is_valid(self):
        disk = bytearray(SECTOR); disk[510:512] = b'\x55\xaa'
        self.assertEqual(m.parse_partition_table(m.BytesReader(disk)).partitions, ())


FAT_SECTOR = 24   # exFAT: FatOffset >= 24 (main + backup boot regions)
HEAP = 32         # cluster 2 starts here
CLUSTERS = 30
EOC = 0xffffffff


def cluster_off(cluster):
    return (HEAP + cluster - 2) * SECTOR


def exfat_image(*, bitmap=True, deleted=False):
    # Minimal but structurally faithful exFAT: 512-byte sectors, one cluster/sector.
    disk = bytearray(64 * SECTOR)
    b = disk[:SECTOR]
    b[0:3] = b'\xeb\x76\x90'
    b[3:11] = b'EXFAT   '
    put(b, 72, '<Q', 64); put(b, 80, '<I', FAT_SECTOR); put(b, 84, '<I', 1)
    put(b, 88, '<I', HEAP); put(b, 92, '<I', CLUSTERS); put(b, 96, '<I', 2)
    put(b, 104, '<H', 0x0100)
    b[108] = 9; b[109] = 0; b[110] = 1; b[510:512] = b'\x55\xaa'
    disk[:SECTOR] = b
    for index, value in ((0, 0xfffffff8), (1, EOC), (2, EOC), (5, EOC)):
        put(disk, FAT_SECTOR * SECTOR + index * 4, '<I', value)
    # cluster 2 root directory, cluster 3 file data, cluster 5 allocation bitmap.
    root = bytearray(SECTOR)
    root[0] = 0x01  # unused slot; 0x00 would terminate the directory
    if bitmap:
        root[0] = 0x81; root[1] = 0; put(root, 20, '<I', 5); put(root, 24, '<Q', 4)
    root[32:32 + 2] = b'\x83\x00'; root[33] = 3; root[34:40] = 'VOL'.encode('utf-16le')
    typ = 0x05 if deleted else 0x85; sec = 2
    root[64] = typ; root[65] = sec
    root[96] = 0x40 if deleted else 0xc0
    root[96 + 1] = 0x03; root[96 + 3] = 5  # AllocationPossible|NoFatChain, NameLength
    put(root, 96 + 8, '<Q', 3); put(root, 96 + 20, '<I', 3); put(root, 96 + 24, '<Q', 3)
    root[128] = 0x41 if deleted else 0xc1
    root[128 + 2:128 + 12] = 'A.TXT'.encode('utf-16le')
    disk[cluster_off(2):cluster_off(3)] = root
    disk[cluster_off(3):cluster_off(4)] = b'abc' + b'\0' * (SECTOR - 3)
    if bitmap:  # clusters 2 (root) and 5 (bitmap) used; cluster 3 free, as the draft intended
        disk[cluster_off(5)] = 0b1001
    return disk


class ExFatTests(unittest.TestCase):
    def vol(self, **kw): return m.ExFatVolume(m.BytesReader(exfat_image(**kw)))

    def test_boot_label_bitmap_and_cluster(self):
        v = self.vol()
        self.assertEqual((v.volume_label, v.has_bitmap, v.cluster_to_offset(3)), ('VOL', True, (HEAP + 1) * SECTOR))
        self.assertFalse(v.is_cluster_allocated(3))
        with self.assertRaises(ValueError): v.cluster_to_offset(1)

    def test_entries_find_and_file_read(self):
        v = self.vol(deleted=False)
        es = v.list_entries(include_deleted=False)
        self.assertEqual(len(es), 1)
        self.assertEqual((es[0].path, es[0].recovery_quality), ('/A.TXT', 'normal'))
        self.assertEqual(v.read_file(es[0]), b'abc')
        self.assertEqual(v.find_entry(' a.txt/ ', include_deleted=False), es[0])

    def test_deleted_quality_and_chunks(self):
        v = self.vol(deleted=True)
        e = v.list_entries()[0]
        self.assertEqual((e.deleted, e.recovery_quality, list(v.iter_file_chunks(e, 2))),
                         (True, 'good', [b'ab', b'c']))

    def test_directory_entry_corruption_is_skipped(self):
        image = exfat_image()
        image[cluster_off(2) + 65] = 1
        self.assertEqual(m.ExFatVolume(m.BytesReader(image)).list_entries(), [])

    def test_recovery_is_exclusive_and_rejects_traversal(self):
        v = self.vol(deleted=True); e = v.list_entries()[0]
        with tempfile.TemporaryDirectory() as td:
            out = v.recover_file(e, td)
            self.assertEqual(out.read_bytes(), b'abc')
            with self.assertRaises(m.RecoveryError): v.recover_file(e, td)
        bad = m.ExFatEntry('../x', '/../../x', False, True, 3, 3, 3, True, 0, 'good')
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(m.RecoveryError): v.recover_file(bad, td)

    def test_invalid_boot_and_chunk_arguments(self):
        image = exfat_image(); image[3:11] = b'NOTEXFAT'
        with self.assertRaises(m.ExFatFormatError): m.ExFatVolume(m.BytesReader(image))
        v = self.vol()
        with self.assertRaises(ValueError): list(v.iter_file_chunks(v.list_entries()[0], 0))


def entry_set(name, first, size, *, deleted=False, no_fat_chain=False,
              valid=None, is_dir=False):
    raw = name.encode('utf-16le')
    names = [raw[i:i + 30] for i in range(0, len(raw), 30)]
    head = bytearray(32); head[0] = 0x85; head[1] = 1 + len(names)
    head[4] = 0x10 if is_dir else 0x20
    stream = bytearray(32); stream[0] = 0xc0
    stream[1] = 0x03 if no_fat_chain else 0x01
    stream[3] = len(raw) // 2
    put(stream, 8, '<Q', size if valid is None else valid)
    put(stream, 20, '<I', first); put(stream, 24, '<Q', size)
    items = [head, stream]
    for part in names:
        items.append(bytearray([0xc1, 0]) + part.ljust(30, b'\0'))
    if deleted:
        for item in items:
            item[0] &= 0x7f
    return b''.join(items)


def volume_image(*sets, fat=None, data=None, used=(), bitmap=True):
    disk = exfat_image(bitmap=bitmap)
    root = disk[cluster_off(2):cluster_off(2) + 64] + b''.join(sets)
    disk[cluster_off(2):cluster_off(3)] = root.ljust(SECTOR, b'\0')
    disk[cluster_off(3):cluster_off(4)] = bytes(SECTOR)
    for cluster, value in (fat or {}).items():
        put(disk, FAT_SECTOR * SECTOR + cluster * 4, '<I', value)
    for cluster, content in (data or {}).items():
        disk[cluster_off(cluster):cluster_off(cluster) + len(content)] = content
    if bitmap:
        mask = 0
        for cluster in (2, 5, *used):
            mask |= 1 << (cluster - 2)
        disk[cluster_off(5):cluster_off(5) + 4] = mask.to_bytes(4, 'little')
    return disk


def open_volume(*sets, **kw):
    return m.ExFatVolume(m.BytesReader(volume_image(*sets, **kw)))


def block(char):
    return char * SECTOR


class SpyReader(m.BytesReader):
    largest = 0

    def read(self, offset, length):
        self.largest = max(self.largest, length)
        return super().read(offset, length)


class RecoveryContentTests(unittest.TestCase):
    SIZE = 2 * SECTOR + 7
    DATA = {6: block(b'A'), 7: block(b'B'), 8: block(b'C'), 10: block(b'D')}
    CONTIGUOUS = block(b'A') + block(b'B') + b'C' * 7

    def recovered(self, volume, **kw):
        entry = volume.list_entries()[0]
        with tempfile.TemporaryDirectory() as td:
            return entry, volume.recover_file(entry, td, **kw).read_bytes()

    def test_deleted_no_fat_chain_multi_cluster_ignores_fat(self):
        v = open_volume(entry_set('n.bin', 6, self.SIZE, deleted=True, no_fat_chain=True),
                        fat={6: 10, 10: EOC}, data=self.DATA)
        entry, content = self.recovered(v, chunk_size=100)
        self.assertEqual(list(v.iter_entry_clusters(entry)), [6, 7, 8])
        self.assertEqual((entry.recovery_quality, content), ('good', self.CONTIGUOUS))

    def test_deleted_file_with_zeroed_fat_assumes_contiguous(self):
        v = open_volume(entry_set('z.bin', 6, self.SIZE, deleted=True), data=self.DATA)
        entry, content = self.recovered(v)
        self.assertEqual((entry.recovery_quality, content), ('good', self.CONTIGUOUS))

    def test_live_file_with_zeroed_fat_is_not_guessed(self):
        v = open_volume(entry_set('z.bin', 6, self.SIZE), data=self.DATA, used=(6, 7, 8))
        self.assertEqual(v.read_file(v.list_entries()[0]), block(b'A'))

    def test_fragmented_fat_chain_order(self):
        v = open_volume(entry_set('f.bin', 10, self.SIZE), data=self.DATA,
                        fat={10: 6, 6: 8, 8: EOC}, used=(6, 8, 10))
        entry = v.list_entries()[0]
        self.assertEqual(v.read_file(entry), block(b'D') + block(b'A') + b'C' * 7)

    def test_chunks_are_bounded_and_streamed(self):
        image = volume_image(entry_set('c.bin', 6, self.SIZE, no_fat_chain=True),
                             data=self.DATA, used=(6, 7, 8))
        reader = SpyReader(image)
        v = m.ExFatVolume(reader)
        entry = v.list_entries()[0]
        for size in (1, 100, SECTOR, 4096):
            reader.largest = 0
            chunks = list(v.iter_file_chunks(entry, size))
            self.assertEqual(b''.join(chunks), self.CONTIGUOUS)
            self.assertTrue(all(0 < len(c) <= size for c in chunks))
            self.assertLessEqual(reader.largest, size)

    def test_data_past_valid_length_reads_as_zero(self):
        v = open_volume(entry_set('v.bin', 6, self.SIZE, no_fat_chain=True, valid=10),
                        data=self.DATA, used=(6, 7, 8))
        self.assertEqual(v.read_file(v.list_entries()[0]), b'A' * 10 + bytes(self.SIZE - 10))

    def test_overwritten_and_partial_quality(self):
        item = entry_set('q.bin', 6, self.SIZE, deleted=True, no_fat_chain=True)
        for used, quality in (((6, 7, 8), 'overwritten'), ((7,), 'partial'), ((), 'good')):
            self.assertEqual(open_volume(item, used=used).list_entries()[0].recovery_quality, quality)
        self.assertEqual(open_volume(item, bitmap=False).list_entries()[0].recovery_quality, 'unknown')

    def test_existing_file_is_never_overwritten(self):
        v = self.volume_abc()
        entry = v.list_entries()[0]
        for preserve in (True, False):
            with tempfile.TemporaryDirectory() as td:
                existing = Path(td) / 'A.TXT'
                existing.write_bytes(b'original content')
                with self.assertRaises(m.RecoveryError):
                    v.recover_file(entry, td, preserve_tree=preserve)
                self.assertEqual(existing.read_bytes(), b'original content')

    def volume_abc(self):
        return m.ExFatVolume(m.BytesReader(exfat_image(deleted=True)))

    def test_deleted_directory_child_recovers_into_tree(self):
        child = entry_set('in.txt', 7, 5, deleted=True, no_fat_chain=True)
        v = open_volume(entry_set('dir', 6, SECTOR, deleted=True, no_fat_chain=True, is_dir=True),
                        data={6: child, 7: b'hello'})
        entry = v.find_entry('/dir/in.txt')
        self.assertTrue(entry.deleted)
        with tempfile.TemporaryDirectory() as td:
            out = v.recover_file(entry, td)
            self.assertEqual((out.relative_to(Path(td).resolve()).as_posix(), out.read_bytes()),
                             ('dir/in.txt', b'hello'))


class DamagedDataTests(unittest.TestCase):
    def test_fat_loop_terminates(self):
        v = open_volume(entry_set('l.bin', 6, 100 << 30), fat={6: 7, 7: 6}, used=(6, 7))
        self.assertEqual(list(v.iter_entry_clusters(v.list_entries()[0])), [6, 7])

    def test_directory_cycle_terminates(self):
        v = open_volume(entry_set('d', 6, SECTOR, is_dir=True), fat={6: EOC}, used=(6,),
                        data={6: entry_set('again', 6, SECTOR, is_dir=True)})
        self.assertEqual([e.path for e in v.list_entries()], ['/d', '/d/again'])

    def test_truncated_source_stops_at_eof(self):
        image = volume_image(entry_set('t.bin', 6, 3 * SECTOR, no_fat_chain=True),
                             data={6: block(b'A')}, used=(6, 7, 8))
        v = m.ExFatVolume(m.BytesReader(image[:cluster_off(6) + 9]))
        self.assertEqual(v.read_file(v.list_entries()[0]), b'A' * 9)

    def test_unlocatable_deleted_file_leaves_no_output(self):
        v = open_volume(entry_set('u.bin', 0, 5, deleted=True))
        entry = v.list_entries()[0]
        self.assertEqual(entry.recovery_quality, 'unrecoverable')
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(m.RecoveryError): v.recover_file(entry, td)
            self.assertEqual(list(Path(td).iterdir()), [])

    def huge_volume(self, *sets):
        # tiny source whose boot sector claims ~268M clusters
        image = volume_image(*sets, used=(6,))
        put(image, 92, '<I', 0x10000000); put(image, 72, '<Q', 0x20000000)
        return image

    def test_huge_data_length_does_not_scan_whole_volume(self):
        class Bounded(m.ExFatVolume):
            calls = 0

            def is_cluster_allocated(self, cluster):
                self.calls += 1
                if self.calls > 1000:
                    raise AssertionError('unbounded cluster scan')
                return super().is_cluster_allocated(cluster)

        for no_fat_chain in (True, False):
            image = self.huge_volume(entry_set('h.bin', 7, 1 << 60, deleted=True,
                                               no_fat_chain=no_fat_chain))
            v = Bounded(m.BytesReader(image))
            self.assertEqual(v.list_entries()[0].recovery_quality, 'partial')

    def test_zero_tail_does_not_extend_past_source(self):
        image = self.huge_volume(entry_set('h.bin', 7, 1 << 40, no_fat_chain=True, valid=0))
        v = m.ExFatVolume(m.BytesReader(image))
        chunks = v.iter_file_chunks(v.list_entries()[0], SECTOR)
        total = sum(len(c) for c in itertools.islice(chunks, 1000))
        self.assertEqual(total, len(image) - cluster_off(7))

    def test_ebr_loop_is_reported(self):
        disk = mbr_disk()
        ebr = disk[15 * SECTOR:16 * SECTOR]
        mbr_entry(ebr, 1, 0x05, 5, 10)
        disk[15 * SECTOR:16 * SECTOR] = ebr
        table = m.parse_partition_table(m.BytesReader(disk))
        self.assertEqual(len(table.partitions), 4)
        self.assertTrue(table.warnings)

    def test_gpt_corrupt_array_or_huge_count_rejected(self):
        disk = gpt_disk(True)
        disk[78 * SECTOR] ^= 1
        with self.assertRaises(m.PartitionTableError):
            m.parse_partition_table(m.BytesReader(disk))
        disk = gpt_disk(True)
        header = disk[79 * SECTOR:80 * SECTOR]
        put(header, 80, '<I', 0xffffffff); put(header, 16, '<I', 0)
        put(header, 16, '<I', zlib.crc32(header[:92]))
        disk[79 * SECTOR:80 * SECTOR] = header
        with self.assertRaises(m.PartitionTableError):
            m.parse_partition_table(m.BytesReader(disk))


if __name__ == '__main__':
    unittest.main()
