import os
from pathlib import Path

from PyInstaller.utils.win32 import versioninfo


here = Path(SPECPATH)
root = here.parents[1]
version = os.environ["LANDROP_BUILD_VERSION"]
numbers = tuple(int(n) for n in version.split(".")) + (0,)
icon = root / "landrop" / "assets" / "landrop.ico"


def executable(analysis, name, console):
    metadata = versioninfo.VSVersionInfo(
        ffi=versioninfo.FixedFileInfo(filevers=numbers, prodvers=numbers),
        kids=[
            versioninfo.StringFileInfo([versioninfo.StringTable("040904B0", [
                versioninfo.StringStruct("ProductName", "LanDrop"),
                versioninfo.StringStruct("FileDescription", name + (" Console" if console else " Desktop")),
                versioninfo.StringStruct("OriginalFilename", name + ".exe"),
                versioninfo.StringStruct("FileVersion", version),
                versioninfo.StringStruct("ProductVersion", version),
            ])]),
            versioninfo.VarFileInfo([versioninfo.VarStruct("Translation", [1033, 1200])]),
        ],
    )
    return EXE(
        PYZ(analysis.pure), analysis.scripts, [("X utf8", None, "OPTION")],
        exclude_binaries=True, name=name, console=console, icon=str(icon),
        upx=False, version=metadata,
    )


desktop = Analysis(
    [str(here / "desktop_launcher.py")],
    pathex=[str(root)],
    datas=[
        (str(root / "landrop" / "static" / name), "landrop/static")
        for name in ("index.html", "style.css", "app.js")
    ] + [(str(icon), "landrop/assets")],
)
cli = Analysis([str(here / "launcher.py")], pathex=[str(root)])
bundle = COLLECT(
    executable(desktop, "LanDrop", False), executable(cli, "LanDrop-CLI", True),
    desktop.binaries, desktop.datas, cli.binaries, cli.datas,
    name="LanDrop-Portable", upx=False,
)
