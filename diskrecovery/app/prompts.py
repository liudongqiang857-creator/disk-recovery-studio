"""应用逻辑向用户提问的接口。

默认实现是“失败即拒绝”：确认一律为否、选文件一律为空、确认词为 None。
界面层用同名成员替换（见 diskrecovery.ui.prompts）。
"""

from types import SimpleNamespace

messagebox = SimpleNamespace(showerror=lambda *a, **k: None, showinfo=lambda *a, **k: None,
                             askokcancel=lambda *a, **k: False)
filedialog = SimpleNamespace(askopenfilename=lambda **k: "", askopenfilenames=lambda **k: [],
                             asksaveasfilename=lambda **k: "", askdirectory=lambda **k: "")
simpledialog = SimpleNamespace(askstring=lambda *a, **k: None)
