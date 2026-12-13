import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

import build


def version():
    value = build.read_version(build.ROOT)
    project = (build.ROOT / "pyproject.toml").read_text(encoding="utf-8")
    if not re.search(rf'^version\s*=\s*"{re.escape(value)}"$', project, re.M):
        raise ValueError("Project version mismatch")
    return value


def names(value):
    stem = f"LanDrop-{value}-Windows-x64"
    return f"{stem}-Setup.exe", f"{stem}-Portable.zip"


def digest(stream):
    sha = hashlib.sha256()
    while chunk := stream.read(65536):
        sha.update(chunk)
    return sha.hexdigest()


def checksum(path):
    with path.open("rb") as stream:
        return digest(stream)


def sums(folder, value):
    lines = []
    for name in names(value):
        path = folder / name
        if path.is_symlink() or path.resolve().parent != folder or not path.stat().st_size:
            raise ValueError(f"Invalid file: {name}")
        sha = checksum(path)
        print(f"{name}  {path.stat().st_size} bytes  SHA-256 {sha}")
        lines.append(f"{sha}  {name}\n")
    return "".join(lines)


def verify_zip(folder, value):
    portable = folder / build.BUNDLE
    files = build.release_files(portable)
    expected = {file.relative_to(folder).as_posix(): file for file in files}
    with zipfile.ZipFile(folder / names(value)[1]) as bundle:
        if sorted(bundle.namelist()) != sorted(expected):
            raise ValueError("Unexpected, missing or duplicate ZIP entries")
        for name, file in expected.items():
            with bundle.open(name) as stream:
                if digest(stream) != checksum(file):
                    raise ValueError(f"ZIP content mismatch: {name}")
    print(f"ZIP matches {len(files)} validated files")
    return files


def installer_list(portable, files):
    lines = []
    for file in files:
        rel = file.relative_to(portable)
        if rel.as_posix() in {"LanDrop-CLI.exe", "README.txt"}:
            continue
        target = "{app}" if rel.parent == Path(".") else "{app}\\" + str(rel.parent)
        lines.append(f'Source: "{file}"; DestDir: "{target}"; Flags: ignoreversion\n')
    return "".join(lines)


def compiler_check(iscc):
    result = subprocess.run([iscc, "--version"], capture_output=True, text=True, check=True)
    if result.stdout.strip() != "7.1.1":
        raise RuntimeError("Expected Inno Setup 7.1.1")
    if not (iscc.parent / "Languages" / "ChineseSimplified.isl").is_file():
        raise FileNotFoundError("Missing ChineseSimplified.isl")
    print(f"Inno Setup 7.1.1: {iscc}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("check", "compile", "verify"))
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--iscc", type=Path)
    args = parser.parse_args()
    value = version()
    work, output = args.work_dir.resolve(), args.output_dir.resolve()
    setup, archive = names(value)
    manifest = output / "SHA256SUMS.txt"
    if args.operation == "verify":
        if manifest.read_text(encoding="utf-8") != sums(output, value):
            raise ValueError("Checksum manifest mismatch")
        verify_zip(output, value)
        return
    compiler_check(args.iscc)
    build.check_environment(work)
    for path in (manifest, output / setup):
        if os.path.lexists(path):
            raise FileExistsError(f"Refusing to replace {path}")
    if args.operation == "check":
        print(f"LanDrop {value}: {setup}, {archive}")
        return
    files = verify_zip(output, value)
    with tempfile.TemporaryDirectory(prefix="installer-", dir=work) as temp:
        payload = Path(temp) / "payload.iss"
        payload.write_text(installer_list(output / build.BUNDLE, files), encoding="utf-8-sig")
        with (work / f"{Path(temp).name}-payload.txt").open("x", encoding="utf-8") as log:
            log.write(payload.read_text(encoding="utf-8-sig"))
        subprocess.run([args.iscc, f"--output-dir={temp}", f"--define=AppVersion={value}",
                        f"--define=PayloadList={payload}", build.HERE / "LanDrop.iss"], check=True)
        (Path(temp) / setup).rename(output / setup)
    with manifest.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(sums(output, value))


if __name__ == "__main__":
    main()
