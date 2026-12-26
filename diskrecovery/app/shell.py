"""选中对象、磁盘切换、分区参数与右键菜单内容（不含任何界面控件）。"""

from __future__ import annotations

from ..engine import fsinfo, rawdisk, volumes
from .layout import CHS_HEADS, CHS_SECTORS, TABLE_SOURCES, Segment
from .model import fmt_size


class ShellFlow:
    def disk_targets(self) -> list[tuple]:
        """上一块/下一块可切换到的对象：本机磁盘与本次打开过的镜像。"""
        return [("disk", d) for d in self.disks] + [("image", p) for p in self.opened_images]

    def current_disk(self):
        if not self.is_device or not self.image:
            return None
        return next((d for d in self.disks if d.device_path.lower() == self.image.lower()), None)

    def step_disk(self, delta: int):
        targets = self.disk_targets()
        if self.busy or not targets:
            return
        disk = self.current_disk()
        current = ("disk", disk) if disk else ("image", self.image)
        index = targets.index(current) + delta if current in targets else (0 if delta > 0 else -1)
        kind, value = targets[index % len(targets)]
        if (kind, value) != current:
            self.open_listed_disk(value) if kind == "disk" else self.open_image(value)

    def disk_summary(self) -> str:
        if self.source is None:
            return "未打开磁盘"
        disk, size = self.current_disk(), self.source.size
        parts = [f"磁盘{disk.number}", f"接口:{disk.bus_type}", f"型号:{disk.model or '未知'}"] if disk else [
            f"{'磁盘' if self.is_device else '镜像'}:{self.image_title}"]
        parts += [f"容量:{fmt_size(size)}", f"扇区大小:{self.source.sector_size}",
                  f"总扇区数:{size // self.source.sector_size}",
                  f"柱面数:{size // 512 // (CHS_HEADS * CHS_SECTORS)}（按 {CHS_HEADS} 磁头/{CHS_SECTORS} 扇区换算）"]
        return "   ".join(parts)

    def scheme_text(self) -> str:
        if self.source is None:
            return ""
        if not self.scheme:
            return "无分区表"
        dynamic = any(e.mbr_type == 0x42 for e in self.entries.values())
        return f"{'动态' if dynamic else '基本'}\n{self.scheme}"

    def segment_lines(self, segment: Segment) -> tuple[str, str, str]:
        if segment.kind == "free":
            return "未分配" if self.partitions else "未分配/未识别", "空闲空间", fmt_size(segment.size)
        p = self.partitions[segment.index]
        return (f"{p.volume_label.strip() or '分区'}({segment.index})", p.type_name,
                fmt_size(p.size_bytes))

    def click_segment(self, segment: Segment):
        """单击分区条：选中、联动树与参数页；可浏览分区同时读取目录。"""
        if self.busy:
            return
        self.select_target(segment.kind, segment.index)
        if segment.kind == "part":
            if segment.index != self.current_part:
                self.load_partition(segment.index)
            else:
                self.view = ("fs", "/")
                self.refresh_list()
                self.sync_tree()

    def select_target(self, kind: str, index: int):
        self.selected = (kind, index)
        self.draw_map()
        self.sync_tree()
        self.show_params()

    def browse_selected(self):
        if self.selected and self.selected[0] == "part":
            self.show_files_tab()

    def target_lba(self) -> int | None:
        if self.selected and self.selected[0] == "part" and self.selected[1] < len(self.partitions):
            return self.partitions[self.selected[1]].offset_bytes // 512
        return None

    def target_gap(self) -> tuple[int, int] | None:
        if not self.selected or self.selected[0] != "free":
            return None
        for segment in self.segments:
            if (segment.kind, segment.index) == self.selected:
                return segment.offset // 512, (segment.offset + segment.size) // 512
        return None

    def disks_listed(self, result):
        disks, error = result
        self.disks = list(disks)
        if error is None:
            self.disk_state, self.disk_message = "ready", "" if disks else "没有发现磁盘或 U 盘"
        else:
            self.disk_state = "error"
            self.disk_message = ("无权限列出磁盘：请以管理员身份运行后刷新"
                                 if isinstance(error, rawdisk.PrivilegeError) else f"列出磁盘失败：{error}")
            self.log(self.disk_message)
        self.rebuild_tree(keep_dirs=True)
        self.update_tool_state()
        self.draw_map()

    def select_view(self, kind: str):
        """切换到目录/扫描结果视图时同步选中对象，避免工具栏沿用旧分区。"""
        self.selected = ("part", self.current_part) if kind == "dir" else None
        self.draw_map()
        self.show_params()

    def open_listed_disk(self, disk):
        self.open_device(disk.device_path, f"磁盘 {disk.number} {disk.model}".strip())

    def read_partition_info(self, reader, partitions, warnings) -> tuple[str, dict, dict]:
        """后台线程：分区表条目与各分区的文件系统参数。"""
        scheme, entries, info = "", {}, {}
        try:
            scheme, entries = fsinfo.table_info(reader, warnings)
            for i, p in enumerate(partitions):
                info[i] = fsinfo.volume_info(reader, p, warnings)
        except volumes.Cancelled:
            warnings.append("已停止读取分区详细参数。")
        except Exception as exc:  # 详细参数只是附加信息，不能拖垮整个分析
            warnings.append(f"读取分区详细参数失败：{str(exc) or type(exc).__name__}")
            return "", {}, {}
        return scheme, entries, info

    def browse_partition(self, index: int):
        self.show_files_tab()
        self.click_segment(Segment("part", index, 0, 0))

    def show_sector(self, offset: int):
        self.lba.set(str(offset // 512))
        self.show_sector_tab()
        self.read_sector()

    def show_parameters_tab(self):
        self.show_params_tab()

    def show_node(self, value: tuple):
        """右键“查看”：按树节点切换文件列表。"""
        kind, what = value
        self.select_view(kind)
        self.view = ("fs", what) if kind == "dir" else ("carve", what)
        self.refresh_list()
        self.sync_tree()
        self.show_files_tab()

    def _parameters(self) -> list[tuple[str, str] | None]:
        """详情区内容；None 为分组线。读不到的项目不出现。"""
        if self.source is None:
            return []
        kind, index = self.selected or (None, None)
        if kind == "part" and index is not None and index < len(self.partitions):
            p = self.partitions[index]
            info = self.fs_info.get(index, {})
            rows = [("文件系统类型", p.type_name), ("卷标", p.volume_label or "（无）"),
                    ("总容量", fmt_size(p.size_bytes)), ("总字节数", str(p.size_bytes))]

            def take(label, key, form=str):
                if key in info:
                    rows.append((label, form(info[key])))

            take("已用空间", "used_bytes", fmt_size)
            take("可用空间", "free_bytes", fmt_size)
            take("簇大小", "cluster_size")
            take("总簇数", "total_clusters")
            take("已用簇数", "used_clusters")
            take("空闲簇数", "free_clusters")
            rows += [("总扇区数", str(p.sector_count)), ("扇区大小", f"{self.source.sector_size} 字节"),
                     ("起始扇区", str(p.start_lba)), ("分区序号", str(index)), ("来源", p.source),
                     ("可浏览目录", "是" if p.type_name in volumes.BROWSABLE else "否")]
            if info:
                rows.append(None)
                take("卷序列号", "serial")
                take("版本号", "version")
                take("卷 UUID", "uuid")
                take("$MFT 簇号", "mft_lcn")
                take("$MFTMirr 簇号", "mirror_lcn")
                take("文件记录大小", "record_size")
                take("索引记录大小", "index_size")
            entry = self.entries.get(p.offset_bytes)
            if entry is not None:
                rows.append(None)
                if entry.type_guid:
                    rows += [("分区类型 GUID", entry.type_guid.upper()),
                             ("分区 GUID", str(entry.unique_guid).upper()),
                             ("分区名字", entry.name or "（无）"),
                             ("分区属性", f"0x{entry.attributes:016X}")]
                else:
                    rows += [("分区类型码", f"0x{entry.mbr_type:02X}"), ("活动分区", "是" if p.bootable else "否")]
            return rows
        for segment in self.segments:
            if kind == "free" and (segment.kind, segment.index) == self.selected:
                return [("类型", "未分配空间"), ("容量", fmt_size(segment.size)),
                        ("起始扇区", str(segment.offset // 512)), ("总扇区数", str(segment.size // 512))]
        return [("名称", self.image_title), ("位置", self.image),
                ("类型", "物理磁盘（只读）" if self.is_device else "磁盘镜像 / 虚拟磁盘 / RAID"),
                ("总容量", fmt_size(self.source.size)), ("总字节数", str(self.source.size)),
                ("扇区大小", f"{self.source.sector_size} 字节"), ("分区数", str(len(self.partitions)))]

    def parameters(self) -> list:
        rows = self._parameters()
        if self.volume_letter:
            rows = [("类型", "盘符卷（只读）") if r == ("类型", "物理磁盘（只读）") else r for r in rows]
        return rows

    def menu_entries(self, kind: str, value=None) -> list:
        """右键菜单内容：[(文字, 回调, 是否可用) 或 None（分隔线）]。"""
        if kind == "volume":
            return [("按盘符打开（只读）", lambda: self.open_volume(value), not self.busy),
                    ("刷新磁盘列表", self.refresh_disks, not self.busy)]
        entries = self._menu_entries(kind, value)
        if (kind == "part" and self.partitions[value].type_name == "BitLocker" and self.is_device
                and not self.volume_letter):
            entries.insert(0, ("按盘符打开解密后的内容…", lambda: self.offer_volume(value), not self.busy))
        return entries

    def _menu_entries(self, kind: str, value=None) -> list:
        """右键菜单内容：[(文字, 回调, 是否可用) 或 None（分隔线）]。"""
        idle = not self.busy
        ready = idle and self.source is not None
        write = idle and self.writable
        if kind == "part":
            p = self.partitions[value]
            table = write and p.source in TABLE_SOURCES  # 扫描发现/整卷的分区不在分区表里
            return [("浏览文件", lambda: self.browse_partition(value), ready and p.type_name in volumes.BROWSABLE),
                    ("扇区查看", lambda: self.show_sector(p.offset_bytes), ready),
                    ("分区参数", self.show_parameters_tab, True),
                    ("深度扫描整个磁盘", self.deep_scan, ready), None,
                    ("删除分区…", self.tool_delete, table), ("修改分区类型…", self.tool_type, table),
                    ("设为活动分区…", self.tool_active, table), ("调整分区大小…", self.tool_resize, table), None,
                    ("格式化分区…", self.tool_format, write), ("备份分区…", self.tool_backup, write),
                    ("还原分区…", self.tool_restore, write)]
        if kind == "free":
            offset = next((s.offset for s in self.segments if (s.kind, s.index) == ("free", value)), 0)
            return [("新建分区…", self.tool_create, write), ("扇区查看", lambda: self.show_sector(offset), ready),
                    ("分区参数", self.show_parameters_tab, True)]
        if kind == "source":
            return [("分析分区", self.analyze, ready), ("深度扫描", self.deep_scan, ready),
                    ("制作镜像…", self.make_image, ready), ("扇区查看", lambda: self.show_sector(0), ready), None,
                    ("新建分区表…", self.tool_new_table, write), ("新建分区…", self.tool_create, write),
                    ("从备份恢复分区表…", self.tool_restore_table, write), ("克隆镜像…", self.tool_clone, write),
                    ("安全擦除镜像…", self.tool_erase, write), None,
                    ("刷新磁盘列表", self.refresh_disks, idle)]
        if kind == "disk":
            return [("打开（只读）", lambda: self.open_listed_disk(value), idle),
                    ("刷新磁盘列表", self.refresh_disks, idle)]
        if kind == "image":
            return [("打开", lambda: self.open_image(value), idle), ("打开其他镜像…", self.pick_image, idle)]
        if kind in ("dir", "carve"):
            node = (kind, value)
            return [("查看文件", lambda: self.show_node(node), idle),
                    ("勾选其中全部文件", lambda: self.check_under(node, True), idle),
                    ("取消勾选其中文件", lambda: self.check_under(node, False), idle), None,
                    ("恢复已勾选文件…", self.recover, ready)]
        return [("刷新磁盘列表", self.refresh_disks, idle)]
