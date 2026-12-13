from __future__ import annotations

import sys


class _Events:
    def __init__(self):
        import ctypes as c
        from ctypes import wintypes as w

        kernel = c.WinDLL("kernel32", use_last_error=True)
        self.create_event = kernel.CreateEventW
        self.create_event.argtypes = [c.c_void_p, w.BOOL, w.BOOL, w.LPCWSTR]
        self.create_event.restype = w.HANDLE
        self.set_event = kernel.SetEvent
        self.set_event.argtypes = [w.HANDLE]
        self.set_event.restype = w.BOOL
        self.wait = kernel.WaitForSingleObject
        self.wait.argtypes = [w.HANDLE, w.DWORD]
        self.wait.restype = w.DWORD
        self.close = kernel.CloseHandle
        self.close.argtypes = [w.HANDLE]
        self.close.restype = w.BOOL

    def create(self, name):
        import ctypes as c
        c.set_last_error(0)
        handle = self.create_event(None, False, False, name)
        error = c.get_last_error()
        if not handle:
            raise c.WinError(error)
        return handle, error == 183

    def signal(self, handle):
        import ctypes as c
        from ctypes import wintypes as w
        from .windows_tray import TRAY_CLASS

        user = c.WinDLL("user32")
        find = user.FindWindowW
        find.argtypes = [w.LPCWSTR, w.LPCWSTR]
        find.restype = w.HWND
        owner = user.GetWindowThreadProcessId
        owner.argtypes = [w.HWND, c.POINTER(w.DWORD)]
        owner.restype = w.DWORD
        allow = user.AllowSetForegroundWindow
        allow.argtypes = [w.DWORD]
        allow.restype = w.BOOL
        hwnd = find(TRAY_CLASS, "LanDrop Tray")
        pid = w.DWORD()
        if hwnd and owner(hwnd, c.byref(pid)) and pid.value:
            allow(pid.value)
        return self.set_event(handle)


class SingleInstance:
    def __init__(self, name=r"Local\LanDrop.Desktop.Activate.v1", api=None):
        self.name = name
        self.api = api
        self.handle = None

    def acquire(self) -> bool:
        if self.api is None:
            if sys.platform != "win32":
                return True
            self.api = _Events()
        if self.handle is not None:
            return True
        handle, exists = self.api.create(self.name)
        if not exists:
            self.handle = handle
            return True
        try:
            if not self.api.signal(handle):
                raise OSError("无法通知已运行的 LanDrop。")
        finally:
            self.api.close(handle)
        return False

    def requested(self) -> bool:
        return self.handle is not None and self.api.wait(self.handle, 0) == 0

    def close(self):
        if self.handle is not None:
            self.api.close(self.handle)
            self.handle = None
