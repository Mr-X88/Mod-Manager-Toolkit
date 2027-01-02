"""Build the packages of Mod Manager Toolkit.

    python build.py source        program for Python, without tests and build files
    python build.py developer     complete project with tests, tools and worklists
    python build.py standalone    one .exe file that needs no Python
    python build.py all           all three

build.cmd and build.ps1 find a suitable Python and pass everything on to this file.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parent
REPOSITORY = "https://github.com/Mr-X88/Mod-Manager-Toolkit"
PACKAGES = ("source", "developer", "standalone")

# Only listed files enter a package. A forgotten private file therefore stays out.
SOURCE_FILES = (
    "CHANGELOG.md", "LICENSE", "Mod_Manager_Toolkit.pyw", "NOTICE.md", "README.md",
    "THIRD_PARTY_NOTICES.md", "UPSTREAM_REPOSITORY_URL.txt", "pyproject.toml",
)
SOURCE_FOLDERS = ("cleanup_rules", "languages", "src")
DEVELOPER_FILES = SOURCE_FILES + (
    ".gitattributes", ".gitignore", "BUILDING.md", "CONTRIBUTING.md", "FORKING.md",
    "build.cmd", "build.ps1", "build.py", "requirements-build.txt",
)
DEVELOPER_FOLDERS = SOURCE_FOLDERS + (".github", "docs", "localization", "scripts", "tests")
GENERATED_FOLDERS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
GENERATED_SUFFIXES = {".pyc", ".pyo", ".log", ".tmp"}

# Parts of Python that MMT never loads. Fewer parts also give a scanner less to misjudge.
UNUSED_MODULES = (
    "pip", "setuptools", "wheel", "ensurepip", "venv", "unittest", "doctest", "pydoc", "pdb",
    "lib2to3", "idlelib", "turtle", "turtledemo", "sqlite3", "curses", "test", "pytest",
)


def app_version(root: Path = ROOT) -> str:
    text = (root / "src/mo2_vortex_bridge/version.py").read_text(encoding="utf-8")
    match = re.search(r'(?m)^APP_VERSION\s*=\s*"([^"]+)"', text)
    if not match:
        raise RuntimeError("Could not read APP_VERSION from version.py")
    return match[1]


def _package_files(root: Path, files: tuple[str, ...], folders: tuple[str, ...]) -> dict[str, Path]:
    selected = {name: root / name for name in files}
    missing = [name for name in (*files, *folders) if not (root / name).exists()]
    if missing:
        raise RuntimeError("Missing in the project: " + ", ".join(missing))
    for folder in folders:
        for current, names, entries in os.walk(root / folder):
            names[:] = [name for name in names
                        if name not in GENERATED_FOLDERS and not name.endswith(".egg-info")]
            for entry in entries:
                path = Path(current) / entry
                if path.suffix.casefold() not in GENERATED_SUFFIXES:
                    selected[path.relative_to(root).as_posix()] = path
    for name, path in selected.items():
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"Not a normal file: {name}")
    return dict(sorted(selected.items()))


def _links_to_github(text: str, version: str, included: set[str]) -> str:
    """Point links of the README to GitHub if the package does not contain the file."""
    def replace(match: re.Match[str]) -> str:
        target = match[2]
        if re.match(r"[a-z]+:|#", target) or PurePosixPath(target.split("#")[0]).as_posix() in included:
            return match[0]
        kind = "raw" if target.startswith("docs/images/") else "blob"
        return f"{match[1]}{REPOSITORY}/{kind}/v{version}/{target}{match[3]}"
    return re.sub(r'(\]\(|src="|href=")([^)"\s]+)([)"])', replace, text)


def _checksum(path: Path) -> None:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    path.with_name(path.name + ".sha256").write_bytes(f"{digest}  {path.name}\n".encode("ascii"))


def build_zip(package: str, root: Path, output: Path) -> Path:
    """Write the Source or Developer package. The same files always give the same ZIP."""
    version = app_version(root)
    files = _package_files(root, *((SOURCE_FILES, SOURCE_FOLDERS) if package == "source"
                                   else (DEVELOPER_FILES, DEVELOPER_FOLDERS)))
    output.mkdir(parents=True, exist_ok=True)
    target = output / f"Mod_Manager_Toolkit_v{version}_{package.title()}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name, path in files.items():
            data = path.read_bytes()
            if name == "README.md":
                data = _links_to_github(data.decode("utf-8"), version, set(files)).encode("utf-8")
            info = zipfile.ZipInfo("Mod-Manager-Toolkit/" + name, (2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(info, data, compresslevel=9)
    _checksum(target)
    return target


def _version_resource(version: str) -> str:
    """The details that Windows shows under Properties. An .exe without them looks suspicious."""
    numbers = tuple([*map(int, re.findall(r"\d+", version)), 0, 0, 0, 0][:4])
    texts = {
        "CompanyName": "Mod Manager Toolkit contributors",
        "FileDescription": "Mod Manager Toolkit",
        "FileVersion": version,
        "InternalName": "Mod_Manager_Toolkit",
        "LegalCopyright": "GPL-3.0-or-later",
        "OriginalFilename": f"Mod_Manager_Toolkit_v{version}_Standalone.exe",
        "ProductName": "Mod Manager Toolkit",
        "ProductVersion": version,
        "Comments": REPOSITORY,
    }
    strings = ", ".join(f"StringStruct({key!r}, {value!r})" for key, value in texts.items())
    return (f"VSVersionInfo(ffi=FixedFileInfo(filevers={numbers}, prodvers={numbers}, mask=0x3f, flags=0x0, "
            "OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)), kids=["
            f"StringFileInfo([StringTable('040904B0', [{strings}])]), "
            "VarFileInfo([VarStruct('Translation', [1033, 1200])])])\n")


def _run(*command: object, **environment: str) -> None:
    subprocess.run([str(part) for part in command], cwd=ROOT, check=True, env={**os.environ, **environment})


def build_standalone(output: Path, *, compile_bootloader: bool = False) -> Path:
    """Pack the program into one .exe file and test it. Everything is installed into .build-venv only."""
    if os.name != "nt" or sys.version_info[:2] not in {(3, 12), (3, 13)} or struct.calcsize("P") != 8:
        raise RuntimeError("The Standalone App needs Windows and Python 3.12 or 3.13 (64-bit).")
    version = app_version()
    environment, work = ROOT / ".build-venv", ROOT / ".build-temp"
    shutil.rmtree(environment, ignore_errors=True)
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    _run(sys.executable, "-m", "venv", environment)
    python = environment / "Scripts" / "python.exe"
    _run(python, "-m", "pip", "install", "--disable-pip-version-check", "plyvel-next>=2.1.2")
    if compile_bootloader:
        # Many harmful programs contain the ready-made start program of PyInstaller, so scanners
        # know it. One that was compiled here is not on their lists. This needs a C compiler.
        _run(python, "-m", "pip", "install", "--disable-pip-version-check", "--no-cache-dir",
             "--no-binary", "PyInstaller", "-r", "requirements-build.txt", PYINSTALLER_COMPILE_BOOTLOADER="1")
    else:
        _run(python, "-m", "pip", "install", "--disable-pip-version-check", "-r", "requirements-build.txt")

    details = work / "version.txt"
    details.write_text(_version_resource(version), encoding="utf-8")
    name = f"Mod_Manager_Toolkit_v{version}_Standalone"
    texts = ("LICENSE", "NOTICE.md", "THIRD_PARTY_NOTICES.md")
    _run(python, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed", "--noupx",
         "--name", name, "--distpath", work / "out", "--workpath", work, "--specpath", work,
         "--version-file", details, "--icon", ROOT / "src/mo2_vortex_bridge/data/mmt.ico",
         "--paths", ROOT / "src", "--collect-submodules", "mo2_vortex_bridge",
         "--collect-data", "mo2_vortex_bridge", "--collect-all", "plyvel_next",
         "--copy-metadata", "plyvel-next",
         "--add-data", f"{ROOT / 'languages'}{os.pathsep}languages",
         *(part for text in texts for part in ("--add-data", f"{ROOT / text}{os.pathsep}licenses")),
         *(part for module in UNUSED_MODULES for part in ("--exclude-module", module)),
         ROOT / "Mod_Manager_Toolkit.pyw",
         PYTHONPATH=str(ROOT / "src"))  # --collect-... looks for the package before --paths is used
    built = work / "out" / f"{name}.exe"

    result = work / "self-test.json"
    test = subprocess.run([str(built), "--self-test", str(result)], timeout=300)
    print(result.read_text(encoding="utf-8") if result.is_file() else "The .exe wrote no test result.")
    if test.returncode:
        raise RuntimeError("The .exe did not pass its self-test.")
    output.mkdir(parents=True, exist_ok=True)
    target = output / built.name
    shutil.move(built, target)
    _checksum(target)
    shutil.rmtree(work, ignore_errors=True)
    return target


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("package", choices=(*PACKAGES, "all"))
    parser.add_argument("--output", type=Path, default=ROOT / "dist", help="target folder (default: dist)")
    parser.add_argument("--compile-bootloader", action="store_true",
                        help="standalone: compile the start program of the .exe here (needs Visual Studio Build Tools)")
    options = parser.parse_args(arguments)
    output = options.output.resolve()
    try:
        for package in PACKAGES if options.package == "all" else (options.package,):
            target = (build_standalone(output, compile_bootloader=options.compile_bootloader)
                      if package == "standalone" else build_zip(package, ROOT, output))
            print(f"{package}: {target} ({target.stat().st_size / 1048576:.1f} MB)", flush=True)
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(f"Build failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
