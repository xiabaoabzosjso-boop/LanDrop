from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
import os
import sys
import threading


WM_CLOSE = 0x0010
WM_CANCELMODE = 0x001F
WM_TIMER = 0x0113
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_TRAY = 0x8001
WM_REFRESH = 0x8002
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
TRAY_CLASS = "LanDrop.NotificationArea.v1"
MENU_KEYS = {"show": "H", "page": "P", "folder": "F", "copy": "C", "toggle": "T",
             "settings": "S", "exit": "X"}


def _bind(library, name, result, *args):
    function = getattr(library, name)
    function.argtypes = args
    function.restype = result
    return function


def configure_process():
    if sys.platform == "win32":
        _bind(c.WinDLL("user32"), "SetProcessDPIAware", w.BOOL)()
        _bind(c.WinDLL("shell32"), "SetCurrentProcessExplicitAppUserModelID",
              c.c_long, w.LPCWSTR)("LanDrop.Desktop")


class _FlashInfo(c.Structure):
    _fields_ = [("size", w.UINT), ("hwnd", w.HWND), ("flags", w.DWORD),
                ("count", w.UINT), ("timeout", w.DWORD)]


def foreground(hwnd, *, alert=False):
    if sys.platform == "win32":
        user = c.WinDLL("user32")
        activated = _bind(user, "SetForegroundWindow", w.BOOL, w.HWND)(hwnd)
        if not activated and alert:
            info = _FlashInfo(c.sizeof(_FlashInfo), hwnd, 2, 3, 0)
            _bind(user, "FlashWindowEx", w.BOOL, c.POINTER(_FlashInfo))(c.byref(info))


class _IconData(c.Structure):
    _fields_ = [
        ("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT),
        ("uCallbackMessage", w.UINT), ("hIcon", w.HICON), ("szTip", w.WCHAR * 128),
        ("dwState", w.DWORD), ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * 256),
        ("uVersion", w.UINT), ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD),
        ("guidItem", w.DWORD * 4), ("hBalloonIcon", w.HICON),
    ]


class _WindowClass(c.Structure):
    _fields_ = [
        ("style", w.UINT), ("lpfnWndProc", c.c_void_p), ("cbClsExtra", c.c_int),
        ("cbWndExtra", c.c_int), ("hInstance", w.HINSTANCE), ("hIcon", w.HICON),
        ("hCursor", w.HANDLE), ("hbrBackground", w.HBRUSH), ("lpszMenuName", w.LPCWSTR),
        ("lpszClassName", w.LPCWSTR),
    ]


