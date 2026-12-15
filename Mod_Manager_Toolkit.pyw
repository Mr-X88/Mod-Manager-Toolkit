"""Windows GUI entry point and standalone source/build bootstraps.

Normal use starts the Mod Manager Toolkit GUI. --package-source creates a
source-only ZIP from one pinned GitHub main commit. --build-bootstrap starts
the portable Windows application build.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import sys
from pathlib import Path


def _show_bootstrap_message(kind: str, title: str, message: str) -> None:
    """Show a Tk message box, with a native Windows fallback."""
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        try:
            if kind == "error":
                messagebox.showerror(title, message, parent=root)
            elif kind == "warning":
                messagebox.showwarning(title, message, parent=root)
            else:
                messagebox.showinfo(title, message, parent=root)
        finally:
            root.destroy()
    except Exception:
        try:
            import ctypes

            flags = 0x10 if kind == "error" else (0x30 if kind == "warning" else 0x40)
            ctypes.windll.user32.MessageBoxW(None, message, title, flags)
        except Exception:
            pass


def _python_executable_path(value: str | Path) -> Path | None:
    """Normalise an installation path to its console python.exe."""
    try:
        candidate = Path(value).expanduser()
        if candidate.is_dir():
            candidate = candidate / "python.exe"
        elif candidate.name.casefold() == "pythonw.exe":
            candidate = candidate.with_name("python.exe")
        if candidate.is_file() and candidate.name.casefold() == "python.exe":
            return candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def _candidate_python_paths() -> list[Path]:
    """Collect Python executables from the registry, PATH, and common folders."""
    import os
    import re
    import shutil
    import subprocess

    candidates: dict[str, Path] = {}

    def add(value: str | Path | None) -> None:
        if not value:
            return
        path = _python_executable_path(value)
        if path is not None:
            candidates[str(path).casefold()] = path

    add(sys.executable)
    add(shutil.which("python.exe"))

    # Official python.org installations register their executable or InstallPath.
    try:
        import winreg

        registry_roots = (
            (winreg.HKEY_CURRENT_USER, r"Software\Python\PythonCore"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\Python\PythonCore"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Python\PythonCore"),
        )
        for hive, registry_path in registry_roots:
            try:
                with winreg.OpenKey(hive, registry_path) as root_key:
                    index = 0
                    while True:
                        try:
                            version_key = winreg.EnumKey(root_key, index)
                        except OSError:
                            break
                        index += 1
                        install_path = registry_path + "\\" + version_key + r"\InstallPath"
                        try:
                            with winreg.OpenKey(hive, install_path) as install_key:
                                try:
                                    executable, _ = winreg.QueryValueEx(install_key, "ExecutablePath")
                                    add(executable)
                                except OSError:
                                    pass
                                try:
                                    directory, _ = winreg.QueryValueEx(install_key, "")
                                    add(Path(directory) / "python.exe")
                                except OSError:
                                    pass
                        except OSError:
                            continue
            except OSError:
                continue
    except ImportError:
        pass

    # Cover standard per-user and machine-wide installation locations.
    roots = []
    local_app_data = os.environ.get("LOCALAPPDATA")
    program_files = os.environ.get("ProgramFiles")
    program_files_x86 = os.environ.get("ProgramFiles(x86)")
    if local_app_data:
        roots.append(Path(local_app_data) / "Programs" / "Python")
    if program_files:
        roots.append(Path(program_files))
    if program_files_x86:
        roots.append(Path(program_files_x86))

    for root in roots:
        try:
            if not root.is_dir():
                continue
            for directory in root.glob("Python*"):
                add(directory / "python.exe")
        except OSError:
            continue

    # The Python Launcher is optional. When present, it can reveal installations
    # that are registered in a non-standard location.
    launcher = shutil.which("py.exe")
    if launcher:
        try:
            result = subprocess.run(
                [launcher, "-0p"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    match = re.search(r"([A-Za-z]:\\.*?python(?:\.exe)?)\s*$", line, re.IGNORECASE)
                    if match:
                        add(match.group(1))
        except (OSError, subprocess.SubprocessError):
            pass

    return list(candidates.values())


def _probe_python(executable: Path) -> dict[str, object] | None:
    """Return version and architecture for a real interpreter."""
    import json
    import subprocess

    probe = (
        "import json,struct,sys; "
        "print(json.dumps({'version':'%d.%d.%d' % sys.version_info[:3],"
        "'minor':'%d.%d' % sys.version_info[:2],"
        "'bits':struct.calcsize('P')*8,'executable':sys.executable}))"
    )
    try:
        result = subprocess.run(
            [str(executable), "-c", probe],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        if result.returncode != 0:
            return None
        for line in reversed(result.stdout.splitlines()):
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if data.get("minor") in ("3.12", "3.13") and data.get("bits") == 64:
                return data
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _find_build_pythons() -> list[dict[str, object]]:
    """Find supported 64-bit Python installations for PyInstaller builds."""
    found: dict[str, dict[str, object]] = {}
    for executable in _candidate_python_paths():
        info = _probe_python(executable)
        if not info:
            continue
        actual_path = Path(str(info["executable"])).resolve()
        found[str(actual_path).casefold()] = {
            "path": actual_path,
            "version": str(info["version"]),
            "minor": str(info["minor"]),
            "bits": int(info["bits"]),
        }
    # Prefer 3.13, but let the user choose any detected supported installation.
    return sorted(
        found.values(),
        key=lambda item: (0 if item["minor"] == "3.13" else 1, str(item["path"]).casefold()),
    )


def _choose_build_python(options: list[dict[str, object]]) -> dict[str, object] | None:
    """Display a small interpreter picker and return the selected installation."""
    import tkinter as tk
    from tkinter import ttk

    selected: dict[str, object] | None = None
    root = tk.Tk()
    root.title("Mod Manager Toolkit - Python Selection")
    root.geometry("780x300")
    root.minsize(650, 260)
    root.resizable(True, True)

    frame = ttk.Frame(root, padding=14)
    frame.pack(fill="both", expand=True)
    ttk.Label(
        frame,
        text="Which Python installation should be used for the build?",
        font=("Segoe UI", 10, "bold"),
    ).pack(anchor="w", pady=(0, 8))
    ttk.Label(
        frame,
        text="Python 3.12 and 3.13 (64-bit) installations are detected. The Python Launcher (py.exe) is not required.",
    ).pack(anchor="w", pady=(0, 10))

    columns = ("version", "architecture", "path")
    table = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse", height=6)
    table.heading("version", text="Python version")
    table.heading("architecture", text="Architektur")
    table.heading("path", text="Installation path")
    table.column("version", width=120, stretch=False)
    table.column("architecture", width=100, stretch=False)
    table.column("path", width=490, stretch=True)
    scrollbar = ttk.Scrollbar(frame, orient="vertical", command=table.yview)
    table.configure(yscrollcommand=scrollbar.set)
    table.pack(side="left", fill="both", expand=True)
    scrollbar.pack(side="right", fill="y")

    entries: dict[str, dict[str, object]] = {}
    for index, option in enumerate(options):
        item_id = "python-" + str(index)
        table.insert(
            "",
            "end",
            iid=item_id,
            values=(option["version"], "64-bit", str(option["path"])),
        )
        entries[item_id] = option
    if options:
        first_id = "python-0"
        table.selection_set(first_id)
        table.focus(first_id)

    buttons = ttk.Frame(frame)
    buttons.pack(fill="x", pady=(12, 0))

    def accept() -> None:
        nonlocal selected
        selection = table.selection()
        if selection and selection[0] in entries:
            selected = entries[selection[0]]
            root.destroy()

    def cancel() -> None:
        root.destroy()

    ttk.Button(buttons, text="Use selected Python", command=accept).pack(side="right")
    ttk.Button(buttons, text="Cancel", command=cancel).pack(side="right", padx=(0, 8))
    table.bind("<Double-1>", lambda _event: accept())
    root.protocol("WM_DELETE_WINDOW", cancel)
    root.mainloop()
    return selected


def _powershell_quote(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _run_build_bootstrap() -> int:
    """Download current source and open its build script with the selected Python."""
    import os
    import shutil
    import subprocess
    import tempfile
    import urllib.request
    import zipfile

    if os.name != "nt":
        _show_bootstrap_message("error", "Windows required", "The Windows build can only be started on Windows.")
        return 2

    try:
        options = _find_build_pythons()
    except Exception as exc:
        _show_bootstrap_message("error", "Python detection failed", str(exc))
        return 2

    if not options:
        _show_bootstrap_message(
            "error",
            "No supported Python installation found",
            "Python 3.12 or 3.13 (64-bit) was not found.\n\n"
            "Install one of these versions from python.org and run the bootstrap again.",
        )
        return 2

    try:
        selected = _choose_build_python(options)
    except Exception as exc:
        _show_bootstrap_message("error", "Python selection failed", str(exc))
        return 2
    if selected is None:
        return 1

    work_root = Path(tempfile.mkdtemp(prefix="Mod-Manager-Toolkit-build-"))
    source_zip = work_root / "latest-main-source.zip"
    extract_root = work_root / "source"
    extract_root.mkdir(parents=True, exist_ok=True)

    try:
        request = urllib.request.Request(
            "https://codeload.github.com/Mr-X88/Mod-Manager-Toolkit/zip/refs/heads/main",
            headers={"User-Agent": "Mod-Manager-Toolkit-build-bootstrap"},
        )
        with urllib.request.urlopen(request, timeout=60) as response, source_zip.open("wb") as target:
            shutil.copyfileobj(response, target)
        if not source_zip.is_file() or source_zip.stat().st_size < 1000:
            raise RuntimeError("The GitHub source archive was not downloaded correctly.")

        extraction_root = extract_root.resolve()
        with zipfile.ZipFile(source_zip, "r") as archive:
            for member in archive.infolist():
                destination = (extract_root / member.filename).resolve()
                try:
                    destination.relative_to(extraction_root)
                except ValueError as exc:
                    raise RuntimeError("The source archive contains an invalid file path.") from exc
            archive.extractall(extract_root)

        project_root = None
        for directory in extract_root.iterdir():
            if directory.is_dir() and (directory / "pyproject.toml").is_file() and (directory / "build_windows.ps1").is_file():
                project_root = directory
                break
        if project_root is None:
            raise RuntimeError("The downloaded source does not contain pyproject.toml and build_windows.ps1.")

        powershell = shutil.which("powershell.exe")
        if not powershell:
            system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
            fallback = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            if fallback.is_file():
                powershell = str(fallback)
        if not powershell:
            raise RuntimeError("Windows PowerShell was not found.")

        build_script = project_root / "build_windows.ps1"
        python_exe = str(selected["path"])
        work_path = str(work_root)
        command = (
            "$ErrorActionPreference = 'Stop'; "
            "$BuildSucceeded = $false; "
            "try { "
            f"& {_powershell_quote(build_script)} -PythonExe {_powershell_quote(python_exe)}; "
            "$BuildSucceeded = $true "
            "} catch { "
            "Write-Host ''; "
            "Write-Host ('BUILD FAILED: ' + $_.Exception.Message) -ForegroundColor Red "
            "}; "
            "if ($BuildSucceeded) { "
            "Set-Location -LiteralPath $env:TEMP; "
            f"Remove-Item -LiteralPath {_powershell_quote(work_path)} -Recurse -Force -ErrorAction SilentlyContinue; "
            "Write-Host 'Temporary source files removed.' -ForegroundColor Green "
            "} else { "
            f"Write-Host ('Temporary source retained at: ' + {_powershell_quote(work_path)}) -ForegroundColor Yellow "
            "}; "
            "Write-Host ''; "
            "Read-Host 'Build window: press Enter to close'"
        )

        subprocess.Popen(
            [
                powershell,
                "-NoLogo",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                command,
            ],
            cwd=str(project_root),
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            close_fds=True,
        )
    except Exception as exc:
        _show_bootstrap_message(
            "error",
            "Could not start the build",
            f"{exc}\n\nTemporary files retained for troubleshooting:\n{work_root}",
        )
        return 2

    _show_bootstrap_message(
        "info",
        "Build started",
        "The build is running in a new PowerShell window.\n\n"
        f"Ausgewählte Python version: {selected['version']} (64 Bit)\n"
        f"Python path: {selected['path']}\n\n"
        "At the end, PowerShell displays the application folder and ZIP archive locations.",
    )
    return 0



SOURCE_PACKAGE_ROOT_FILES = frozenset({
    ".gitattributes", ".gitignore", "BUILDING.md", "CONTRIBUTING.md",
    "FORKING.md", "LICENSE", "Mod_Manager_Toolkit.pyw", "NOTICE.md",
    "README.md", "THIRD_PARTY_NOTICES.md", "UPSTREAM_REPOSITORY_URL.txt",
    "build_latest.ps1", "build_windows.ps1", "pyproject.toml",
    "requirements-build.txt",
})
SOURCE_PACKAGE_PREFIXES = (
    ".github/workflows/", "cleanup_rules/", "docs/", "languages/", "src/", "tests/",
)
SOURCE_PACKAGE_EXCLUDED_PATHS = frozenset({
    "README.de.md", "BUILDING_SIMPLE_DE.md", "docs/POLICY_COMPLIANCE.de.md",
})
SOURCE_PACKAGE_REQUIRED_PATHS = frozenset({
    "BUILDING.md", "LICENSE", "Mod_Manager_Toolkit.pyw", "NOTICE.md",
    "README.md", "build_windows.ps1", "pyproject.toml",
    "src/mo2_vortex_bridge/gui.py", "src/mo2_vortex_bridge/version.py",
    "languages/en.json", "languages/de.json",
    "cleanup_rules/gamefolder_protection.txt", "docs/FEATURES.md",
    "docs/POLICY_COMPLIANCE.md", "tests/test_localization.py",
    "tests/test_source_package_bootstrap.py", "tests/verify_pinned_source_archive.py",
    ".github/workflows/build-windows.yml",
})


def _source_package_relative_path(archive_member: str, archive_root: str) -> str | None:
    from pathlib import PurePosixPath
    normalized = str(archive_member).replace("\\", "/")
    if "//" in normalized:
        return None
    member = PurePosixPath(normalized)
    parts = member.parts
    if member.is_absolute() or len(parts) < 2 or parts[0] != archive_root:
        return None
    if any(part in ("", ".", "..") for part in parts):
        return None
    relative = "/".join(parts[1:])
    if relative in SOURCE_PACKAGE_EXCLUDED_PATHS or relative.endswith(".de.md"):
        return None
    if any(part in {".git", ".venv", ".build-venv", ".build-temp",
                    "__pycache__", ".pytest_cache", ".mypy_cache",
                    ".ruff_cache", "build", "dist"} for part in parts[1:-1]):
        return None
    if PurePosixPath(relative).suffix.casefold() in {".pyc", ".pyo"}:
        return None
    if relative in SOURCE_PACKAGE_ROOT_FILES or relative.startswith(SOURCE_PACKAGE_PREFIXES):
        return relative
    return None


def _extract_github_commit_sha(payload: object) -> str | None:
    """Extract a SHA-1 or SHA-256 commit ID from supported GitHub REST responses."""
    import re

    if not isinstance(payload, dict):
        return None
    candidates = (
        payload.get("sha"),
        (payload.get("object") or {}).get("sha") if isinstance(payload.get("object"), dict) else None,
        (payload.get("commit") or {}).get("sha") if isinstance(payload.get("commit"), dict) else None,
    )
    for candidate in candidates:
        if isinstance(candidate, str) and re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", candidate):
            return candidate.lower()
    return None


def _resolve_github_main_commit(repository: str) -> str:
    """Resolve main through GitHub's ref, commit and branch endpoints."""
    import json
    import urllib.error
    import urllib.request

    endpoints = (
        ("git ref", f"https://api.github.com/repos/{repository}/git/ref/heads/main"),
        ("commit", f"https://api.github.com/repos/{repository}/commits/main"),
        ("branch", f"https://api.github.com/repos/{repository}/branches/main"),
    )
    failures = []
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Mod-Manager-Toolkit-source-package",
    }
    for endpoint_name, url in endpoints:
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.load(response)
            sha = _extract_github_commit_sha(payload)
            if sha:
                return sha
            if isinstance(payload, dict):
                api_message = payload.get("message")
                keys = ", ".join(sorted(str(key) for key in payload.keys())[:12])
                failures.append(
                    f"{endpoint_name} endpoint returned no commit SHA"
                    + (f" (GitHub: {api_message})" if api_message else "")
                    + (f" (response fields: {keys})" if keys else "")
                )
            else:
                failures.append(f"{endpoint_name} endpoint returned an unexpected response type")
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read(1200).decode("utf-8", errors="replace")
            except Exception:
                detail = str(exc)
            failures.append(f"{endpoint_name} endpoint returned HTTP {exc.code}: {detail[:500]}")
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            failures.append(f"{endpoint_name} endpoint failed: {exc}")

    raise RuntimeError(
        "GitHub could not provide the main-branch commit SHA. "
        + " | ".join(failures)
    )


