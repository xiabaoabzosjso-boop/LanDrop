import argparse
import filecmp
import importlib.metadata as metadata
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import zipfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BUNDLE = "LanDrop-Portable"
STATIC = ("index.html", "style.css", "app.js")
ICON = "landrop/assets/landrop.ico"
TK_RESOURCES = re.compile(
    r"_internal/(?:"
    r"_tcl_data/(?:tzdata/[\w+/-]+|encoding/[\w-]+\.enc|(?:http1\.0|opt0\.4)/\w+\.tcl)|"
    r"_tk_data/(?:ttk/\w+\.tcl|images/(?:README|[\w-]+\.(?:gif|eps)))|"
    r"_(?:tcl|tk)_data/(?:tclIndex|license\.terms|[\w-]+\.tcl|msgs/[\w-]+\.msg)|"
    r"tcl\d+/\d+\.\d+/(?:platform/)?[\w.-]+\.tm)"
)


def read_version(root: Path) -> str:
    source = (root / "landrop" / "__init__.py").read_text(encoding="utf-8")
    version = re.search(r"""^__version__\s*=\s*["'](\d+\.\d+\.\d+)["']\s*$""", source, re.M)
    if not version:
        raise ValueError("Expected a numeric major.minor.patch version in landrop/__init__.py")
    return version[1]


def locations() -> tuple[Path, Path, str, str]:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    if not args.work_dir.is_absolute() or not args.output_dir.is_absolute():
        parser.error("WorkDir and OutputDir must be absolute paths")
    work, output = args.work_dir.resolve(), args.output_dir.resolve()
    if work == output:
        parser.error("Use separate WorkDir and OutputDir paths")
    for folder in (work, output):
        if folder == ROOT or folder == folder.parent or folder.is_relative_to(work / ".venv"):
            parser.error(f"Unsafe build path: {folder}")
        if any(part.lower() in {".git", "landrop_shared"} for part in folder.parts):
            parser.error(f"Protected path: {folder}")
        if any(folder.is_relative_to(ROOT / name) for name in ("landrop", "tests", "scripts", "packaging")):
            parser.error(f"Source directory: {folder}")
    version = read_version(ROOT)
    return work, output, version, f"LanDrop-{version}-Windows-x64-Portable.zip"


def check_environment(work: Path) -> None:
    if sys.version_info < (3, 10) or sysconfig.get_platform() != "win-amd64" or platform.machine().upper() != "AMD64":
        raise RuntimeError("Building requires Windows x64 and x64 Python 3.10+")
    venv = Path(sys.prefix).resolve()
    if sys.prefix == sys.base_prefix:
        raise RuntimeError(f"Use an isolated build environment such as {work / '.venv'}")
    config = (venv / "pyvenv.cfg").read_text(encoding="utf-8")
    if not re.search(r"(?im)^include-system-site-packages\s*=\s*false\s*$", config):
        raise RuntimeError("The build environment must exclude global site-packages")
    print(f"Python {platform.python_version()} ({sysconfig.get_platform()}): {sys.executable}")
    try:
        import tkinter
    except ImportError as exc:
        raise RuntimeError("Use a Windows Python installation with Tcl/Tk support") from exc
    print(f"Tcl/Tk: {tkinter.TclVersion}/{tkinter.TkVersion}")
    for pin in (HERE / "requirements-build.txt").read_text(encoding="utf-8").splitlines():
        name, required = pin.split("==")
        package = metadata.distribution(name)
        if package.version != required or not Path(package.locate_file("")).resolve().is_relative_to(venv):
            raise RuntimeError(f"Install {pin} in {venv}")
        print(pin)


def add_notices(folder: Path, version: str) -> None:
    licenses = folder / "_internal" / "licenses"
    licenses.mkdir()
    shutil.copyfile(ROOT / "LICENSE", folder / "LICENSE")
    shutil.copyfile(Path(sys.base_prefix) / "LICENSE.txt", licenses / "Python.txt")
    package = metadata.distribution("PyInstaller")
    notice = next(path for path in package.files if path.name == "COPYING.txt")
    shutil.copyfile(package.locate_file(notice), licenses / "PyInstaller.txt")
    readme = (HERE / "README.txt").read_text(encoding="utf-8")
    readme = readme.replace("@VERSION@", version).replace("@PYTHON@", platform.python_version())
    readme = readme.replace("@PYINSTALLER@", package.version)
    (folder / "README.txt").write_text(readme, encoding="utf-8")


