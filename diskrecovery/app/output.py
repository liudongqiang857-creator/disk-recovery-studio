"""写到源数据之外的地方：恢复文件、导出清单、制作镜像。目标位置一律先过保护检查。"""

from __future__ import annotations

import csv
import os
import time
from pathlib import Path

from ..engine import rawdisk, volumes
from .model import fmt_size


class OutputFlow:
    def pick_output(self):
        """选择恢复输出目录。"""
        if self.busy_blocked():
            return
        path = self.filedialog.askdirectory(title="选择恢复输出目录", parent=self, window=self,
                                              initialdir=self.output_dir.get())
        if path:
            self.output_dir.set(path)
            self.log(f"输出目录：{path}")

    def open_output(self):
        out = self.output_dir.get()
        if out and Path(out).is_dir():
            os.startfile(out)
        else:
            self.status.set("输出目录还不存在（恢复文件后自动创建）。")

    def _same_disk_ok(self, path: str) -> bool:
        """源是盘符卷、目标在同一物理盘的其他卷时弹窗提醒；同一卷由 check_destination 拒绝。"""
        letter = self.volume_letter
        if not letter:
            return True
        backend = self.device_backend()
        try:
            dest = backend.get_path_volume(str(Path(path).resolve()))
            if not dest or dest.upper() == letter:
                return True
            source_disks = backend.get_volume_disk_numbers(letter)
            dest_disks = backend.get_volume_disk_numbers(dest.upper())
        except (rawdisk.RawDiskError, OSError):
            return True  # 后续的目标检查会拒绝无法判断的位置
        if not dest_disks or (source_disks and not source_disks & dest_disks):
            return True
        where = "在同一块物理盘上" if source_disks else "是否在同一块物理盘上无法确认"
        return self.messagebox.askokcancel(
            "同一块物理盘", f"目标卷 {dest.upper()} 与源卷 {letter} {where}。\n"
                        "不会写到源卷里，但建议存到另一块盘（盘有故障或是固态硬盘时更应如此）。\n\n仍要保存到这里吗？")

    def ask_save_destination(self, **options) -> str:
        """“另存为”之后再经过同一物理盘提醒；用户拒绝时返回空串。"""
        path = self.filedialog.asksaveasfilename(**options)
        return path if not path or self._same_disk_ok(path) else ""

    def export_list(self):
        if self.busy_blocked():
            return
        if not self.rows:
            self.status.set("当前列表为空。")
            return
        p = self.ask_save_destination(defaultextension=".csv", filetypes=[("CSV", "*.csv")])
        if not p:
            return
        if self.source is not None:
            try:
                volumes.check_destination(self.source.raw, p, self.device_backend() if self.is_device else None)
            except (rawdisk.RawDiskError, OSError) as exc:
                self.messagebox.showerror("路径冲突", str(exc))
                return
        try:  # 覆盖已有文件仅限系统“另存为”对话框已确认的情况
            with open(p, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f)
                writer.writerow(["路径", "大小(字节)", "状态", "恢复质量"])
                writer.writerows([i.path, i.size, i.status, i.quality] for i in self.rows.values())
        except OSError as exc:
            self.status.set("导出失败。")
            self.messagebox.showerror("导出失败", f"无法写入文件：{exc}")
            return
        self.log(f"文件清单已导出：{p}")

    def make_image(self):
        if self.busy:
            return
        if self.source is None:
            self.status.set("请先打开要制作镜像的磁盘/U盘。")
            self.pick_device()
            return
        dest = self.ask_save_destination(
            title="保存磁盘镜像（不能保存在源盘上）", defaultextension=".img",
            filetypes=[("磁盘镜像", "*.img"), ("所有文件", "*.*")], confirmoverwrite=False)
        if not dest:
            return
        if os.path.lexists(dest):
            self.messagebox.showerror("文件已存在", f"不覆盖已有文件，请换一个文件名：\n{dest}")
            return
        reader, backend = self.source.raw, self.device_backend()

        def work(report):
            mark = [-1]

            def progress(written, total):
                percent = written * 100 // max(total, 1)
                if percent != mark[0]:
                    mark[0] = percent
                    report(written, total, f"制作镜像 {fmt_size(written)} / {fmt_size(total)}（{percent}%）")

            result = rawdisk.make_image(reader, dest, progress=progress, cancel=self.cancel.is_set,
                                        backend=backend)
            bad_report = None
            if result.bad_sectors:
                output, bad_report = volumes.open_new(Path(result.dest + ".坏扇区.csv"))
                output.close()
                with open(bad_report, "w", newline="", encoding="utf-8-sig") as f:
                    writer = csv.writer(f)
                    writer.writerow(["扇区", "偏移", "长度", "错误"])
                    writer.writerows([b.sector, b.offset, b.length, b.error] for b in result.bad_sectors)
            return result, bad_report

        def done(outcome):
            result, bad_report = outcome
            state = "制作完成" if result.completed else "已停止，镜像不完整" if result.cancelled else "镜像不完整"
            summary = (f"{state}：已写入 {fmt_size(result.bytes_written)} / {fmt_size(result.total_bytes)}，"
                       f"坏扇区 {len(result.bad_sectors)} 个（已补零）。")
            self.status.set(summary)
            self.log(f"{summary}镜像：{result.dest}")
            if bad_report:
                self.log(f"坏扇区清单：{bad_report}")
            self.messagebox.showinfo("磁盘镜像", f"{summary}\n\n{result.dest}")

        self.imaging = True
        self.run("正在制作磁盘镜像", work, done, cancellable=True)

    def recover(self, items: list | None = None):
        """恢复 items；不传则恢复已勾选文件。"""
        if self.busy:
            return
        if self.volume_letter and (items or (items is None and self.checked)):
            if not self.output_dir.get():
                self.pick_output()
            out = self.output_dir.get()
            if not out or not self._same_disk_ok(out):
                return
        chosen = list(items) if items is not None else [i for i in self.items + self.carved if i.key in self.checked]
        if not chosen:
            self.messagebox.showinfo("没有勾选文件", "请先在列表的“选择”列勾选要恢复的文件。")
            return
        if not self.output_dir.get():
            self.pick_output()
        out = self.output_dir.get()
        if not out:
            return
        reader, volume = self.source, self.volume
        backend = self.device_backend() if self.is_device else None

        def work(report):
            root = Path(out)
            volumes.check_destination(reader.raw, root, backend)  # 保存位置不得在源盘上
            root.mkdir(parents=True, exist_ok=True)
            rows, failed, checked_dirs = [], 0, set()
            for n, item in enumerate(chosen, 1):
                if self.cancel.is_set():
                    break
                label = f"正在恢复 {n}/{len(chosen)}：{item.name}"
                report(n - 1, len(chosen), label)
                mark = [0]

                def progress(written, n=n, label=label, size=item.size, mark=mark):
                    if written - mark[0] >= 8 * volumes.CHUNK:
                        mark[0] = written
                        report(n - 1 + min(written / max(size, 1), 1), len(chosen),
                               f"{label}（{fmt_size(written)}）")

                try:
                    target = volumes.safe_target(root, item.path)
                    parent = target.parent.resolve()
                    if parent not in checked_dirs:  # 输出目录里可能有指向源盘的联接点
                        volumes.check_destination(reader.raw, parent, backend)
                        checked_dirs.add(parent)
                    chunks = self.item_chunks(item, reader, volume)  # 不支持的文件先报错，不建空文件
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target, size, digest = volumes.write_chunks(target, chunks, self.cancel, progress)
                    note = "成功" if size == item.size else f"不完整（应为 {item.size} 字节）"
                    failed += size != item.size
                    rows.append([item.path, str(target), size, digest, item.quality, note])
                except volumes.Cancelled:
                    break
                except Exception as exc:  # 单个文件失败不影响其余文件
                    failed += 1
                    rows.append([item.path, "", 0, "", item.quality, f"失败：{exc}"])
                report(n, len(chosen))
            report_file, report_path = volumes.open_new(root / f"恢复报告_{time.strftime('%Y%m%d_%H%M%S')}.csv")
            report_file.close()
            with open(report_path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f)
                writer.writerow(["源路径", "保存位置", "字节数", "SHA256", "恢复质量", "结果"])
                writer.writerows(rows)
            return len(rows), failed, report_path, self.cancel.is_set()

        def done(result):
            total, failed, report_path, cancelled = result
            summary = (f"{'已停止。' if cancelled else '恢复完成。'}处理 {total} / {len(chosen)} 个文件，"
                       f"异常 {failed} 个。")
            self.status.set(summary)
            self.log(f"{summary}报告：{report_path}")
            self.messagebox.showinfo("恢复结果", f"{summary}\n\n输出目录：{out}\n报告：{report_path.name}")

        self.run(f"正在恢复 {len(chosen)} 个文件", work, done, cancellable=True)

    def show_about(self):
        self.messagebox.showinfo("支持范围与限制", (
            "支持：磁盘镜像文件（img/bin/raw/dd），以及只读打开物理磁盘/U 盘（需管理员权限）\n"
            "· VHD（固定）/ VMDK（单 extent flat）/ VDI（固定）只读打开；JBOD / RAID 0/1/5 重组\n"
            "· MBR/GPT 分区表、丢失的 FAT32 分区扫描\n"
            "· FAT32 / NTFS / exFAT / ext4 目录浏览与已删除文件恢复\n"
            "· 按特征深度扫描 PNG/JPG/PDF/ZIP/SQLite/GIF/BMP/MP4/MP3/RAR/7Z/DOCX/XLSX/PPTX\n"
            "· 制作磁盘镜像\n"
            "· 仅原始镜像文件：分区表编辑、FAT32/exFAT 格式化、分区备份/还原、克隆、擦除\n\n"
            "不支持：写物理磁盘、动态/稀疏虚拟磁盘、NTFS 格式化、压缩/加密的 NTFS 文件。\n"
            "BitLocker 盘：先在 Windows 里解锁，再用磁盘树里的“按盘符打开”读取。\n\n"
            "“恢复质量”是依据分配表的推断，恢复后请打开文件核对。"))