def _run_source_package_bootstrap() -> int:
    """Create a source-only ZIP from one immutable snapshot of GitHub main."""
    import hashlib
    import os
    import re
    import stat
    import tempfile
    import urllib.request
    import zipfile
    import tkinter as tk
    from pathlib import PurePosixPath
    from tkinter import filedialog

    repository = "Mr-X88/Mod-Manager-Toolkit"
    try:
        commit = _resolve_github_main_commit(repository)

        with tempfile.TemporaryDirectory(prefix="mmt-source-package-") as temp:
            archive_path = Path(temp) / "source.zip"
            request = urllib.request.Request(
                f"https://codeload.github.com/{repository}/zip/{commit}",
                headers={"User-Agent": "Mod-Manager-Toolkit-source-package"},
            )
            with urllib.request.urlopen(request, timeout=120) as response:
                with archive_path.open("wb") as target:
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        target.write(chunk)
                        if target.tell() > 100 * 1024 * 1024:
                            raise RuntimeError("Repository archive exceeds the 100 MB safety limit.")

            selected = {}
            with zipfile.ZipFile(archive_path) as source:
                entries = source.infolist()
                roots = {PurePosixPath(e.filename.replace("\\", "/")).parts[0]
                         for e in entries
                         if len(PurePosixPath(e.filename.replace("\\", "/")).parts) > 1}
                if len(roots) != 1:
                    raise RuntimeError("The GitHub archive has no unique project root.")
                archive_root = next(iter(roots))
                for entry in entries:
                    if entry.is_dir():
                        continue
                    relative = _source_package_relative_path(entry.filename, archive_root)
                    if relative is None:
                        continue
                    mode = (entry.external_attr >> 16) & 0xFFFF
                    if stat.S_ISLNK(mode):
                        raise RuntimeError(f"Symbolic links are not allowed: {relative}")
                    if relative in selected:
                        raise RuntimeError(f"Duplicate source path: {relative}")
                    selected[relative] = source.read(entry)

        missing = sorted(SOURCE_PACKAGE_REQUIRED_PATHS - selected.keys())
        if missing:
            raise RuntimeError("Required source files are missing:\n" + "\n".join(missing))
        version_match = re.search(
            rb'(?m)^APP_VERSION\s*=\s*["\']([^"\']+)["\']',
            selected["src/mo2_vortex_bridge/version.py"],
        )
        if not version_match:
            raise RuntimeError("Could not read the application version.")
        version = version_match.group(1).decode("ascii")

        root = tk.Tk()
        root.withdraw()
        try:
            output = filedialog.asksaveasfilename(
                parent=root,
                title="Save source-only ZIP package",
                initialdir=str((Path.home() / "Downloads") if (Path.home() / "Downloads").is_dir() else Path.home()),
                initialfile=f"Mod_Manager_Toolkit_v{version}_source.zip",
                defaultextension=".zip",
                filetypes=[("ZIP archives", "*.zip")],
            )
        finally:
            root.destroy()
        if not output:
            return 1

        destination = Path(output).expanduser().resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            prefix=destination.name + ".", suffix=".tmp",
            dir=destination.parent, delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
        try:
            with zipfile.ZipFile(temporary_path, "w", zipfile.ZIP_DEFLATED,
                                 compresslevel=9, allowZip64=True) as package:
                for relative, data in sorted(selected.items()):
                    info = zipfile.ZipInfo(
                        "Mod-Manager-Toolkit/" + relative,
                        date_time=(2020, 1, 1, 0, 0, 0),
                    )
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.create_system = 3
                    info.external_attr = (stat.S_IFREG | 0o644) << 16
                    package.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED,
                                     compresslevel=9)
            os.replace(temporary_path, destination)
        finally:
            if temporary_path.exists():
                temporary_path.unlink()

        digest = hashlib.sha256(destination.read_bytes()).hexdigest()
        checksum_path = Path(str(destination) + ".sha256")
        checksum_path.write_text(f"{digest}  {destination.name}\n", encoding="ascii")
        _show_bootstrap_message(
            "info", "Source package created",
            f"Archive: {destination}\nFiles: {len(selected)}\nCommit: {commit}\n"
            f"SHA256: {digest}\nChecksum: {checksum_path}\n\n"
            "Source only: no EXE and no bundled Python runtime.",
        )
        return 0
    except Exception as exc:
        _show_bootstrap_message("error", "Source package creation failed", str(exc))
        return 2


PROJECT_ROOT = Path(__file__).resolve().parent
SOURCE_DIRECTORY = PROJECT_ROOT / "src"
source_text = str(SOURCE_DIRECTORY)
if source_text not in sys.path:
    sys.path.insert(0, source_text)

if __name__ == "__main__":
    if "--package-source" in sys.argv[1:]:
        raise SystemExit(_run_source_package_bootstrap())
    if "--build-bootstrap" in sys.argv[1:]:
        raise SystemExit(_run_build_bootstrap())

    # Normal application startup.
    # Windows may have a broken .pyw file association that starts python.exe
    # instead of pythonw.exe. Re-launch silently before importing the GUI.
    from mo2_vortex_bridge.windows_launcher import relaunch_with_pythonw_if_needed  # noqa: E402

    if relaunch_with_pythonw_if_needed(script_path=__file__, argv=sys.argv[1:]):
        raise SystemExit(0)

    from mo2_vortex_bridge.gui import main  # noqa: E402

    raise SystemExit(main())
