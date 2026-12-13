from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
import io
import math
import os
from pathlib import Path
import queue
import struct
import sys
import time
import webbrowser

from . import __version__
from .__main__ import _read_env_str, _TRUE_ENV_VALUES, build_parser, resolve_runtime_config
from .config import ConfigError, Settings, desktop_paths, load_settings, save_settings
from .qrcode_gen import encode_qr_matrix
from .service_controller import ServiceController, ServiceError, ServiceState
from .settings_dialog import SettingsDialog
from .single_instance import SingleInstance
from .windows_tray import WindowsTray, configure_process, foreground


ICON = Path(__file__).with_name("assets") / "landrop.ico"
BG, WHITE, EDGE = "#f4f6f9", "#ffffff", "#dce3ee"
INK, MUTED, BLUE = "#0f172a", "#576980", "#2563eb"
GREEN, RED = "#15803d", "#c52929"


@dataclass(frozen=True)
class DesktopOptions:
    path: Path
    app_dir: Path
    locked: frozenset[str]
    base: dict = field(repr=False)

    def runtime(self, settings):
        config = self.base.copy()
        if "dir" not in self.locked and settings.shared_dir:
            config.update(shared_dir=settings.shared_dir, require_existing=True)
        if "port" not in self.locked and settings.preferred_port is not None:
            config.update(port=settings.preferred_port, auto_port_fallback=False)
        if "ip" not in self.locked:
            config["preferred_ip"] = settings.preferred_ip or None
        if "read_only" not in self.locked:
            config["read_only"] = settings.read_only
        if "open" not in self.locked:
            config["open"] = settings.open_browser_on_start
        return config


def parse_options(argv, portable_dir=None):
    parser = build_parser(portable_dir=portable_dir)
    config_path, installed_shared = desktop_paths(portable_dir)
    if installed_shared is not None:
        parser.set_defaults(dir=str(installed_shared))
    parser.prog = "LanDrop.exe" if portable_dir else "python -m landrop.desktop"
    parser.add_argument("--config")
    parser.set_defaults(open=False)
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        try:
            args = parser.parse_args(argv)
            config = resolve_runtime_config(parser, args)
            if args.config is not None and not args.config.strip():
                parser.error("Empty --config")
        except SystemExit as exc:
            if exc.code == 0:
                return None
            raise ServiceError("启动参数无效，请检查端口、IP 地址、口令和环境变量。") from None
    config.pop("no_qr")
    locked = set(getattr(args, "_cli_provided", ()))
    for key in ("port", "ip", "dir", "read_only", "open"):
        value = _read_env_str(os.environ, "LANDROP_" + key.upper())
        if value is not None and key not in locked:
            locked.add(key)
            if key == "open":
                config["open"] = value.lower() in _TRUE_ENV_VALUES
    explicit = args.config or _read_env_str(os.environ, "LANDROP_CONFIG")
    path = Path(explicit).absolute() if explicit else config_path
    app_dir = portable_dir or Path(__file__).resolve().parents[1]
    return DesktopOptions(path, app_dir, frozenset(locked), config)


def desktop_config(argv, portable_dir=None, settings=Settings()):
    options = parse_options(argv, portable_dir)
    return options.runtime(settings) if options else None


