import importlib
import struct
import tempfile
import unittest
from pathlib import Path


vdisk = importlib.import_module("diskrecovery.engine.vdisk")


def fixed_vhd(payload, disk_type=2):
    data = payload + bytes(-len(payload) % 512)
    footer = bytearray(512); footer[:8] = b"conectix"
    struct.pack_into(">IIQ", footer, 8, 2, 0x00010000, 0xFFFFFFFFFFFFFFFF)
    struct.pack_into(">QQ", footer, 40, len(data), len(data)); struct.pack_into(">I", footer, 60, disk_type)
    struct.pack_into(">I", footer, 64, ~sum(footer) & 0xFFFFFFFF)
    return data + bytes(footer)


def fixed_vdi(blocks, order, block_size=4096, image_type=2):
    head = bytearray(512); head[:40] = b"<<< Oracle VM VirtualBox Disk Image >>>\n"
    struct.pack_into("<IIII", head, 64, 0xBEDA107F, 0x00010001, 400, image_type)
    struct.pack_into("<II", head, 340, 512, 1024); struct.pack_into("<I", head, 360, 512)
    struct.pack_into("<QIIII", head, 368, len(blocks) * block_size, block_size, 0, len(blocks), len(blocks))
    physical = [None] * len(blocks)
    for logical, slot in enumerate(order): physical[slot] = blocks[logical]
    return bytes(head) + struct.pack(f"<{len(order)}I", *order).ljust(512, b"\0") + b"".join(physical)


def descriptor(extent='RW 2 FLAT "d-flat.vmdk" 0', parent="ffffffff", create="monolithicFlat"):
    return ("# Disk DescriptorFile\nversion=1\nencoding=\"UTF-8\"\nCID=fffffffe\n"
            f"parentCID={parent}\ncreateType=\"{create}\"\n\n# Extent description\n{extent}\n\n"
            "# The Disk Data Base\n#DDB\nddb.adapterType = \"ide\"\n").encode()


class VDiskContractTests(unittest.TestCase):
    def test_fixed_vhd_reads_virtual_size_and_is_read_only(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "disk.vhd"; p.write_bytes(fixed_vhd(b"hello"))
            r = vdisk.open_vdisk(p, format="vhd")
            self.assertEqual(r.read(0, 5), b"hello"); self.assertFalse(hasattr(r, "write")); r.close()
            with self.assertRaises(ValueError): r.read(0, 1)

    def test_device_namespace_truncated_and_unknown_are_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.bin"; p.write_bytes(b"x")
            with self.assertRaises(ValueError): vdisk.open_vdisk(r"\\.\PhysicalDrive0")
            with self.assertRaises(Exception): vdisk.open_vdisk(p, format="vmdk")
            with self.assertRaises(Exception): vdisk.open_vdisk(p, format="vdi")

    def test_flat_vmdk_and_fixed_vdi_exact_bytes(self):
        a, b = bytes(range(256)) * 16, b"B" * 4096
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "d-flat.vmdk").write_bytes(a[:1024])
            (Path(d) / "d.vmdk").write_bytes(descriptor())
            (Path(d) / "d.vdi").write_bytes(fixed_vdi([a, b], [1, 0]))
            (Path(d) / "d.vhd").write_bytes(fixed_vhd(a))
            for name, expected in (("d.vmdk", a[:1024]), ("d.vdi", a + b), ("d.vhd", a)):
                for fmt in (name.split(".")[1], None):
                    r = vdisk.open_vdisk(Path(d) / name, format=fmt)
                    self.assertEqual((r.size, r.sector_size), (len(expected), 512))
                    self.assertEqual(r.read(0, r.size + 100), expected)
                    self.assertEqual(r.read(r.size - 3, 10), expected[-3:])
                    self.assertEqual(r.read(r.size, 1), b"")
                    if name == "d.vdi": self.assertEqual(r.read(4090, 12), expected[4090:4102])
                    for bad in ((-1, 1), (0, -1)):
                        with self.assertRaises(ValueError): r.read(*bad)
                    self.assertFalse(hasattr(r, "write") or hasattr(r, "flush")); r.close()

    def test_corrupt_and_unsupported_layouts_are_rejected(self):
        good_vhd, good_vdi = fixed_vhd(b"x"), fixed_vdi([b"A" * 4096], [0])
        def patched(data, offset, value):
            return data[:offset] + value + data[offset + len(value):]
        cases = {
            "vhd": [fixed_vhd(b"x", 3), patched(good_vhd, len(good_vhd) - 1, b"\1"), good_vhd[512:], good_vhd[:-1]],
            "vdi": [fixed_vdi([b"A" * 4096], [0], image_type=1), good_vdi[:-1], good_vdi[:300],
                    patched(good_vdi, 512, b"\xff" * 4), patched(good_vdi, 376, bytes(4)),
                    patched(good_vdi, 384, b"\xff" * 4), patched(good_vdi, 368, b"\xff" * 8)],
            "vmdk": [b"KDMV" + bytes(508), descriptor(parent="12345678"), descriptor(create="monolithicSparse"),
                     descriptor('RW 2 FLAT "../d-flat.vmdk" 0'), descriptor('RW 2 FLAT "C:\\x" 0'),
                     descriptor('RW 3 FLAT "d-flat.vmdk" 0'), descriptor('RW 2 FLAT "missing" 0'),
                     descriptor('RW 1 FLAT "d-flat.vmdk" 0\nRW 1 FLAT "d-flat.vmdk" 1'), descriptor('RW 2 SPARSE "d-flat.vmdk"')],
        }
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "d-flat.vmdk").write_bytes(bytes(1024))
            p = Path(d) / "bad"
            for fmt, samples in cases.items():
                for i, sample in enumerate(samples):
                    with self.subTest(fmt=fmt, i=i):
                        p.write_bytes(sample)
                        with self.assertRaises(vdisk.VDiskError): vdisk.open_vdisk(p, format=fmt)
            with self.assertRaises(vdisk.VDiskError): vdisk.open_vdisk(d)


if __name__ == "__main__": unittest.main()