class _NativeTray:
    def __init__(self):
        user = c.WinDLL("user32", use_last_error=True)
        shell = c.WinDLL("shell32", use_last_error=True)
        kernel = c.WinDLL("kernel32", use_last_error=True)
        self.instance = _bind(kernel, "GetModuleHandleW", w.HMODULE, w.LPCWSTR)(None)
        self.register = _bind(user, "RegisterClassW", w.ATOM, c.POINTER(_WindowClass))
        self.unregister = _bind(user, "UnregisterClassW", w.BOOL, w.LPCWSTR, w.HINSTANCE)
        self.create = _bind(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR,
                            w.DWORD, c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU,
                            w.HINSTANCE, c.c_void_p)
        self.destroy = _bind(user, "DestroyWindow", w.BOOL, w.HWND)
        self.load_icon = _bind(user, "LoadImageW", w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT,
                               c.c_int, c.c_int, w.UINT)
        self.icon_size = _bind(user, "GetSystemMetrics", c.c_int, c.c_int)(49)
        self.free_icon = _bind(user, "DestroyIcon", w.BOOL, w.HICON)
        self.shell_notify = _bind(shell, "Shell_NotifyIconW", w.BOOL, w.DWORD, c.POINTER(_IconData))
        self.taskbar = _bind(user, "RegisterWindowMessageW", w.UINT, w.LPCWSTR)("TaskbarCreated")
        self.default = _bind(user, "DefWindowProcW", c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.send = _bind(user, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.quit = _bind(user, "PostQuitMessage", None, c.c_int)
        self.get = _bind(user, "GetMessageW", c.c_int, w.LPMSG, w.HWND, w.UINT, w.UINT)
        self.translate = _bind(user, "TranslateMessage", w.BOOL, w.LPMSG)
        self.dispatch = _bind(user, "DispatchMessageW", c.c_ssize_t, w.LPMSG)
        self.timer = _bind(user, "SetTimer", c.c_size_t, w.HWND, c.c_size_t, w.UINT, c.c_void_p)
        self.kill_timer = _bind(user, "KillTimer", w.BOOL, w.HWND, c.c_size_t)
        self.new_menu = _bind(user, "CreatePopupMenu", w.HMENU)
        self.append = _bind(user, "AppendMenuW", w.BOOL, w.HMENU, w.UINT, c.c_size_t, w.LPCWSTR)
        self.track = _bind(user, "TrackPopupMenu", w.BOOL, w.HMENU, w.UINT, c.c_int, c.c_int,
                           c.c_int, w.HWND, c.POINTER(w.RECT))
        self.free_menu = _bind(user, "DestroyMenu", w.BOOL, w.HMENU)
        self.cursor = _bind(user, "GetCursorPos", w.BOOL, c.POINTER(w.POINT))
        self.hwnd = self.icon = self.atom = self.callback = None

    def open(self, icon, callback):
        proc = c.WINFUNCTYPE(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.callback = proc(callback)
        cls = _WindowClass(lpfnWndProc=c.cast(self.callback, c.c_void_p), hInstance=self.instance,
                           lpszClassName=TRAY_CLASS)
        self.atom = self.register(c.byref(cls))
        if not self.atom or not self.taskbar:
            raise c.WinError(c.get_last_error())
        self.hwnd = self.create(0, TRAY_CLASS, "LanDrop Tray", 0, 0, 0, 0, 0, None, None, self.instance, None)
        if not self.hwnd:
            raise c.WinError(c.get_last_error())
        self.icon = self.load_icon(None, os.fspath(icon), 1, self.icon_size, self.icon_size, 0x10)
        if not self.icon:
            raise c.WinError(c.get_last_error())

    def notify(self, operation, tip):
        data = _IconData(cbSize=c.sizeof(_IconData), hWnd=self.hwnd, uID=1, uFlags=7,
                         uCallbackMessage=WM_TRAY, hIcon=self.icon, szTip=tip[:127])
        return bool(self.shell_notify(operation, c.byref(data)))

    def post(self, message):
        if self.hwnd:
            return self.send(self.hwnd, message, 0, 0)
        return False

    def menu(self, entries):
        handle = self.new_menu()
        if not handle:
            raise c.WinError(c.get_last_error())
        try:
            for number, (action, caption, enabled) in enumerate(entries, 1):
                if not self.append(handle, 0 if enabled else 1, number, f"{caption} (&{MENU_KEYS[action]})"):
                    raise c.WinError(c.get_last_error())
            point = w.POINT()
            if not self.cursor(c.byref(point)):
                raise c.WinError(c.get_last_error())
            foreground(self.hwnd)
            selected = self.track(handle, 0x0102, point.x, point.y, 0, self.hwnd, None)
            self.post(0)
            if 0 < selected <= len(entries) and entries[selected - 1][2]:
                return entries[selected - 1][0]
        finally:
            self.free_menu(handle)

    def pump(self):
        msg = w.MSG()
        while True:
            result = self.get(c.byref(msg), None, 0, 0)
            if result == -1:
                raise c.WinError(c.get_last_error())
            if not result:
                return
            self.translate(c.byref(msg))
            self.dispatch(c.byref(msg))

    def close(self):
        if self.hwnd:
            self.kill_timer(self.hwnd, 1)
            if self.icon:
                self.notify(NIM_DELETE, "")
            self.destroy(self.hwnd)
            self.hwnd = None
        if self.icon:
            self.free_icon(self.icon)
            self.icon = None
        if self.atom:
            self.unregister(TRAY_CLASS, self.instance)
            self.atom = None
        self.callback = None


class WindowsTray:
    def __init__(self, icon, actions, api=None):
        self.icon = icon
        self.actions = actions
        self.api = api
        self.ready = threading.Event()
        self.stopping = threading.Event()
        self.status = ("LanDrop", False, True)
        self.thread = None
        self.retries = 0

    def start(self):
        if self.thread is not None or (self.api is None and sys.platform != "win32"):
            return
        self.thread = threading.Thread(target=self._run, name="LanDrop-Tray")
        try:
            self.thread.start()
        except RuntimeError:
            self.thread = None
            self.actions.put("unavailable")

    def _run(self):
        try:
            if self.api is None:
                self.api = _NativeTray()
            self.api.open(self.icon, self._window_proc)
            if self.stopping.is_set() or not self._publish(NIM_ADD):
                return
            if not self.stopping.is_set():
                self.api.pump()
        except Exception:
            self.ready.clear()
        finally:
            self.ready.clear()
            if self.api:
                self.api.close()
            if not self.stopping.is_set():
                self.actions.put("unavailable")

    def _publish(self, operation):
        tip = self.status[0]
        success = self.api.notify(operation, tip)
        if not success:
            success = self.api.notify(NIM_ADD if operation == NIM_MODIFY else NIM_MODIFY, tip)
        if success:
            self.retries = 0
            self.ready.set()
        else:
            self.ready.clear()
        return success

    def _menu(self):
        _, running, busy = self.status
        return [
            ("show", "显示主窗口", True),
            ("page", "打开传输页面", running and not busy),
            ("folder", "打开共享目录", not busy),
            ("copy", "复制连接地址", running and not busy),
            ("toggle", "停止服务" if running else "启动服务", not busy),
            ("settings", "设置", not busy),
            ("exit", "退出 LanDrop", True),
        ]

    def _window_proc(self, hwnd, message, wp, lp):
        try:
            if message == WM_CLOSE:
                self.api.quit(0)
            elif message == WM_TRAY:
                if lp == WM_LBUTTONDBLCLK:
                    self.actions.put("show")
                elif lp == WM_RBUTTONUP:
                    action = self.api.menu(self._menu())
                    if action:
                        self.actions.put(action)
            elif message in (self.api.taskbar, WM_REFRESH, WM_TIMER):
                if message == WM_TIMER:
                    self.api.kill_timer(hwnd, 1)
                if not self._publish(NIM_MODIFY if message == WM_REFRESH else NIM_ADD):
                    self.retries += 1
                    if self.retries > 5 or not self.api.timer(hwnd, 1, 1000, None):
                        self.actions.put("unavailable")
            else:
                return self.api.default(hwnd, message, wp, lp)
        except Exception:
            self.ready.clear()
            self.actions.put("unavailable")
        return 0

    def update(self, label, running, busy):
        status = ("LanDrop · " + label, running, busy)
        if status != self.status:
            self.status = status
            if self.ready.is_set() and not self.api.post(WM_REFRESH):
                self.ready.clear()
                self.actions.put("unavailable")

    def stop(self):
        self.stopping.set()
        self.ready.clear()
        if self.api is not None:
            self.api.post(WM_CANCELMODE)
            self.api.post(WM_CLOSE)
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join()
            self.thread = None