def qr_pixels(matrix, side):
    size = len(matrix) + 8
    module = max(1, side // size)
    return module, size * module


def _logo_data(size):
    data = ICON.read_bytes()
    count = struct.unpack_from("<H", data, 4)[0]
    images = {}
    for i in range(count):
        width, length, offset = struct.unpack_from("<B7xII", data, 6 + 16 * i)
        images[width or 256] = data[offset:offset + length]
    return images[min(images, key=lambda n: abs(n - size))]


def dark_theme(theme):
    if theme == "system" and sys.platform == "win32":
        import winreg
        try:
            key = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as settings:
                return winreg.QueryValueEx(settings, "AppsUseLightTheme")[0] == 0
        except OSError:
            return False
    return theme == "dark"


class DesktopWindow:
    def __init__(self, root, controller: ServiceController, auto_open=False, *,
                 options=None, settings=Settings(), instance=None):
        self.root = root
        self.controller = controller
        self.options = options or parse_options([])
        self.settings = settings
        self.instance = instance
        self.dialog = None
        self.pending_settings = None
        self.actions = queue.SimpleQueue()
        self.tray = WindowsTray(ICON, self.actions)
        self.tray_hint_shown = False
        self.showing_hint = False
        self.dark = dark_theme(settings.theme)
        self.auto_open = auto_open
        self.state = controller.status()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="LanDrop-control")
        self.job = None
        self.busy = ""
        self.closing = False
        self.next_refresh = 0
        self.qr_url = ""
        self.matrix = None
        self.images = []
        self.notice_timer = None
        self.scale = round(root.winfo_fpixels("1i") / 96, 2)
        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self.request_close)
        self.root.bind("<Unmap>", self._minimized)
        self.root.report_callback_exception = self._callback_error
        self._submit(controller.start, "正在启动")
        self.tray.start()
        self.root.after(50, self._poll)

    def px(self, length):
        return max(1, round(length * self.scale))

    def font(self, size, bold=False):
        return ("Microsoft YaHei UI", -self.px(size), "bold" if bold else "normal")

    def _surface(self, fill, border, radius):
        from tkinter import PhotoImage

        r = self.px(radius)
        n = 2 * r + self.px(32)
        image = PhotoImage(master=self.root, width=n, height=n)
        for y in range(n):
            dy = max(0, r - y - .5, y + .5 - (n - r))
            for inset, color in ((0, border), (1, fill)):
                if min(y, n - 1 - y) < inset:
                    continue
                x = round(r - math.sqrt(max(0, (r - inset) ** 2 - dy ** 2)))
                image.put(color, to=(x, y, n - x, y + 1))
        self.images.append(image)
        return image

    def _styles(self):
        from tkinter import ttk

        style = ttk.Style(self.root)
        name = "landrop-dark" if self.dark else "landrop-light"
        bg, card, edge, ink, muted = (("#111827", "#1f2937", "#405168", "#f3f4f6", "#b3c2d9")
                                     if self.dark else (BG, WHITE, EDGE, INK, MUTED))
        field_bg = "#29374b" if self.dark else "#f8fafc"
        self.muted = muted
        self.root.configure(background=bg)
        self.root.option_add("*TCombobox*Listbox.font", self.font(14))
        self.root.option_add("*TCombobox*Listbox.background", field_bg)
        self.root.option_add("*TCombobox*Listbox.foreground", ink)
        if hasattr(self, "directory"):
            self.directory.configure(readonlybackground=card, fg=ink)
            self.notice.configure(foreground=muted)
        if self.dialog:
            self.dialog.window.configure(background=bg)
        if name in style.theme_names():
            style.theme_use(name)
            return
        style.theme_create(name, parent="clam")
        style.theme_use(name)
        style.configure(".", font=self.font(14), foreground=ink, background=bg,
                        fieldbackground=field_bg, bordercolor=edge, darkcolor=edge, lightcolor=card)
        style.configure("TFrame", background=bg)
        style.configure("White.TFrame", background=card)
        style.configure("Line.TFrame", background=edge)
        style.configure("Muted.TLabel", foreground=muted)
        style.configure("Detail.TLabel", foreground=muted, background=card)
        style.configure("Value.TLabel", background=card)
        style.configure("TNotebook", borderwidth=0, tabmargins=0)
        style.configure("TNotebook.Tab", padding=(self.px(17), self.px(9)), foreground=muted)
        style.map("TNotebook.Tab", foreground=[("selected", WHITE), ("active", ink)],
                  background=[("selected", BLUE), ("active", card)])
        style.configure("TEntry", padding=self.px(7), insertcolor=ink)
        style.map("TEntry", fieldbackground=[("readonly", field_bg), ("disabled", bg)],
                  foreground=[("disabled", muted)])
        style.configure("TCheckbutton", indicatorsize=self.px(17), indicatormargin=(0, 0, self.px(8), 0),
                        indicatorbackground=card, indicatorforeground=ink)
        style.map("TCheckbutton", background=[("active", bg)], foreground=[("disabled", muted)],
                  indicatorbackground=[("selected", BLUE)], indicatorforeground=[("selected", WHITE)])
        style.element_create("Panel", "image", self._surface(card, edge, 14),
                             border=self.px(14), padding=0)
        style.layout("Panel.TFrame", [("Panel", {"sticky": "nswe"})])
        style.configure("Panel.TFrame", background=bg)
        style.configure("TCombobox", arrowsize=self.px(15), padding=self.px(5), arrowcolor=muted)
        style.map("TCombobox", fieldbackground=[("readonly", field_bg), ("disabled", bg)],
                  selectbackground=[("readonly", field_bg)], selectforeground=[("readonly", ink)],
                  foreground=[("disabled", muted)], arrowcolor=[("active", BLUE)],
                  bordercolor=[("focus", BLUE), ("!focus", edge)])
        hover_bg = "#293d58" if self.dark else "#eff6ff"
        for name, fill, border, hover, fg in (
            ("Primary", BLUE, BLUE, "#1d4ed8", WHITE),
            ("Normal", card, edge, hover_bg, ink if self.dark else "#1e3659"),
            ("Stop", bg, bg, "#54292f" if self.dark else "#fee2e2", "#ffa1a1" if self.dark else RED),
            ("Start", bg, bg, hover_bg, "#93c5fd" if self.dark else BLUE),
            ("Exit", bg, bg, hover_bg, muted),
        ):
            base = self._surface(fill, border, 8)
            active = self._surface(hover, hover if border == fill else "#93b5ee", 8)
            disabled = self._surface(edge, edge, 8)
            style.element_create(name, "image", base, ("disabled", disabled),
                                 ("active", active), ("focus", active), border=self.px(8),
                                 width=1, height=1, padding=0)
            style.layout(name + ".TButton", [(name, {"sticky": "nswe", "children": [
                ("Button.padding", {"sticky": "nswe", "children": [
                    ("Button.label", {"sticky": "nswe"})]})]})])
            style.configure(name + ".TButton", anchor="center", foreground=fg,
                            font=self.font(14, name == "Primary"), padding=(self.px(10), self.px(6)))
            style.map(name + ".TButton", foreground=[("disabled", "#8191a7")])

    def _build(self):
        import tkinter as tk
        from tkinter import ttk

        root, p = self.root, self.px
        root.title("LanDrop")
        root.configure(background=BG)
        if sys.platform == "win32":
            root.iconbitmap(default=str(ICON))
            root.iconbitmap(str(ICON))
        self.logo = tk.PhotoImage(master=root, data=_logo_data(p(48)))
        if sys.platform != "win32":
            root.iconphoto(True, self.logo)
        self._styles()
        min_height = p(550)
        height = min(p(696), max(min_height, root.winfo_screenheight() - p(100)))
        root.geometry(f"{p(520)}x{height}")
        root.minsize(p(418), min_height)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)

        header = ttk.Frame(root)
        header.grid(row=0, column=0, sticky="ew", padx=p(24), pady=(p(21), p(17)))
        header.columnconfigure(1, weight=1)
        ttk.Label(header, image=self.logo).grid(row=0, column=0, rowspan=2, padx=(0, p(13)))
        ttk.Label(header, text="LanDrop", font=("Segoe UI", -p(24), "bold")).grid(
            row=0, column=1, sticky="w")
        ttk.Label(header, text="局域网文件与剪贴板互传", style="Muted.TLabel", font=self.font(13)).grid(
            row=1, column=1, sticky="w")
        self.badge = ttk.Label(header, padding=(p(10), p(5)), font=self.font(13, True))
        self.badge.grid(row=0, column=2, rowspan=2, sticky="e")

        panel = ttk.Frame(root, style="Panel.TFrame")
        panel.grid(row=1, column=0, sticky="nsew", padx=p(22))
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(panel, bg=WHITE, width=1, height=1, highlightthickness=0)
        self.canvas.grid(row=0, column=0, sticky="nsew", padx=p(16), pady=(p(12), 0))
        self.canvas.bind("<Configure>", self._draw_qr)
        self.tip = ttk.Label(panel, anchor="center", style="Detail.TLabel",
                             font=self.font(13))
        self.tip.grid(row=1, column=0, sticky="ew", pady=(p(5), p(13)), padx=p(10))

        details = ttk.Frame(panel, style="White.TFrame")
        details.grid(row=2, column=0, sticky="ew", padx=p(22), pady=(0, p(11)))
        details.columnconfigure(1, weight=1)
        ttk.Frame(details, style="Line.TFrame", height=1).grid(
            row=0, column=0, columnspan=2, sticky="ew", pady=(0, p(8)))
        for i, title in enumerate(("网络地址", "共享目录", "分享模式"), 1):
            ttk.Label(details, text=title, style="Detail.TLabel").grid(
                row=i, column=0, sticky="w", padx=(0, p(20)), pady=p(7))
        self.network = ttk.Combobox(details, state="readonly", width=21,
                                    font=("Segoe UI", -p(15)))
        self.network.grid(row=1, column=1, sticky="w")
        self.network.bind("<<ComboboxSelected>>", self._select_network)
        self.directory = tk.Entry(details, font=self.font(14), bd=0, highlightthickness=0,
                                  readonlybackground="#1f2937" if self.dark else WHITE,
                                  fg="#f3f4f6" if self.dark else INK, width=1)
        self.directory.grid(row=2, column=1, sticky="ew")
        for event in ("<Configure>", "<FocusIn>", "<FocusOut>"):
            self.directory.bind(event, self._display_directory)
        self.mode = ttk.Label(details, style="Value.TLabel")
        self.mode.grid(row=3, column=1, sticky="w")

        actions = ttk.Frame(root)
        actions.grid(row=2, column=0, sticky="ew", padx=p(22), pady=(p(16), p(9)))
        actions.columnconfigure((0, 1), weight=1, uniform="actions")
        self.buttons = {}
        for i, (title, action) in enumerate((
            ("打开传输页面", self.open_page), ("打开共享目录", self.open_folder),
            ("复制连接地址", self.copy_link), ("更改共享目录", self.choose_folder),
        )):
            row, col = divmod(i, 2)
            button = ttk.Button(actions, text=title, command=action, cursor="hand2",
                                style="Normal.TButton" if i else "Primary.TButton")
            actions.rowconfigure(row, minsize=p(48))
            button.grid(row=row, column=col, sticky="nsew", pady=p(4),
                        padx=(p(5) * col, p(5) * (1 - col)))
            self.buttons[title] = button

        footer = ttk.Frame(root)
        footer.grid(row=3, column=0, sticky="ew", padx=p(22), pady=(0, p(14)))
        footer.columnconfigure(0, weight=1)
        self.notice = ttk.Label(footer, text="v" + __version__, foreground=self.muted,
                                width=1, font=self.font(13))
        self.notice.grid(row=0, column=0, sticky="ew", padx=p(3))
        self.settings_button = ttk.Button(footer, text="设置", style="Exit.TButton", width=5,
                                          command=self.show_settings, cursor="hand2")
        self.settings_button.grid(row=0, column=1)
        self.toggle = ttk.Button(footer, command=self.toggle_service, cursor="hand2", width=8)
        self.toggle.grid(row=0, column=2)
        self.exit = ttk.Button(footer, text="退出软件", style="Exit.TButton", width=8,
                               command=self.close, cursor="hand2")
        self.exit.grid(row=0, column=3)

    def _display_directory(self, event=None):
        entry = self.directory
        path = str(self.state.shared_dir)
        available = entry.winfo_width() - self.px(5)
        if self.root.focus_get() != entry and available > 0:
            def fits(text):
                return entry.tk.call("font", "measure", self.font(14), text) <= available

            if not fits(path):
                head = path[:3] + "…"
                low, high = 0, len(path)
                while high - low > 1:
                    middle = (low + high) // 2
                    if fits(head + path[-middle:]):
                        low = middle
                    else:
                        high = middle
                path = head + path[len(path) - low:]
        if entry.get() != path:
            entry.configure(state="normal")
            entry.delete(0, "end")
            entry.insert(0, path)
            entry.configure(state="readonly")

    def _draw_qr(self, event=None):
        canvas = self.canvas
        canvas.delete("all")
        width, height = canvas.winfo_width(), canvas.winfo_height()
        x, y = width // 2, height // 2
        if not self.matrix:
            if self.busy:
                text, color = self.busy + "…", MUTED
            elif self.state.error:
                text, color = self.state.error, RED
            elif self.state.running:
                text, color = "链接过长，无法生成二维码", RED
            else:
                text, color = "服务已停止", MUTED
            canvas.create_text(x, y, text=text, fill=color, font=self.font(16, True),
                               justify="center", width=max(1, width - self.px(16)))
            return
        available = min(width, height) - 2 * self.px(4)
        module, side = qr_pixels(self.matrix, min(available, self.px(360)))
        left, top = x - side // 2, y - side // 2
        for row, cells in enumerate(self.matrix, 4):
            for col, dark in enumerate(cells, 4):
                if dark:
                    a, b = left + col * module, top + row * module
                    canvas.create_rectangle(a, b, a + module, b + module, outline="", fill="black")
        gap = self.px(2)
        for a, dx in ((left - gap, 1), (left + side + gap, -1)):
            for b, dy in ((top - gap, 1), (top + side + gap, -1)):
                canvas.create_line(a + dx * self.px(16), b, a, b, a, b + dy * self.px(16),
                                   width=self.px(2), fill="#91bafa")

    def _render(self, state):
        self.state = state
        running = state.running and self.busy not in ("正在停止", "正在退出", "正在重启", "正在换口令")
        if self.busy:
            label, fg, bg = self.busy, BLUE, "#e3eeff"
        elif state.error:
            label, fg, bg = "服务异常", RED, "#fee2e2"
        elif running:
            label, fg, bg = "服务运行中", GREEN, "#dcfce7"
        else:
            label, fg, bg = "服务已停止", MUTED, "#e2e8f0"
        self.badge.configure(text="●  " + label, foreground=fg, background=bg)
        self.tray.update(label + (f" · 端口 {state.port}" if running else ""), running, bool(self.busy))
        url = state.lan_url if running else ""
        if url != self.qr_url:
            self.qr_url = url
            try:
                self.matrix = encode_qr_matrix(url) if url else None
            except ValueError:
                self.matrix = None
        self._draw_qr()
        if not running:
            tip = " " if self.busy else "启动服务后即可连接"
        elif not self.matrix:
            tip = "请复制连接地址，或缩短口令后重新启动"
        elif state.warning:
            tip = state.warning
        elif state.lan_ip.startswith("127."):
            tip = "当前地址仅本机可用"
        else:
            tip = "手机连接同一 Wi-Fi 后扫码"
        self.tip.configure(text=tip)
        values = [f"{ip}:{state.port}" for ip in state.lan_ips] if running else []
        can_select = len(values) > 1 and not self.busy and "ip" not in self.options.locked
        self.network.configure(values=values, state="readonly" if can_select else "disabled")
        self.network.set(f"{state.lan_ip}:{state.port}" if running else "—")
        self._display_directory()
        self.mode.configure(text="只读" if state.read_only else "可读写")
        for title, button in self.buttons.items():
            disabled = self.busy or (not running and title in ("打开传输页面", "复制连接地址"))
            if title == "更改共享目录" and "dir" in self.options.locked:
                disabled = True
            button.configure(state="disabled" if disabled else "normal")
        self.settings_button.configure(state="disabled" if self.busy else "normal")
        if self.dialog:
            self.dialog.update_status(state, self.busy)
        self.toggle.configure(text="停止服务" if state.running else "启动服务",
                              style="Stop.TButton" if state.running else "Start.TButton",
                              state="disabled" if self.busy else "normal")

    def _message(self, message, error=False):
        if self.notice_timer:
            self.root.after_cancel(self.notice_timer)
        color = ("#fda4af" if error else "#86efac") if self.dark else (RED if error else GREEN)
        self.notice.configure(text=message, foreground=color)
        self.notice_timer = self.root.after(4000, self._clear_message)

    def _clear_message(self):
        self.notice_timer = None
        self.notice.configure(text="v" + __version__, foreground=self.muted)

    def _submit(self, operation, label):
        if self.busy or self.closing:
            return
        self.busy = label
        self._render(self.state)
        self.job = self.pool.submit(operation)

    def _poll(self):
        try:
            if not self.closing:
                self._dispatch_actions()
            self._process_job()
        finally:
            if not self.closing or self.job is not None:
                self.root.after(100, self._poll)

    def _process_job(self):
        if self.job and self.job.done():
            job, label = self.job, self.busy
            self.job = None
            self.busy = ""
            self.next_refresh = time.monotonic() + 5
            pending, self.pending_settings = self.pending_settings, None
            try:
                result = job.result()
            except Exception as exc:
                message = str(exc) if isinstance(exc, (ServiceError, ConfigError)) else "操作失败，请重试。"
                result = self.controller.status()
                if not self.closing and (result.running or pending is not None):
                    self._show_error(message)
                if not result.running:
                    result = ServiceState(result.shared_dir, result.read_only, error=message)
            else:
                if pending is not None and not self.closing:
                    self.settings = pending
                    if self.dialog:
                        self.dialog.destroy()
                    self._update_theme()
                    self._message("设置已保存")
                if label == "正在换口令" and not self.closing:
                    self._message("口令已更新")
            if self.closing:
                self.root.destroy()
                return
            if label or result != self.state:
                self._render(result)
                if result.error and self.root.state() == "withdrawn":
                    self.show_window()
            if label == "正在启动" and result.running and self.auto_open:
                self.auto_open = False
                self.open_page()
        if self.job is None:
            if self.state.running:
                current = self.controller.status()
                if current != self.state:
                    self._render(current)
                    if current.error:
                        self.show_window()
            if time.monotonic() >= self.next_refresh:
                self._update_theme()
                self.next_refresh = time.monotonic() + 5
                if self.state.running:
                    self.job = self.pool.submit(self.controller.refresh_network)

    def _update_theme(self):
        dark = dark_theme(self.settings.theme)
        if self.dark != dark:
            self.dark = dark
            self._styles()

    def _dispatch_actions(self):
        if self.instance and self.instance.requested():
            self.show_window()
        while not self.closing:
            try:
                action = self.actions.get_nowait()
            except queue.Empty:
                break
            if action == "exit":
                self.close()
            elif action == "show":
                self.show_window()
            elif action == "unavailable":
                self.show_window()
                self._message("托盘不可用", error=True)
            elif not self.busy:
                if action == "settings":
                    self.show_settings()
                elif action == "toggle":
                    self.toggle_service()
                elif action == "page" and self.state.running:
                    self.open_page()
                elif action == "folder":
                    self.open_folder()
                elif action == "copy" and self.state.running:
                    self.copy_link()

    def show_window(self):
        if self.closing:
            return
        self.root.deiconify()
        target = self.dialog.window if self.dialog else self.root
        target.deiconify()
        target.lift()
        target.update_idletasks()
        if sys.platform == "win32":
            foreground(int(target.wm_frame(), 0), alert=True)
        target.focus_force()

    def _minimized(self, event):
        if (event.widget is self.root and not self.closing and self.settings.minimize_to_tray
                and self.tray.ready.is_set() and self.root.state() == "iconic"):
            self.root.after_idle(self._hide_to_tray)

    def _hide_to_tray(self):
        from tkinter import messagebox
        if self.showing_hint or self.closing or not self.tray.ready.is_set():
            return
        if not self.tray_hint_shown:
            self.showing_hint = True
            try:
                if self.root.state() == "iconic":
                    self.show_window()
                messagebox.showinfo(
                    "最小化到托盘", "LanDrop 将保留在系统托盘。运行中的文件共享服务会继续在后台提供访问。\n\n"
                    "双击托盘图标可恢复窗口。要停止共享并退出，请右键选择「退出 LanDrop」。",
                    parent=self.root)
                self.tray_hint_shown = True
            finally:
                self.showing_hint = False
        if not self.closing and self.tray.ready.is_set():
            self.root.withdraw()

    def request_close(self):
        if self.settings.minimize_to_tray and self.tray.ready.is_set():
            self._hide_to_tray()
        else:
            self.close()

    def show_settings(self):
        if self.closing or self.busy:
            return
        self.show_window()
        if self.dialog is None:
            self.dialog = SettingsDialog(self)

    def apply_settings(self, settings):
        from tkinter import messagebox
        if self.busy or self.closing:
            return
        runtime = self.options.runtime(settings)
        path = Path(runtime["shared_dir"]).absolute()
        restart = self.state.running and (
            self.state.shared_dir != path or self.state.read_only != runtime["read_only"]
            or self.controller.port != runtime["port"]
            or self.controller.auto_port_fallback != runtime["auto_port_fallback"])
        message = f"将设置保存到以下位置？\n{self.options.path}\n\n共享目录\n{path}"
        if path != self.state.shared_dir:
            message += "\n原目录中的文件会保留在原处。请确认新目录中的文件均可分享。"
        if restart:
            message += "\n\n需要重启服务。传输将中断，内存剪贴板会清空，连接地址可能改变。"
        if not messagebox.askokcancel("保存设置", message, parent=self.dialog.window):
            return
        self.pending_settings = settings

        def apply():
            return self.controller.reconfigure(
                shared_dir=path, port=runtime["port"], auto_port_fallback=runtime["auto_port_fallback"],
                read_only=runtime["read_only"], preferred_ip=runtime.get("preferred_ip") or "",
                require_existing=runtime.get("require_existing", False),
                persist=lambda: save_settings(self.options.path, settings, path, self.options.app_dir))

        self._submit(apply, "正在重启" if restart else "正在保存")

    def rotate_token(self):
        from tkinter import messagebox
        if self.busy or self.closing or not self.state.running:
            return
        message = ("原连接和二维码将失效。服务会重启，断开所有客户端，中止传输并清空内存剪贴板。"
                   "请使用新的二维码或地址连接。")
        if self.options.base["token"]:
            message += "\n\n本次将停用指定的固定口令。下次启动程序时如仍指定该口令，它将重新生效。"
        if messagebox.askokcancel("重新生成随机访问口令", message, parent=self.dialog.window):
            self._submit(self.controller.rotate_token, "正在换口令")

    def _show_error(self, message):
        from tkinter import messagebox
        if self.root.state() == "withdrawn":
            self.show_window()
        messagebox.showerror("LanDrop", message, parent=self.dialog.window if self.dialog else self.root)

    def _callback_error(self, *args):
        self._show_error("界面操作失败，请重试或重新启动 LanDrop。")

    def _select_network(self, event=None):
        ip = self.network.get().partition(":")[0]
        if ip != self.state.lan_ip:
            self._submit(lambda: self.controller.refresh_network(ip), "正在切换")

    def open_page(self):
        try:
            opened = webbrowser.open(self.state.local_url)
        except Exception:
            opened = False
        if not opened:
            self._show_error("无法打开默认浏览器，请复制连接地址。")

    def open_folder(self):
        try:
            os.startfile(self.state.shared_dir)
        except (OSError, AttributeError):
            self._show_error("无法打开共享目录，请检查目录是否存在和访问权限。")

    def copy_link(self):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(self.state.lan_url)
        except Exception:
            self._message("复制失败，请重试", error=True)
        else:
            self._message("已复制连接地址")

    def choose_folder(self):
        from tkinter import filedialog, messagebox
        folder = filedialog.askdirectory(title="选择共享目录（原文件保留在原处）",
                                         initialdir=self.state.shared_dir, mustexist=True, parent=self.root)
        if not folder or Path(folder) == self.state.shared_dir:
            return
        message = f"将共享以下目录中的文件，原目录文件不会移动。\n\n{folder}"
        if self.state.running:
            message += "\n\n服务将重启，传输会中断，内存剪贴板可能被清空。连接地址可能更改。"
        if messagebox.askokcancel("确认更改共享目录", message, parent=self.root):
            self._submit(lambda: self.controller.reconfigure(shared_dir=folder, require_existing=True),
                         "正在重启" if self.state.running else "正在切换")

    def toggle_service(self):
        from tkinter import messagebox
        if self.closing or self.busy:
            return
        if self.state.running:
            if messagebox.askokcancel("停止服务", "传输会中断，内存剪贴板可能被清空。确定停止服务吗？",
                                      parent=self.dialog.window if self.dialog else self.root):
                self._submit(self.controller.stop, "正在停止")
        else:
            self._submit(self.controller.start, "正在启动")

    def close(self):
        if not self.closing:
            self.closing = True
            if self.dialog:
                self.dialog.destroy()
            if self.notice_timer:
                self.root.after_cancel(self.notice_timer)
                self.notice_timer = None
            self.busy = "正在退出"
            self.exit.configure(state="disabled")
            self._render(self.state)
            self.job = self.pool.submit(self._shutdown)

    def _shutdown(self):
        try:
            self.controller.stop()
        finally:
            self.tray.stop()


