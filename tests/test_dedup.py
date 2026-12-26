"""查重逻辑测试。只用临时目录里的合成数据。"""

import csv
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from diskrecovery.engine import dedup


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = self.tmp / "data"
        self.root.mkdir()

    def put(self, rel: str, data: bytes, mtime: int | None = None) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def snapshot(self) -> list[bytes]:
        """根目录下所有文件的内容（含已移走的、不含清单），用于证明没有丢文件。"""
        return sorted(p.read_bytes() for p in self.tmp.rglob("*") if p.is_file() and p.suffix != ".csv")

    def rels(self, result) -> list[list[str]]:
        return [[e.rel.replace("\\", "/") for e in g.files] for g in result.groups]

    @staticmethod
    def pick(result):
        return [(g, g.files[0], g.files[1:]) for g in result.groups]

    def rows(self, moved) -> list[list[str]]:
        with open(moved.manifest, encoding="utf-8-sig", newline="") as stream:
            return list(csv.reader(stream))


class ScanTest(Base):
    def test_groups_by_size_then_hash_and_default_keep(self):
        self.put("a/long_name.bin", b"same", mtime=1_000_000)
        self.put("b.bin", b"same", mtime=3_000_000)
        self.put("c.bin", b"same", mtime=2_000_000)  # 与 b 同长，更早
        self.put("diff.bin", b"diff")  # 同大小不同内容
        self.put("alone.bin", b"123456789")
        result = dedup.scan(self.root)
        self.assertEqual(self.rels(result), [["c.bin", "b.bin", "a/long_name.bin"]])
        self.assertEqual(result.groups[0].size, 4)
        self.assertEqual(result.errors, [])

    def test_empty_files_ignored_by_default(self):
        self.put("e1", b"")
        self.put("e2", b"")
        self.assertEqual(dedup.scan(self.root).groups, [])
        self.assertEqual(len(dedup.scan(self.root, include_empty=True).groups), 1)

    def test_duplicate_folder_excluded_only_at_top(self):
        self.put("x", b"same")
        self.put("重复文件/x", b"same")
        self.assertEqual(dedup.scan(self.root).groups, [])
        self.put("sub/重复文件/x", b"same")
        self.assertEqual(self.rels(dedup.scan(self.root)), [["x", "sub/重复文件/x"]])

    def test_hardlinks_are_not_duplicates(self):
        original = self.put("a", b"same")
        os.link(original, self.root / "hard")
        result = dedup.scan(self.root)
        self.assertEqual((result.groups, result.hardlinks), ([], 1))
        self.put("copy.bin", b"same")
        self.assertEqual(self.rels(dedup.scan(self.root)), [["a", "copy.bin"]])

    def test_links_and_junctions_not_followed(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "f").write_bytes(b"same")
        self.put("f", b"same")
        made = []
        if sys.platform == "win32":
            done = subprocess.run(["cmd", "/c", "mklink", "/J", str(self.root / "junction"), str(outside)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if done.returncode == 0:
                made.append(self.root / "junction")
        try:
            os.symlink(outside / "f", self.root / "symlink")
            made.append(self.root / "symlink")
        except OSError:
            pass  # 没有创建符号链接的权限
        if not made:
            self.skipTest("无法创建链接或联接点")
        result = dedup.scan(self.root)
        self.assertEqual((result.groups, result.skipped_links), ([], len(made)))

    def test_unreadable_file_recorded_and_skipped(self):
        for name in ("a", "bb", "bad"):
            self.put(name, b"same")
        real = dedup._hash

        def fail(path, *args):
            if path.endswith("bad"):
                raise PermissionError("拒绝访问")
            return real(path, *args)

        with mock.patch.object(dedup, "_hash", fail):
            result = dedup.scan(self.root)
        self.assertEqual(self.rels(result), [["a", "bb"]])
        self.assertEqual([Path(p).name for p, _m in result.errors], ["bad"])

    def test_chunked_progress_and_cancel(self):
        data = os.urandom(dedup.CHUNK * 3 + 5)
        self.put("a", data)
        self.put("b", data)
        seen = []
        result = dedup.scan(self.root, report=lambda c, t, s: seen.append((c, t, s)))
        self.assertEqual(len(result.groups), 1)
        self.assertTrue(any(t == len(data) * 2 for _c, t, _s in seen))
        cancel = threading.Event()
        with self.assertRaises(dedup.Cancelled):  # 哈希途中停止
            dedup.scan(self.root, cancel, lambda c, t, s: s.startswith("正在比较") and cancel.set())


class SafetyTest(Base):
    def test_system_locations_refused(self):
        bad = [Path(self.tmp.anchor), Path(os.environ.get("USERPROFILE", str(Path.home()))),
               Path.home().parent]
        if sys.platform == "win32":
            windows = Path(os.environ["SystemRoot"])
            bad += [windows, windows / "System32", Path(os.environ["ProgramFiles"]),
                    Path(os.environ["ProgramData"]), Path(os.environ["APPDATA"]), Path(os.environ["LOCALAPPDATA"])]
        for folder in bad:
            with self.subTest(folder=str(folder)), self.assertRaises(dedup.UnsafeFolderError):
                dedup.check_folder(folder)
        for folder in ("", "relative", "\\\\server\\share\\x", "\\\\.\\PhysicalDrive0", self.tmp / "missing"):
            with self.subTest(folder=str(folder)), self.assertRaises(dedup.UnsafeFolderError):
                dedup.check_folder(folder)
        with self.assertRaises(dedup.UnsafeFolderError):
            dedup.scan(Path(self.tmp.anchor))
        with self.assertRaises(dedup.UnsafeFolderError):
            dedup.move_duplicates(Path(self.tmp.anchor), [])
        self.assertEqual(dedup.check_folder(self.root), self.root)

    def test_removable_detection_on_temp_drive(self):
        self.assertIsInstance(dedup.is_removable(self.tmp), bool)


class MoveTest(Base):
    def setUp(self):
        super().setUp()
        self.keep = self.put("k", b"same")
        self.copy = self.put("sub/deep/copy.bin", b"same")
        self.other = self.put("copy2.bin", b"same")

    def test_move_keeps_relative_path_and_writes_manifest(self):
        before = self.snapshot()
        result = dedup.scan(self.root)
        moved = dedup.move_duplicates(self.root, self.pick(result))
        dup = self.root / "重复文件"
        self.assertEqual((dup / "sub" / "deep" / "copy.bin").read_bytes(), b"same")
        self.assertEqual((dup / "copy2.bin").read_bytes(), b"same")
        self.assertTrue(self.keep.exists())
        self.assertFalse(self.copy.exists() or self.other.exists())
        self.assertEqual((len(moved.moved), moved.skipped, moved.cancelled), (2, [], False))
        self.assertEqual(self.snapshot(), before)
        rows = self.rows(moved)
        self.assertEqual(rows[0][:4], ["原路径", "移到哪里", "保留的是哪个", "SHA256"])
        self.assertIn([str(self.other), str(dup / "copy2.bin"), str(self.keep), result.groups[0].sha256, "已移动"], rows)
        self.assertEqual(dedup.scan(self.root).groups, [])

    def test_user_chooses_which_to_keep(self):
        group = dedup.scan(self.root).groups[0]
        keep = next(e for e in group.files if e.path == str(self.copy))
        dedup.move_duplicates(self.root, [(group, keep, [e for e in group.files if e != keep])])
        self.assertTrue(self.copy.exists())
        self.assertTrue((self.root / "重复文件" / "k").exists())

    def test_never_moves_every_copy(self):
        group = dedup.scan(self.root).groups[0]
        with self.assertRaises(ValueError):
            dedup.move_duplicates(self.root, [(group, group.files[0], group.files)])
        self.assertFalse((self.root / "重复文件").exists())

    def test_never_overwrites(self):
        taken = self.put("重复文件/copy2.bin", b"old")
        second = self.put("重复文件/copy2_2.bin", b"old2")
        moved = dedup.move_duplicates(self.root, self.pick(dedup.scan(self.root)))
        self.assertEqual((taken.read_bytes(), second.read_bytes()), (b"old", b"old2"))
        self.assertEqual((self.root / "重复文件" / "copy2_3.bin").read_bytes(), b"same")
        again = self.put("copy2.bin", b"same")
        second_run = dedup.move_duplicates(self.root, self.pick(dedup.scan(self.root)))
        self.assertNotEqual(second_run.manifest, moved.manifest)
        self.assertFalse(again.exists())

    def test_changed_files_are_skipped(self):
        result = dedup.scan(self.root)
        self.copy.write_bytes(b"SAME")  # 同大小不同内容
        self.other.write_bytes(b"longer!")
        before = self.snapshot()
        moved = dedup.move_duplicates(self.root, self.pick(result))
        self.assertEqual((moved.moved, len(moved.skipped)), ([], 2))
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.copy.exists() and self.other.exists())

    def test_changed_or_missing_keeper_skips_group(self):
        result = dedup.scan(self.root)
        self.keep.write_bytes(b"new!")
        moved = dedup.move_duplicates(self.root, self.pick(result))
        self.assertEqual((moved.moved, len(moved.skipped)), ([], 2))
        os.rename(self.keep, self.tmp / "gone")
        moved = dedup.move_duplicates(self.root, self.pick(result))
        self.assertEqual(moved.moved, [])
        self.assertTrue(self.copy.exists() and self.other.exists())

    def test_cancel_stops_and_records_what_moved(self):
        result = dedup.scan(self.root)
        cancel, real = threading.Event(), os.rename

        def rename(source, target):
            real(source, target)
            cancel.set()

        with mock.patch.object(dedup.os, "rename", rename):
            moved = dedup.move_duplicates(self.root, self.pick(result), cancel)
        self.assertEqual((moved.cancelled, len(moved.moved)), (True, 1))
        self.assertEqual(len(self.rows(moved)), 2)
        self.assertEqual(self.copy.exists() + self.other.exists(), 1)

    def test_junction_in_destination_refused(self):
        if sys.platform != "win32":
            self.skipTest("仅 Windows")
        outside = self.tmp / "outside"
        outside.mkdir()
        result = dedup.scan(self.root)

        def junction(link):
            return subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0

        dup = self.root / "重复文件"
        if not junction(dup):
            self.skipTest("无法创建联接点")
        with self.assertRaises(dedup.UnsafeFolderError):
            dedup.move_duplicates(self.root, self.pick(result))
        os.rmdir(dup)  # 只移除联接点本身
        dup.mkdir()
        self.assertTrue(junction(dup / "sub"))
        moved = dedup.move_duplicates(self.root, self.pick(result))
        self.assertEqual([Path(p) for p, _r in moved.skipped], [self.copy])
        self.assertTrue(self.copy.exists())
        self.assertEqual(list(outside.iterdir()), [])
        os.rmdir(dup / "sub")

    def test_module_has_no_delete_calls(self):
        source = Path(dedup.__file__).read_text(encoding="utf-8")
        for call in ("unlink(", "os.remove", "rmdir", "rmtree", "shutil", "os.replace", "send2trash"):
            self.assertNotIn(call, source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
