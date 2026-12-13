from pathlib import Path
import sys


def show_failure():
    message = "LanDrop 无法启动。请检查 _internal 目录和图形环境，或重新安装、完整解压程序。"
    try:
        from tkinter import messagebox
        messagebox.showerror("LanDrop", message)
    except Exception:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, message, "LanDrop", 0x10)


def launch() -> int:
    handle = None
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            kernel.CreateMutexW.restype = wintypes.HANDLE
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.CreateMutexW(None, False, r"Local\LanDrop.Desktop.Running.v1")
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
        from landrop.desktop import main
        return main(sys.argv[1:], portable_dir=Path(sys.executable).resolve().parent)
    except Exception:
        show_failure()
        return 1
    finally:
        if handle:
            kernel.CloseHandle(handle)


if __name__ == "__main__":
    raise SystemExit(launch())