def release_files(folder: Path) -> list[Path]:
    if folder.is_symlink() or folder.resolve() != folder:
        raise ValueError(f"Unexpected release directory link: {folder}")
    required = {
        "LICENSE", "README.txt", "LanDrop.exe", "LanDrop-CLI.exe", "_internal/base_library.zip",
        f"_internal/{ICON}", "_internal/_tkinter.pyd", "_internal/_tcl_data/init.tcl",
        "_internal/_tk_data/tk.tcl", "_internal/_tk_data/ttk/ttk.tcl", "_internal/_tk_data/license.terms",
        "_internal/licenses/Python.txt", "_internal/licenses/PyInstaller.txt",
        *(f"_internal/landrop/static/{name}" for name in STATIC),
    }
    directories = {"_internal", "_internal/licenses", "_internal/landrop", "_internal/landrop/static",
                   "_internal/landrop/assets"}
    files = []
    for path in sorted(folder.rglob("*")):
        if path.is_symlink() or not path.resolve().is_relative_to(folder):
            raise ValueError(f"Unexpected link: {path}")
        rel = path.relative_to(folder).as_posix()
        if path.is_dir():
            if rel not in directories and not re.fullmatch(
                r"_internal/(?:_tcl_data(?:/tzdata(?:/[\w+-]+)*|/encoding|/msgs|/http1\.0|/opt0\.4)?"
                r"|_tk_data(?:/ttk|/images|/msgs)?|tcl\d+(?:/\d+\.\d+(?:/platform)?)?)", rel
            ):
                raise ValueError(f"Unexpected release directory: {rel}")
            continue
        if rel in required:
            required.remove(rel)
        elif not TK_RESOURCES.fullmatch(rel) and not re.fullmatch(r"_internal/[\w.-]+\.(dll|pyd)", rel, re.I):
            raise ValueError(f"Unexpected release file: {rel}")
        files.append(path)
    if required:
        raise ValueError(f"Missing release files: {sorted(required)}")
    if not any(re.fullmatch(r"python3\d+t?\.dll", file.name, re.I) for file in files):
        raise ValueError("Missing embedded Python runtime")
    for library in ("tcl", "tk"):
        if not any(re.fullmatch(library + r"\d+t?\.dll", file.name, re.I) for file in files):
            raise ValueError(f"Missing {library} runtime")
    if not filecmp.cmp(folder / "_internal" / ICON, ROOT / ICON, shallow=False):
        raise ValueError("Stale desktop icon")
    for name in STATIC:
        bundled = folder / "_internal" / "landrop" / "static" / name
        if not filecmp.cmp(bundled, ROOT / "landrop" / "static" / name, shallow=False):
            raise ValueError(f"Stale static file: {name}")
    return files


def build() -> None:
    work, output, version, archive = locations()
    check_environment(work)
    destination = output / BUNDLE
    zip_path = output / archive
    for target in (destination, zip_path):
        if os.path.lexists(target):
            raise FileExistsError(f"Refusing to replace {target}. Select a new OutputDir.")
    stage = Path(tempfile.mkdtemp(prefix="build-", dir=work))
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("LANDROP_", "PYTHON"))}
    env.update(LANDROP_BUILD_VERSION=version, PYINSTALLER_CONFIG_DIR=str(work / "cache"),
               TEMP=str(stage), TMP=str(stage), TMPDIR=str(stage), PYTHONDONTWRITEBYTECODE="1")
    print(f"Building LanDrop {version} in {stage}", flush=True)
    subprocess.run([
        sys.executable, "-I", "-B", "-m", "PyInstaller", "--log-level", "WARN",
        "--workpath", str(stage / "work"), "--distpath", str(stage / "dist"),
        str(HERE / "LanDrop.spec"),
    ], cwd=ROOT, env=env, check=True)
    folder = stage / "dist" / BUNDLE
    add_notices(folder, version)
    files = release_files(folder)
    output.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        sys.executable, "-B", "-X", "utf8", str(HERE / "verify.py"), "--folder-only",
        "--work-dir", str(work), "--output-dir", str(folder.parent),
    ], cwd=ROOT, env=env, check=True)
    files = release_files(folder)
    with zipfile.ZipFile(zip_path, "x", compression=zipfile.ZIP_DEFLATED) as bundle:
        for file in files:
            bundle.write(file, file.relative_to(folder.parent).as_posix())
    shutil.copytree(folder, destination)
    for exe in (destination / "LanDrop.exe", destination / "LanDrop-CLI.exe"):
        print(f"EXE: {exe} ({exe.stat().st_size:,} bytes)")
    print(f"Directory: {destination} ({len(files)} files, {sum(f.stat().st_size for f in files):,} bytes)")
    print(f"ZIP: {zip_path} ({zip_path.stat().st_size:,} bytes)")


if __name__ == "__main__":
    try:
        build()
    except (OSError, RuntimeError, ValueError, metadata.PackageNotFoundError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Build failed: {exc}")
