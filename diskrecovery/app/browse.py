"""打开数据源、分析分区、读取目录、预览与扇区查看（全程只读源数据）。"""

from __future__ import annotations

import gc
from pathlib import Path

from ..engine import carve_ext, disk_recovery as dr, rawdisk, sources, volumes
from .model import (APP_TITLE, DEBOUNCE_ITEMS, PREVIEW_LIMIT, carved_item, fmt_size, volume_item)


class BrowseFlow:
    def pick_image(self):
        if self.busy_blocked():
            return
        p = self.filedialog.askopenfilename(title="打开磁盘镜像", filetypes=[
            ("磁盘镜像/虚拟磁盘", "*.img *.bin *.raw *.dd *.ima *.vhd *.vmdk *.vdi"), ("所有文件", "*.*")])
        if p:
            self.open_image(p)

    def open_image(self, path: str):
        if self.busy:
            return
        if not Path(path).is_file():
            self.messagebox.showerror("无法打开", f"找不到文件：{path}")
            return
        try:
            reader = sources.open_file_source(path)
        except (rawdisk.RawDiskError, sources.vdisk.VDiskError, OSError, ValueError) as exc:
            self.messagebox.showerror("无法打开", str(exc))
            return
        if not self.output_dir.get():
            self.output_dir.set(str(Path(path).parent / "恢复结果"))
        self.set_source(reader, str(Path(path)), Path(path).name, is_device=False)
        self.analyze()

    def set_source(self, reader, location: str, title: str, is_device: bool):
        self.close_source()
        self.source = volumes.SourceReader(reader, self.cancel)
        self.image, self.is_device, self.image_title = location, is_device, title
        self.set_title(f"{APP_TITLE} — {title}")
        self.partitions, self.current_part, self.volume = [], None, None
        self.items, self.carved, self.checked, self.dirs = [], [], set(), []
        self.view, self.selected = ("fs", "/"), None
        self.fs_info, self.scheme, self.entries = {}, "", {}
        if not is_device and Path(location).is_file() and location not in self.opened_images:
            self.opened_images.append(location)
        self.fill_part_table()
        self.rebuild_tree()
        self.refresh_list()
        self.draw_map()
        self.show_params()
        self.show_sector_dump("")
        self.lba.set("0")
        self.update_tool_state()
        kind = "磁盘（只读）" if is_device else "镜像"
        self.log(f"打开{kind}：{location}（{fmt_size(reader.size)}）")

    def close_source(self):
        if self.source is not None:
            self.source.close()
            self.source = None

    def device_backend(self):
        return self.backend if self.backend is not None else rawdisk.get_default_backend()

    def pick_device(self):
        if self.busy:
            return
        backend = self.device_backend()
        self.run("正在枚举磁盘", lambda _report: rawdisk.list_disks(backend), self.show_device_dialog)

    def open_device(self, device_path: str, title: str):
        backend = self.device_backend()

        def done(reader):
            self.output_dir.set("")  # 之前的目录可能就在这块盘上，让用户重新选
            self.set_source(reader, device_path, title, is_device=True)
            self.analyze(automatic=True)

        self.run("正在打开磁盘", lambda _report: rawdisk.DeviceReader(device_path, backend=backend), done)

    @property
    def volume_letter(self) -> str | None:
        """当前数据源是盘符卷时返回 "C:"，否则 None。"""
        if self.source is None or not self.is_device:
            return None
        return getattr(self.source.raw, "volume", None)

    def open_volume(self, letter: str):
        if self.busy:
            return
        backend = self.device_backend()

        def done(reader):
            self.output_dir.set("")  # 之前的目录可能就在这个卷上，让用户重新选
            self.set_source(reader, reader.device_path, f"盘符卷 {letter}", is_device=True)
            self.analyze(automatic=True)

        self.run(f"正在打开盘符卷 {letter}", lambda _report: sources.open_volume(letter, backend), done)

    def offer_volume(self, index: int):
        """物理盘上的 BitLocker 分区：提示并提供按盘符打开；对得上才直接给盘符，绝不猜。"""
        if self.busy:
            return
        disk = self.current_disk()
        title = "BitLocker 分区"
        intro = "这个分区开了 BitLocker 加密，直接读物理盘只能看到密文。"
        if disk is None or not disk.volumes:
            self.messagebox.showinfo(title, f"{intro}\n\n这块盘上没有可用的盘符。{sources.UNLOCK_HINT}"
                                       "\n解锁后请点“磁盘 → 刷新磁盘列表”。")
            return
        offset, backend = self.partitions[index].offset_bytes, self.device_backend()

        def done(result):
            matched, unknown, elsewhere = result
            if len(matched) == 1:
                letter = matched[0]
                if self.messagebox.askokcancel(title, f"{intro}\n\n它对应盘符 {letter}。按盘符只读打开 {letter}，"
                                                        "读取解密后的内容？（未解锁请先解锁）"):
                    self.open_volume(letter)
                return
            choices = matched or unknown or [f"{v}（查询显示在别处）" for v in elsewhere]
            values = self.ask_form(f"{title}：直接读盘只有密文，改按盘符打开",
                                   [("letter", "无法自动对应，请选择盘符", choices[0], choices, True)])
            if values and values.get("letter"):
                self.open_volume(values["letter"][:2])

        self.run("正在查询盘符位置",
                 lambda _report: sources.match_letters(disk.volumes, disk.number, offset, backend), done, quiet=True)

    def analyze(self, automatic: bool = False):
        reader = self.source
        if reader is None:
            self.status.set("请先打开磁盘镜像或磁盘。")
            return
        scan_lost, is_device = self.scan_lost.get(), self.is_device

        def work(_report):
            found, warnings = volumes.table_partitions(reader)
            # 整盘逐扇区扫描很慢：打开磁盘时只在读不到分区时自动扫描
            if scan_lost and not (automatic and is_device and found):
                try:
                    found += volumes.lost_partitions(reader, found)
                except volumes.Cancelled:
                    warnings.append("已停止丢失分区扫描，仅显示已识别的分区。")
            return found, warnings, self.read_partition_info(reader, found, warnings)

        def done(result):
            found, warnings, (self.scheme, self.entries, self.fs_info) = result
            self.partitions, self.current_part, self.volume = found, None, None
            self.items, self.dirs = [], []
            self.checked = {k for k in self.checked if k.startswith("carve:")}
            self.selected = None
            self.fill_part_table()
            self.rebuild_tree()
            self.refresh_list()
            self.draw_map()
            self.show_params()
            for warning in warnings:
                self.log(f"警告：{warning}")
            self.log(f"分析完成：找到 {len(found)} 个分区。")
            first = next((i for i, p in enumerate(found) if p.type_name in volumes.BROWSABLE), None)
            if first is not None:
                self.load_partition(first)
            else:
                self.status.set("没有可浏览的 FAT32/NTFS/exFAT/ext4 分区，可尝试「深度扫描」按文件特征查找。")

        self.run("正在分析分区结构", work, done, cancellable=True)

    def load_partition(self, index: int):
        partition, reader = self.partitions[index], self.source
        if partition.type_name not in volumes.BROWSABLE:
            if partition.type_name == "BitLocker":
                self.status.set("这个分区开了 BitLocker 加密，直接读盘只能看到密文，无法浏览或恢复。")
            else:
                self.status.set(f"{partition.type_name} 暂不支持目录浏览，请使用「深度扫描」。")
            if partition.type_name == "BitLocker" and self.is_device and not self.volume_letter:
                self.offer_volume(index)
            return
        cancel = self.cancel

        def work(report):
            gc.unfreeze()  # 上一次读入的列表允许重新回收
            with volumes.gc_paused():
                volume = volumes.Volume(reader, partition, report)
                items, folders, total = [], {}, len(volume.files)
                for n, row in enumerate(volume.files):
                    if not n % 5000:
                        if cancel.is_set():
                            raise volumes.Cancelled()
                        if total >= 20000:
                            report(900 + n * 100 // total, 1000, f"正在生成文件列表 {n} / {total}")
                    item = volume_item(row)
                    item.folder = folders.setdefault(item.folder, item.folder)  # 同目录共用一个字符串
                    items.append(item)
                volume.files = []
                items.sort(key=lambda i: i.name.lower())  # 默认排序和目录索引在后台做掉
                dirs = sorted(volume.dirs, key=str.lower)
                index = self._index_dirs(dirs)
                if total >= DEBOUNCE_ITEMS:
                    gc.freeze()  # 几百万个长期存活对象不再参与回收扫描，免得界面停顿
            return volume, items, dirs, index

        def done(result):
            volume, items, self.dirs, self._dir_index = result
            self.current_part, self.volume, self.items = index, volume, items
            self.checked = {k for k in self.checked if k.startswith("carve:")}
            self.view, self.selected = ("fs", "/"), ("part", index)
            self.rebuild_tree(keep_dirs=True)
            self.refresh_list()
            self.draw_map()
            self.show_params()
            deleted = sum(i.status == "已删除" for i in items)
            for warning in volume.warnings:
                self.log(f"警告：{warning}")
            self.status.set(f"读取完成：{len(items)} 个文件，其中已删除 {deleted} 个。")
            self.log(self.status.get())

        self.run("正在读取目录", work, done, cancellable=True)

    def deep_scan(self):
        reader = self.source
        types = [t for t, v in self.carve_types.items() if v.get()]
        if reader is None or not types:
            self.status.set("请先打开镜像或磁盘，并在「工具」菜单中至少勾选一种扫描类型。")
            return

        basic = [t for t in types if t in dr.SUPPORTED_CARVE_TYPES]
        more = [t for t in types if t in carve_ext.SUPPORTED_KINDS]

        def work(report):
            found = []
            if basic:
                found += volumes.carve(reader, basic,
                                       lambda cur, total: report(cur, total, f"深度扫描（基础类型）{cur}%"))
            if more:
                found += volumes.carve_more(reader, more,
                                            lambda cur, total: report(cur, total, f"深度扫描（扩展类型）{cur}%"))
            return found

        def done(found):
            self.carved = [carved_item(c) for c in found]
            self.checked = {k for k in self.checked if k.startswith("fs:")}
            self.view, self.selected = ("carve", None), None
            self.rebuild_tree(keep_dirs=True)
            self.refresh_list()
            self.draw_map()
            self.show_params()
            self.show_files_tab()
            self.status.set(f"深度扫描完成：发现 {len(found)} 个文件。基础类型单个上限 16 MB 且仅扇区对齐。")
            self.log(self.status.get())

        self.run("正在深度扫描", work, done, cancellable=True)

    def sort_by(self, key: str):
        self.sort_desc = not self.sort_desc if key == self.sort_key else False
        self.sort_key = key
        self.refresh_list()

    def visible_items(self) -> list[Item]:
        kind, value = self.view
        if kind == "carve":
            items = [i for i in self.carved if value is None or i.kind == value]
        else:
            prefix = value.rstrip("/") + "/"
            items = [i for i in self.items if (i.folder.rstrip("/") + "/").startswith(prefix)]
        word, state = self.search.get().strip().lower(), self.status_filter.get()
        items = [i for i in items
                 if (not word or word in i.path.lower()) and (state == "全部" or i.status == state)]
        key = self.sort_key
        if key == "check":
            return sorted(items, key=lambda i: i.key in self.checked, reverse=not self.sort_desc)
        return sorted(items, reverse=self.sort_desc,
                      key=lambda i: i.size if key == "size" else str(getattr(i, key)).lower())

    def item_chunks(self, item: Item, reader, volume):
        if isinstance(item.source, carve_ext.CarveCandidate):
            return volumes.range_chunks(reader, item.source.offset, item.source.length)
        if isinstance(item.source, volumes.fat.CarvedFile):
            return volumes.range_chunks(reader, item.source.offset, item.source.size)
        return volume.chunks(item.source)

    def show_preview(self):
        item = self._selected_item()
        if item is None:
            return
        self.clear_preview()
        self.show_preview_info(f"名称：{item.name}\n大小：{fmt_size(item.size)}\n状态：{item.status}\n"
                               f"恢复质量：{item.quality}\n目录：{item.folder}")
        if self.busy:  # 后台任务与界面线程不能同时使用同一个卷对象
            self.show_preview_message("任务进行中，暂不预览")
            return
        if item.size > PREVIEW_LIMIT:
            self.show_preview_message("文件超过 8 MB，不做预览（仍可恢复）")
            return
        reader, volume = self.source, self.volume

        def load(_report=None):
            try:
                return b"".join(self.item_chunks(item, reader, volume)), None
            except volumes.Cancelled:
                raise
            except Exception as exc:  # 任一引擎的读取错误都显示在预览区
                return None, exc

        if not self.is_device:
            self.render_preview(*load())
            return

        def done(result):
            if self._selected_item() is item:
                self.render_preview(*result)

        self.run("读取预览", load, done, cancellable=True, quiet=True)

    def step_sector(self, delta: int):
        try:
            self.lba.set(str(max(0, int(self.lba.get()) + delta)))
        except ValueError:
            self.lba.set("0")
        self.read_sector()

    def read_sector(self):
        reader = self.source
        if reader is None:
            self.status.set("请先打开磁盘镜像或磁盘。")
            return
        if self.imaging:
            self.status.set("正在制作镜像，暂不能查看扇区。")
            return
        try:
            lba = int(self.lba.get().strip(), 0)
            if lba < 0 or lba * 512 >= reader.size:
                raise ValueError("扇区号超出范围")
        except ValueError as exc:
            self.status.set(f"无法读取扇区：{exc}")
            return

        def show(data):
            self.show_sector_dump(dr.format_hex_dump(data, base_offset=lba * 512))
            self.status.set(f"扇区 {lba}（偏移 0x{lba * 512:X}）")

        if self.is_device:
            self.run("读取扇区", lambda _report: reader.read(lba * 512, 512), show, quiet=True)
            return
        try:
            show(reader.read(lba * 512, 512))
        except (OSError, rawdisk.RawDiskError) as exc:
            self.status.set(f"无法读取扇区：{exc}")