def main(argv=None, portable_dir=None):
    instance = SingleInstance()
    try:
        if not instance.acquire():
            return 0
        return _run_window(argv, portable_dir, instance)
    finally:
        instance.close()


def _run_window(argv, portable_dir, instance):
    configure_process()
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    window = None
    try:
        try:
            options = parse_options(argv, portable_dir)
        except (ServiceError, ConfigError) as exc:
            messagebox.showerror("LanDrop", str(exc), parent=root)
            return 2
        if options is None:
            messagebox.showinfo("LanDrop", "桌面设置路径可通过 --config 或 LANDROP_CONFIG 指定。\n"
                                "详细参数请运行 LanDrop-CLI.exe --help 或 python -m landrop --help。", parent=root)
            return 0
        try:
            settings, invalid = load_settings(options.path)
        except ConfigError as exc:
            if not messagebox.askokcancel("设置异常", f"{exc}\n{options.path}\n\n本次使用默认设置启动？"
                                         "原文件将保留，直到你确认保存设置。", parent=root):
                return 2
            settings, invalid = Settings(), ()
        if invalid:
            messagebox.showwarning("部分设置无效", "以下设置将使用默认值\n" + "、".join(invalid), parent=root)
        config = options.runtime(settings)
        auto_open = config.pop("open")
        controller = ServiceController(**config, config_path=options.path, app_dir=options.app_dir)
        window = DesktopWindow(root, controller, auto_open, options=options, settings=settings, instance=instance)
        root.deiconify()
        root.mainloop()
        return 0
    finally:
        if window:
            window.pool.shutdown(wait=True)
            window._shutdown()
        try:
            root.destroy()
        except tk.TclError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
