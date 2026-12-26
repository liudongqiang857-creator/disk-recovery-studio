# 数据恢复工作台（Disk Recovery Studio）

Windows 上的磁盘数据恢复工具，Python + PySide6 编写。[English below](#english)

![界面截图（合成数据、虚构设备）](docs/screenshot.png)

## ⚠️ 使用前必读

- **这是实验性软件**，开发时间很短，未经第三方审计或司法鉴定认证，按“原样”提供，不作任何保证。因使用造成的数据丢失或损坏由使用者自行承担。
- **重要数据请找专业机构**。先给磁盘做镜像，再对镜像操作。
- **恢复出的文件不要存回原盘**。
- 分区编辑、格式化、还原、克隆、擦除**只用于镜像文件**，使用前请另存一份副本。
- **只处理你自己的、或你获得授权处理的磁盘。**
- 固态硬盘上删除的文件多数已被系统清除（TRIM）。软件标记“良好”只表示空间未被重新分配，不代表内容还在。

## 功能与验证程度

| 功能 | 验证情况 |
|---|---|
| exFAT、FAT32 读取与恢复 | 在真实 U 盘上只读验证过（抽样比对） |
| NTFS 现存文件读取（含已解锁的 BitLocker 卷，按盘符打开） | 在一块真实分区上抽样验证过 |
| NTFS 已删除文件恢复 | 只有自动化测试 |
| ext4、VHD/VMDK/VDI、RAID 0/1/5、深度扫描、查找重复文件 | 只有自动化测试 |
| 分区编辑、FAT32/exFAT 格式化、备份还原、克隆、擦除 | 只有自动化测试，未用外部工具核对格式兼容性 |

已知限制：不支持扩展/逻辑分区编辑、NTFS 格式化、`$ATTRIBUTE_LIST`（零碎的大文件或大卷可能漏读）、动态虚拟磁盘；直接读物理盘无法解密 BitLocker。

## 安装与运行

需要 Windows 和 Python 3.12 或更高版本（[python.org](https://www.python.org/downloads/)，安装时勾选 “Add python.exe to PATH”），首次安装需要联网。

1. 下载本项目（Code → Download ZIP）并解压。
2. 双击 `安装并启动.bat`：检查 Python，在项目内建立 `.venv`，安装依赖，然后启动。（文件名含 `&` 的镜像不要拖到 `.bat` 图标上，请用程序里的“打开镜像”。）
3. 以后双击 `启动.bat`。

读取物理硬盘或 U 盘需要**以管理员身份运行**。

手动安装：

```bat
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m diskrecovery
```

详细说明见 [docs/使用说明.md](docs/使用说明.md)，设计说明见 [docs/design.md](docs/design.md)。

## 测试

```bat
.venv\Scripts\python -m unittest discover -s tests
```

测试只使用合成数据和内存假设备，不打开任何真实磁盘。

## 声明与许可

本项目与 DiskGenius 及其开发商没有任何关联，仅在界面布局和功能范围上参考了同类磁盘工具；图标与标志为本项目自行绘制。

以 [MIT 许可证](LICENSE) 发布。依赖的 PySide6 / Qt 按其自身许可证（LGPL 等）分发。

---

## English

A data recovery tool for Windows written in Python/PySide6. **The user interface is in Chinese only.**

### ⚠️ Read before use

- **Experimental software.** Developed over a short period, not independently audited or forensically certified, provided "as is" without warranty. You bear any data loss or damage.
- **For important data, use a professional service.** Image the disk first and work on the image.
- **Never save recovered files back to the source disk.**
- Partition editing, formatting, restore, clone and wipe **work on image files only**. Keep a copy first.
- **Only process disks you own or are authorized to process.**
- Files deleted on SSDs are usually already gone (TRIM). A "good" quality label only means the space has not been reallocated.

### Features and how far they are verified

| Feature | Verification |
|---|---|
| exFAT, FAT32 reading and recovery | Verified read-only on a real USB flash drive (sampled comparison) |
| Reading existing NTFS files (incl. unlocked BitLocker volumes opened by drive letter) | Sample-verified on one real partition |
| NTFS deleted-file recovery | Automated tests only |
| ext4, VHD/VMDK/VDI, RAID 0/1/5, deep scan, duplicate finder | Automated tests only |
| Partition editing, FAT32/exFAT format, backup/restore, clone, wipe | Automated tests only; format compatibility not checked with external tools |

Known limitations: no extended/logical partition editing, no NTFS formatting, no `$ATTRIBUTE_LIST` support (heavily fragmented large files or large volumes may be incomplete), no dynamic virtual disks; BitLocker cannot be decrypted when reading the physical disk.

### Install and run

Requires Windows and Python 3.12+ (tick "Add python.exe to PATH"); the first install needs network access. Download and unzip, double-click `安装并启动.bat` ("install and start"), and use `启动.bat` ("start") afterwards. Reading physical disks requires running as administrator. Manual install and test commands are shown above.

### Disclaimer and license

Not affiliated with DiskGenius or its developer; similar disk tools only served as a reference for layout and feature scope. Icons and logo are original. Released under the [MIT License](LICENSE); PySide6/Qt are distributed under their own licenses (LGPL etc.).
