"""全部写功能（仅原始镜像文件）：确认弹窗、擦除确认词、改表前备份、只读源禁写、目标不覆盖；以及只读的 RAID 重组。"""

from __future__ import annotations

import os
import time
from pathlib import Path

from ..engine import disk_tools, imaging, sources, volumes


SECTOR = disk_tools.SECTOR
MBR_TYPES = ("0C FAT32 (LBA)", "07 NTFS/exFAT", "83 Linux")
GPT_TYPES = ("ebd0a0a2-b9e5-4433-87c0-68b6b72699c7 基本数据",
             "0fc63daf-8483-4772-8e79-3d69d8477de4 Linux",
             "c12a7328-f81f-11d2-ba4b-00a0c93ec93b EFI 系统")
RAID_LEVELS = {"JBOD（顺序拼接）": "jbod", "RAID 0": 0, "RAID 1": 1, "RAID 5": 5}


def _mib(sectors: int) -> str:
    return f"{sectors * SECTOR / 1048576:.2f} MiB"


class WriteFlow:
    def compute_write_state(self) -> bool:
        """任务进行中，或数据源不是原始镜像文件时，写功能全部禁用。"""
        writable = False
        if not self.busy and self.source is not None and not self.is_device:
            try:
                disk_tools.writable_path(self.source.raw)
                writable = True
            except (disk_tools.ToolError, OSError):
                pass
        self.writable = writable
        self.write_reason = ("", "") if writable else self.write_block_reason()
        return writable

    def write_block_reason(self) -> tuple[str, str]:
        """(状态栏短语, 完整原因)。仅在写功能不可用时调用。"""
        if not self.busy and self.volume_letter:
            return "写功能禁用：盘符卷只读", "盘符卷按设备只读打开，不提供任何写功能。可先“制作镜像”再操作镜像。"
        if self.busy:
            return "任务进行中", "任务进行中，请等待完成或停止后再操作。"
        if self.source is None:
            return "写功能需先打开原始镜像", "请先打开一个原始磁盘镜像文件（img/bin/raw/dd）。"
        if self.is_device:
            return "写功能禁用：磁盘只读", "物理磁盘只读，不提供任何写功能。可先“制作镜像”再操作镜像。"
        short = ("虚拟磁盘只读" if isinstance(self.source.raw, sources.VDiskSource)
                 else "RAID 只读" if isinstance(self.source.raw, sources.RaidSource) else "该镜像只读")
        try:
            disk_tools.writable_path(self.source.raw)
            detail = ""
        except (disk_tools.ToolError, OSError) as exc:
            detail = str(exc)
        return f"写功能禁用：{short}", detail

    def source_mode(self) -> tuple[str, str]:
        """(状态栏短语, 说明)：当前数据源能否写入。"""
        if self.source is None:
            title, text = "源盘只读保护", "恢复全程不写源数据。"
        elif self.volume_letter:
            title, text = "盘符卷 · 只读", "恢复文件请存到别的盘。"
        elif self.is_device:
            title, text = "物理磁盘 · 只读", "可先“制作镜像”再处理。"
        elif self.writable:
            title, text = "原始镜像 · 可写", "仅“分区”功能会修改镜像。"
        else:
            title, text = "只读数据源", ""
        return title, text

    def writable_image(self) -> str | None:
        if self.busy:
            return None
        if self.source is None:
            self.status.set("请先打开一个磁盘镜像文件。")
            return None
        try:
            if self.is_device:
                raise disk_tools.ToolError("物理磁盘只读，不提供任何写功能。")
            return disk_tools.writable_path(self.source.raw)
        except (disk_tools.ToolError, OSError) as exc:
            self.messagebox.showerror("不能执行", str(exc))
            return None

    def confirm(self, title: str, text: str) -> bool:
        return bool(self.messagebox.askokcancel(title, text, icon="warning", default="cancel"))

    def backup_dir(self, image: str) -> str:
        return self.output_dir.get() or str(Path(image).parent)

    def run_tool(self, label: str, image: str, work, describe, reload: bool = True):
        """后台执行写操作；成功或失败后都重新读取镜像。期间不可停止、不可关闭窗口。"""
        if self.busy or self.source is None or getattr(self.source.raw, "path", None) != image:
            return

        def guarded(_report):
            try:
                return True, work()
            except Exception as exc:  # 失败后同样要丢弃缓存、重新读取镜像
                return False, exc

        def done(outcome):
            ok, value = outcome
            if ok:
                summary = describe(value)
                self.log(summary)
                self.messagebox.showinfo(label, summary)
            else:
                self.log(f"错误：{label}失败：{value}")
                self.messagebox.showerror(f"{label}失败", str(value))
            if reload:
                self.open_image(image)
            elif ok:
                self.status.set(f"{label}完成。")

        self.writing = self.imaging = True
        self.run(f"正在{label}", guarded, done)

    def _table_form(self, title: str, extra=(), need_partition=True):
        """返回 (镜像, 分区表, 表单结果)；不能继续时返回 None。"""
        image = self.writable_image()
        if image is None:
            return None
        table = disk_tools.current_table(image)
        if table is None:
            self.messagebox.showerror("没有分区表", "镜像中没有可解析的分区表（整卷镜像也算）。请先“新建分区表”。")
            return None
        fields = []
        if need_partition:
            names = [f"{p.id}: 扇区 {p.start_lba}–{p.end_lba - 1}（{_mib(p.end_lba - p.start_lba)}）"
                     + ("（活动）" if p.active else "") for p in table.partitions]
            if not names:
                self.messagebox.showerror("没有分区", "分区表是空的。")
                return None
            hint = self.target_lba()  # 界面上选中的分区作为默认项
            default = next((n for n, p in zip(names, table.partitions) if p.start_lba == hint), names[0])
            fields.append(("part", "分区", default, names, True))
        fields += extra(table) if callable(extra) else list(extra)
        values = self.ask_form(title, fields)
        if values is None:
            return None
        return image, table, values

    @staticmethod
    def _part(table, values):
        number = int(values["part"].split(":")[0])
        return next(p for p in table.partitions if p.id == number)

    @staticmethod
    def _type_field(table):
        choices = MBR_TYPES if table.scheme == "mbr" else GPT_TYPES
        label = "类型（十六进制代码）" if table.scheme == "mbr" else "类型 GUID"
        return ("type", label, choices[0], choices, False)

    @staticmethod
    def _type_value(table, text: str) -> dict:
        token = text.split()[0]
        return {"type_code": int(token, 16)} if table.scheme == "mbr" else {"type_guid": token}

    def _edit(self, image, action, params, title, consequence):
        backup_dir = self.backup_dir(image)
        if not self.confirm(title, f"{consequence}\n\n镜像：{image}\n"
                                   f"写入前会把分区表备份到：{backup_dir}"):
            return

        def work():
            volumes.check_destination(self.source.raw, backup_dir)
            return disk_tools.edit_table(image, action, params, backup_dir)

        self.run_tool(title, image, work,
                      lambda saved: f"{title}完成。" + (f"\n原分区表备份：{saved}" if saved else ""))

    def tool_new_table(self):
        image = self.writable_image()
        if image is None:
            return
        values = self.ask_form("新建分区表", [("scheme", "类型", "mbr", ("mbr", "gpt"), True)])
        if values:
            warning = "现有分区表会被清空，所有分区从列表中消失（分区数据不擦除，但可能无法再识别）。"
            whole = disk_tools.whole_volume(image)
            if whole:
                warning += (f"\n当前是整卷 {whole} 镜像：将清除其文件系统标识，原文件系统将不可直接访问，"
                            "其开头和末尾扇区还可能被分区表覆盖。只能用自动保存的备份恢复。")
            self._edit(image, "new", values, "新建分区表", warning)

    def tool_create(self):
        def fields(table):
            start = max([2048] + [p.end_lba for p in table.partitions])
            start = (start + 2047) // 2048 * 2048
            end = table.end_usable_lba
            gap = self.target_gap()  # 界面上选中的未分配空间作为默认范围
            if gap:
                first, last = (max(gap[0], 2048) + 2047) // 2048 * 2048, min(gap[1], end)
                if first < last:
                    start, end = first, last
            return [("start", "起始扇区", start, None, False),
                    ("count", "扇区数（512 字节/扇区）", max(end - start, 0), None, False),
                    self._type_field(table)]

        form = self._table_form("新建分区", fields, need_partition=False)
        if form is None:
            return
        image, table, v = form
        try:
            start, count = int(v["start"]), int(v["count"])
            params = {"start": start, "end": start + count, "type": self._type_value(table, v["type"])}
        except (ValueError, IndexError) as exc:
            self.messagebox.showerror("参数错误", str(exc))
            return
        self._edit(image, "create", params, "新建分区",
                   f"将在扇区 {start} 起写入 {count} 扇区的分区表项。只改分区表，不格式化。")

    def tool_delete(self):
        form = self._table_form("删除分区")
        if form is None:
            return
        image, table, v = form
        p = self._part(table, v)
        self._edit(image, "delete", {"id": p.id}, "删除分区",
                   f"将删除分区 {p.id}。分区内数据不擦除，但该分区将无法按分区表访问。")

    def tool_type(self):
        form = self._table_form("修改分区类型", lambda t: [self._type_field(t)])
        if form is None:
            return
        image, table, v = form
        p = self._part(table, v)
        try:
            kind = self._type_value(table, v["type"])
        except (ValueError, IndexError) as exc:
            self.messagebox.showerror("参数错误", str(exc))
            return
        self._edit(image, "type", {"id": p.id, "type": kind}, "修改分区类型",
                   f"将修改分区 {p.id} 的类型标识。不转换文件系统，类型不符可能导致系统无法识别。")

    def tool_active(self):
        form = self._table_form("设为活动分区")
        if form is None:
            return
        image, table, v = form
        p = self._part(table, v)
        self._edit(image, "active", {"id": p.id}, "设为活动分区",
                   f"将把分区 {p.id} 设为唯一活动分区（仅 MBR），可能改变引导行为。")

    def tool_resize(self):
        form = self._table_form("调整分区大小", [("start", "新起始扇区（留空=不变）", "", None, False),
                                           ("count", "新扇区数", "", None, False)])
        if form is None:
            return
        image, table, v = form
        p = self._part(table, v)
        try:
            start = int(v["start"] or p.start_lba)
            end = start + int(v["count"])
        except ValueError as exc:
            self.messagebox.showerror("参数错误", str(exc))
            return
        self._edit(image, "resize", {"id": p.id, "start": start, "end": end}, "调整分区大小",
                   f"分区 {p.id} 将变为扇区 {start}–{end - 1}。\n"
                   "只改分区表边界，不移动也不扩缩文件系统：缩小会截断数据，改起始位置通常使文件系统无法识别。")

    def tool_restore_table(self):
        image = self.writable_image()
        if image is None:
            return
        source = self.filedialog.askopenfilename(title="选择分区表备份", initialdir=self.backup_dir(image),
                                            filetypes=[("分区表备份", "*.ptbk"), ("所有文件", "*.*")])
        if source:
            self._edit(image, "restore", {"file": source}, "恢复分区表",
                       "备份中记录的扇区会按原字节整体写回，覆盖这些扇区的现有内容。请确认备份来自本镜像。")

    def _pick_volume(self, title: str, image: str, extra=()):
        """从已分析出的分区中选择；返回 (起始扇区, 扇区数, 表单结果)。"""
        usable = []
        for i, p in enumerate(self.partitions):
            start, count = p.offset_bytes // SECTOR, p.size_bytes // SECTOR
            if count and (start + count) * SECTOR <= self.source.size:
                usable.append((f"{i + 1}: {p.type_name} 扇区 {start} 起（{_mib(count)}，{p.source}）", start, count))
        if not usable:
            total = self.source.size // SECTOR
            usable.append((f"整个镜像（{_mib(total)}）", 0, total))
        names = [u[0] for u in usable]
        hint = self.target_lba()
        default = next((u[0] for u in usable if u[1] == hint), names[0])
        values = self.ask_form(title, [("part", "分区", default, names, True), *extra])
        if values is None:
            return None
        _, start, count = usable[names.index(values["part"])]
        return start, count, values

    def tool_format(self):
        image = self.writable_image()
        if image is None:
            return
        picked = self._pick_volume("格式化分区", image, [("fs", "文件系统", "fat32", ("fat32", "exfat"), True),
                                                    ("label", "卷标", "", None, False)])
        if picked is None:
            return
        start, count, v = picked
        if not self.confirm("格式化分区", f"将在扇区 {start} 起的 {count} 扇区上建立 {v['fs']}。\n"
                                     "只有分区内容全为零时才会执行，否则拒绝（不会清除旧数据）。\n\n" + image):
            return
        self.run_tool("格式化分区", image,
                      lambda: disk_tools.format_volume(image, start, count, v["fs"], v["label"]),
                      lambda _r: "格式化完成。")

    def tool_backup(self):
        image = self.writable_image()
        if image is None:
            return
        picked = self._pick_volume("备份分区", image)
        if picked is None:
            return
        start, count, _ = picked
        dest = self.filedialog.asksaveasfilename(title="保存分区备份", defaultextension=".partimg",
                                            filetypes=[("分区备份", "*.partimg"), ("所有文件", "*.*")],
                                            confirmoverwrite=False)
        if not dest:
            return
        if os.path.lexists(dest):
            self.messagebox.showerror("文件已存在", f"不覆盖已有文件，请换一个文件名：\n{dest}")
            return
        if not self.confirm("备份分区", f"将把扇区 {start} 起的 {count} 扇区复制到新文件：\n{dest}\n\n源镜像不修改。"):
            return
        self.run_tool("备份分区", image, lambda: disk_tools.backup_volume(image, start, count, dest),
                      lambda r: f"备份完成：{r.dest}\nSHA256：{r.sha256}", reload=False)

    def tool_restore(self):
        image = self.writable_image()
        if image is None:
            return
        picked = self._pick_volume("还原分区（选择目标）", image)
        if picked is None:
            return
        start, count, _ = picked
        source = self.filedialog.askopenfilename(title="选择分区备份",
                                            filetypes=[("分区备份", "*.partimg *.img"), ("所有文件", "*.*")])
        if not source:
            return
        if not self.confirm("还原分区", f"扇区 {start} 起的内容将被备份覆盖，原有数据无法撤销。\n"
                                    f"备份：{source}\n镜像：{image}"):
            return
        self.run_tool("还原分区", image, lambda: disk_tools.restore_volume(image, source, start, count),
                      lambda r: f"还原完成：写入 {r.bytes_written} 字节。")

    def tool_clone(self):
        image = self.writable_image()
        if image is None:
            return
        dest = self.filedialog.asksaveasfilename(title="克隆到新镜像", defaultextension=".img",
                                            filetypes=[("磁盘镜像", "*.img"), ("所有文件", "*.*")],
                                            confirmoverwrite=False)
        if not dest:
            return
        if os.path.lexists(dest):
            self.messagebox.showerror("文件已存在", f"不覆盖已有文件，请换一个文件名：\n{dest}")
            return
        if not self.confirm("克隆镜像", f"将完整复制当前镜像到新文件（占用相同大小的磁盘空间）：\n{dest}"):
            return
        self.run_tool("克隆镜像", image, lambda: disk_tools.clone(image, dest),
                      lambda r: f"克隆完成：{dest}\nSHA256：{r.sha256}", reload=False)

    def tool_erase(self):
        image = self.writable_image()
        if image is None:
            return
        if not self.confirm("安全擦除镜像", "整个镜像将被单遍写零：分区表和全部文件永久丢失，无法恢复"
                                      "（仅备份分区表扇区，不备份数据）。\n"
                                      "对 SSD/闪存上的文件，不能保证旧数据的物理残留被清除。\n\n" + image):
            return
        phrase = self.simpledialog.askstring("确认擦除", f"请输入确认词  {imaging.ERASE_PHRASE}  后确定：", parent=self)
        if phrase != imaging.ERASE_PHRASE:
            self.status.set("确认词不正确，未擦除。")
            return
        backup_dir = self.backup_dir(image)

        def work():
            volumes.check_destination(self.source.raw, backup_dir)
            return disk_tools.erase(image, phrase, backup_dir)

        self.run_tool("擦除镜像", image, work,
                      lambda saved: "擦除完成。" + (f"\n分区表备份：{saved}" if saved else ""))

    def open_raid(self, paths, level, stripe_size: int = 65536, layout: str = "left-symmetric"):
        """paths 中 None 表示缺失盘。"""
        if self.busy:
            return False
        try:
            reader = sources.RaidSource(paths, level, stripe_size, layout)
        except Exception as exc:  # 成员打不开、参数不合法、降级过多等
            self.messagebox.showerror("无法重组 RAID", str(exc))
            return False
        first = next(p for p in paths if p)
        if not self.output_dir.get():
            self.output_dir.set(str(Path(first).parent / "恢复结果"))
        name = "JBOD" if level == "jbod" else f"RAID{level}"
        self.set_source(reader, f"{name}-{time.time_ns()}", f"{name}（{len(paths)} 盘）", is_device=False)
        self.analyze()
        return True
