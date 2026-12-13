from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import shutil
import sys

from . import __version__
from .config import ConfigError, Settings, check_location
from .network import normalize_ipv4


THEMES = {"跟随系统": "system", "浅色": "light", "深色": "dark"}
AUTOMATIC = "自动选择局域网地址"


def parse_port(text):
    value = text.strip()
    if not value:
        return None
    if not value.isascii() or not value.isdecimal() or len(value) > 5 or int(value) > 65535:
        raise ConfigError("端口应为 0 到 65535 的整数。留空使用默认端口。")
    return int(value)


class SettingsDialog:
    def __init__(self, app):
        import tkinter as tk
        from tkinter import ttk

        self.app = app
        self.locked = app.options.locked
        self.base = app.options.base
        self.window = window = tk.Toplevel(app.root)
        window.withdraw()
        window.title("LanDrop 设置")
        window.configure(background=app.root.cget("background"))
        window.transient(app.root)
        window.protocol("WM_DELETE_WINDOW", self.cancel)
        window.bind("<Escape>", self.cancel)
        p = app.px
        window.columnconfigure(0, weight=1)
        window.rowconfigure(1, weight=1)
        self.port = tk.StringVar(window)
        self.ip = tk.StringVar(window)
        self.directory = tk.StringVar(window)
        self.address = tk.StringVar(window)
        self.read_only = tk.BooleanVar(window)
        self.minimize = tk.BooleanVar(window)
        self.open_browser = tk.BooleanVar(window)
        self.theme = tk.StringVar(window)
        self.folder_value = ""
        self.saving = False

        header = ttk.Frame(window)
        header.grid(row=0, column=0, sticky="ew", padx=p(22), pady=(p(18), p(14)))
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="设置", font=app.font(22, True)).grid(row=0, column=0, sticky="w")
        self.status = ttk.Label(header, style="Muted.TLabel", font=app.font(13))
        self.status.grid(row=0, column=1, sticky="e")
        self.tabs = tabs = ttk.Notebook(window)
        tabs.grid(row=1, column=0, sticky="nsew", padx=p(18))
        pages = []
        for name in ("网络", "存储", "分享", "通用"):
            page = ttk.Frame(tabs, padding=(p(8), p(16)))
            page.columnconfigure(0, weight=1)
            tabs.add(page, text=name)
            pages.append(page)
        network, storage, sharing, general = pages

        def title(page, row, text):
            ttk.Label(page, text=text, font=app.font(14, True)).grid(
                row=row, column=0, sticky="w", pady=(p(8) if row else 0, p(6)))

        def note(page, row, text):
            label = ttk.Label(page, text=text, style="Muted.TLabel", font=app.font(13), wraplength=p(418))
            label.grid(row=row, column=0, sticky="ew", pady=(p(5), p(7)))
            return label

        def check(page, row, text, variable, key):
            button = ttk.Checkbutton(page, text=text, variable=variable, cursor="hand2")
            button.grid(row=row, column=0, sticky="w", pady=p(8))
            if key in self.locked or (key == "tray" and sys.platform != "win32"):
                button.state(["disabled"])
            return button

        def button(parent, text, command, column, primary=False):
            widget = ttk.Button(parent, text=text, command=command, cursor="hand2",
                                style="Primary.TButton" if primary else "Normal.TButton")
            widget.grid(row=0, column=column, sticky="w", padx=(p(7) if column else 0, 0))
            return widget

        title(network, 0, "监听端口")
        self.port_entry = ttk.Entry(network, textvariable=self.port, font=app.font(14), width=12)
        self.port_entry.grid(row=1, column=0, sticky="w")
        if "port" in self.locked:
            self.port_entry.state(["disabled"])
        note(network, 2, "留空从 8000 开始自动顺延。填 0 由系统分配空闲端口。")
        title(network, 3, "局域网地址")
        self.adapter = ttk.Combobox(network, textvariable=self.ip, state="readonly", font=app.font(14))
        self.adapter.grid(row=4, column=0, sticky="ew")
        if "ip" in self.locked:
            self.adapter.state(["disabled"])
        title(network, 5, "当前连接地址")
        self.link = ttk.Entry(network, textvariable=self.address, state="readonly", width=1, font=app.font(13))
        self.link.grid(row=6, column=0, sticky="ew")
        note(network, 7, "地址含访问口令，请仅分享给可信设备。")

        title(storage, 0, "共享目录")
        self.path = ttk.Entry(storage, state="readonly", textvariable=self.directory, font=app.font(14), width=1)
        self.path.grid(row=1, column=0, sticky="ew")
        self.space = note(storage, 2, "")
        folders = ttk.Frame(storage)
        folders.grid(row=3, column=0, sticky="ew", pady=p(8))
        self.browse = button(folders, "浏览…", self.choose_folder, 0)
        if "dir" in self.locked:
            self.browse.state(["disabled"])
        button(folders, "打开共享目录", self.open_folder, 1)
        note(storage, 4, "保存后共享所选目录。切换目录会保留原位置的文件。请先检查新目录中的内容。")

        check(sharing, 0, "只读分享模式", self.read_only, "read_only")
        note(sharing, 1, "允许查看和下载，禁止上传、修改、删除和发送剪贴板内容。")
        title(sharing, 2, "访问口令")
        token_row = ttk.Frame(sharing)
        token_row.grid(row=3, column=0, sticky="w", pady=p(5))
        self.rotate = button(token_row, "重新生成随机访问口令", app.rotate_token, 0)
        note(sharing, 4, "确认后立即生效。原连接会失效，进行中的传输会中断。新口令只保存在内存中。")

        check(general, 0, "关闭窗口时最小化到托盘", self.minimize, "tray")
        note(general, 1, "取消勾选后，点击窗口关闭按钮将停止服务并退出软件。")
        check(general, 2, "启动后自动打开浏览器", self.open_browser, "open")
        title(general, 3, "桌面主题")
        self.theme_box = ttk.Combobox(general, state="readonly", textvariable=self.theme,
                                      values=tuple(THEMES), font=app.font(14))
        self.theme_box.grid(row=4, column=0, sticky="ew")
        self.about = ttk.Button(general, text="关于 LanDrop", command=self.show_about,
                                style="Normal.TButton", cursor="hand2")
        self.about.grid(row=5, column=0, sticky="w", pady=p(12))

        self.hint = ttk.Label(window, style="Muted.TLabel", font=app.font(12), wraplength=p(432))
        self.hint.grid(row=2, column=0, sticky="ew", padx=p(22), pady=(p(4), p(10)))
        footer = ttk.Frame(window)
        footer.grid(row=3, column=0, sticky="ew", padx=p(20), pady=(0, p(18)))
        footer.columnconfigure(1, weight=1)
        self.reset = button(footer, "恢复默认设置", self.restore_defaults, 0)
        self.cancel_button = button(footer, "取消", self.cancel, 2)
        self.save_button = button(footer, "保存", self.save, 3, True)
        self._load(app.settings)
        if "dir" not in self.locked and app.state.shared_dir != Path(self.directory.get()).absolute():
            self._folder(str(app.state.shared_dir))
        self.update_status(app.state, "")
        window.update_idletasks()
        width, height = max(p(494), window.winfo_reqwidth()), max(p(490), window.winfo_reqheight())
        window.minsize(width, height)
        x = max(0, min(app.root.winfo_rootx() + (app.root.winfo_width() - width) // 2,
                       window.winfo_screenwidth() - width - p(12)))
        y = max(0, min(app.root.winfo_rooty() + (app.root.winfo_height() - height) // 2,
                       window.winfo_screenheight() - height - p(64)))
        window.geometry(f"{width}x{height}+{x}+{y}")
        window.deiconify()
        window.grab_set()
        window.focus_set()

    def show_about(self):
        from tkinter import messagebox
        messagebox.showinfo("关于 LanDrop", f"LanDrop v{__version__}\n局域网文件与剪贴板互传\n"
                            "MIT 许可证 · 请仅在可信局域网中使用", parent=self.window)

    def _load(self, settings):
        self.draft = settings
        runtime = self.app.options.runtime(settings)
        port = runtime["port"] if "port" in self.locked else settings.preferred_port
        self.port.set("" if port is None else str(port))
        self.ip.set(runtime["lan_ip"] or settings.preferred_ip or AUTOMATIC)
        self._folder(settings.shared_dir if "dir" not in self.locked else "")
        self.read_only.set(runtime["read_only"])
        self.open_browser.set(runtime["open"])
        self.minimize.set(settings.minimize_to_tray)
        self.theme.set(next(key for key, value in THEMES.items() if value == settings.theme))
        locked = self.locked.intersection({"port", "ip", "dir", "read_only", "open"})
        self.hint.configure(text="启动参数或环境变量指定的选项已锁定。" if locked
                            else "保存前会显示设置文件的位置和需要重启的操作。")

    def _folder(self, value):
        self.folder_value = value
        selected = Path(value or self.base["shared_dir"]).absolute()
        self.directory.set(str(selected))
        self.path.xview_moveto(1)
        try:
            free = shutil.disk_usage(selected).free
            self.space.configure(text=f"磁盘剩余空间   {free / 1024 ** 3:.2f} GiB")
        except (ValueError, OSError):
            self.space.configure(text="目录不存在或无法读取磁盘空间。")

    def choose_folder(self):
        from tkinter import filedialog
        folder = filedialog.askdirectory(title="选择共享目录", initialdir=self.directory.get(),
                                         parent=self.window, mustexist=True)
        if folder:
            self._folder(str(Path(folder).resolve()))

    def open_folder(self):
        try:
            os.startfile(self.directory.get())
        except (OSError, AttributeError):
            self.app._show_error("无法打开目录，请检查文件夹和访问权限。")

    def update_status(self, state, busy):
        label = "服务异常" if state.error else ("服务运行中" if state.running else "服务已停止")
        self.status.configure(text=busy or label)
        self.address.set(state.lan_url if state.running and not busy else "—")
        self.adapter.configure(values=(AUTOMATIC, *state.lan_ips))
        self.rotate.configure(state="normal" if state.running and not busy else "disabled")
        self.saving = self.app.pending_settings is not None
        for control in (self.save_button, self.reset, self.cancel_button):
            control.configure(state="disabled" if busy else "normal")

    def restore_defaults(self):
        self._load(Settings())
        self.hint.configure(text="已载入默认值。点击保存后生效，启动参数仍优先。")

    def save(self):
        if self.app.busy:
            return
        try:
            ip = self.ip.get()
            if ip != AUTOMATIC and not normalize_ipv4(ip):
                raise ConfigError("请选择有效的网卡地址。")
            changes = {
                "port": ("preferred_port", parse_port(self.port.get())),
                "ip": ("preferred_ip", "" if ip == AUTOMATIC else ip),
                "dir": ("shared_dir", self.folder_value),
                "read_only": ("read_only", self.read_only.get()),
                "open": ("open_browser_on_start", self.open_browser.get()),
            }
            values = {field: value for key, (field, value) in changes.items() if key not in self.locked}
            settings = replace(self.draft, minimize_to_tray=self.minimize.get(),
                               theme=THEMES[self.theme.get()], **values)
            options = self.app.options
            check_location(options.path, options.runtime(settings)["shared_dir"], options.app_dir)
            if settings.shared_dir:
                check_location(options.path, settings.shared_dir, options.app_dir)
        except ConfigError as exc:
            self.app._show_error(str(exc))
            return
        self.app.apply_settings(settings)

    def cancel(self, event=None):
        if not self.saving:
            self.destroy()

    def destroy(self):
        self.app.dialog = None
        self.window.destroy()
