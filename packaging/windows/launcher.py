import sys
from pathlib import Path

from landrop.__main__ import main


def launch() -> int:
    args = sys.argv[1:]
    try:
        code = main(args, portable_dir=Path(sys.executable).resolve().parent)
    except SystemExit as exc:
        code = exc.code
    if code and not args and sys.stdin.isatty():
        try:
            input("Press Enter to close LanDrop...")
        except (EOFError, KeyboardInterrupt):
            pass
    return code


if __name__ == "__main__":
    raise SystemExit(launch())
