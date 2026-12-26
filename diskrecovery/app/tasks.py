"""后台任务、忙碌互斥、停止与关闭。界面层提供线程 (_start) 与事件投递 (emit_task_event)。"""

from __future__ import annotations

import time

from ..engine import rawdisk, volumes
from .model import ADMIN_HINT, CLOSE_TIMEOUT


_stuck: list = []  # 关窗超时仍未结束的线程：保住引用，避免被析构时进程崩溃


class TaskFlow:
    def busy_blocked(self) -> bool:
        """任务进行中时不弹文件框。"""
        if self.busy:
            self.status.set("任务进行中，请等待完成或停止后再操作。")
        return self.busy

    def run(self, label: str, work, done, cancellable: bool = False, quiet: bool = False):
        """后台执行 work(report)，回到界面线程调用 done(result)。"""
        if self.busy:
            return
        self.busy = True
        self.cancel.clear()
        self.update_tool_state()
        self.set_stop_enabled(cancellable)
        if not quiet:
            self.status.set(label + "…")
            self.log(label)
        self.start_progress()
        emit = self.emit_task_event

        def report(cur, total, text=None):
            emit("progress", (cur, total, text), None)

        def body():
            try:
                emit("ok", work(report), done)
            except volumes.Cancelled:
                emit("cancelled", None, None)
            except Exception as exc:  # 在界面上如实报告
                emit("error", exc, None)

        self.worker = self._start(body)

    def _handle(self, kind, payload, done):
        if kind == "disks":  # 后台列盘独立于 busy 任务
            self.disks_listed(payload)
            return
        if kind == "progress":
            cur, total, text = payload
            self.show_progress(cur, total)
            self.status.set(text or f"正在处理 {cur} / {total}")
            return
        self._idle()
        if kind == "cancelled":
            self.status.set("已停止。")
            self.log("已停止。")
        elif kind == "error":
            self._task_failed(payload)
        else:
            done(payload)

    def _idle(self):
        self.busy = self.imaging = self.writing = False
        self.cancel.clear()
        self.reset_progress()
        self.update_tool_state()
        self.restore_highlight()
        self._report_bad_sectors()

    def _report_bad_sectors(self):
        """读不出的扇区由数据源按零补齐并记录，这里如实告诉用户。"""
        raw = getattr(self.source, "raw", None)
        count = len(getattr(raw, "bad_sectors", None) or ())
        seen = self._bad_seen[1] if self._bad_seen[0] is raw else 0
        self._bad_seen = (raw, count)
        if count > seen:
            self.log(f"警告：源盘有 {count} 个扇区读不出（新增 {count - seen} 个），已按零处理；"
                     "涉及这些扇区的文件内容不完整。")

    def _task_failed(self, exc: Exception):
        if self.worker is None or not self.worker.is_alive():
            self._idle()
        message = str(exc) or type(exc).__name__
        self.status.set(f"操作失败：{message}")
        self.log(f"错误：{message}")
        if isinstance(exc, rawdisk.PrivilegeError):
            message += "\n\n" + ADMIN_HINT
        self.messagebox.showerror("操作失败", message)

    def stop(self):
        if self.busy and self.stop_enabled():
            self.cancel.set()
            self.status.set("正在停止…")

    def shutdown(self):
        """取消后台任务并限时等待它结束，然后关闭数据源。"""
        if self.closing:
            return
        self.closing = True
        self.cancel.set()
        deadline = time.monotonic() + CLOSE_TIMEOUT
        for task in list(self._tasks):
            task.join(max(deadline - time.monotonic(), 0))
        stuck = [t for t in self._tasks if t.is_alive()]
        if stuck:
            _stuck.extend(stuck)
            if self.worker in stuck:
                return  # 仍卡在读取中：不在它脚下关句柄，随进程退出释放
        self.close_source()

    def may_close(self) -> bool:
        """正在写镜像时拒绝关窗口；否则取消并等待后台任务，再关闭数据源。"""
        if self.writing:
            self.messagebox.showinfo("正在写入", "正在写入镜像，现在关闭可能损坏镜像。请等待任务完成。")
            return False
        self.shutdown()
        return True
