"""Windows GUI entry point and optional one-file source-build bootstrap.

Normal use starts the Mod Manager Toolkit GUI. The special
--build-bootstrap mode is self-contained and uses only the Python standard
library to find/select Python 3.12 or 3.13 x64, download the source, and start
the PowerShell build script in a visible build window.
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
                            version_key, _ = winreg.EnumKey(root_key, index)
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
    root.title("Mod Manager Toolkit - Python-Auswahl")
    root.geometry("780x300")
    root.minsize(650, 260)
    root.resizable(True, True)

    frame = ttk.Frame(root, padding=14)
    frame.pack(fill="both", expand=True)
    ttk.Label(
        frame,
        text="Welche Python-Installation soll für den Build verwendet werden?",
        font=("Segoe UI", 10, "bold"),
    ).pack(anchor="w", pady=(0, 8))
    ttk.Label(
        frame,
        text="Erkannt werden Python 3.12 und 3.13 in 64 Bit. Der Python Launcher (py.exe) ist nicht erforderlich.",
    ).pack(anchor="w", pady=(0, 10))

    columns = ("version", "architecture", "path")
    table = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse", height=6)
    table.heading("version", text="Python-Version")
    table.heading("architecture", text="Architektur")
    table.heading("path", text="Installationspfad")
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
            values=(option["version"], "64-Bit", str(option["path"])),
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

    ttk.Button(buttons, text="Auswahl verwenden", command=accept).pack(side="right")
    ttk.Button(buttons, text="Abbrechen", command=cancel).pack(side="right", padx=(0, 8))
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
        _show_bootstrap_message("error", "Windows erforderlich", "Der Windows-Build kann nur unter Windows gestartet werden.")
        return 2

    try:
        options = _find_build_pythons()
    except Exception as exc:
        _show_bootstrap_message("error", "Python-Erkennung fehlgeschlagen", str(exc))
        return 2

    if not options:
        _show_bootstrap_message(
            "error",
            "Keine passende Python-Installation",
            "Python 3.12 oder 3.13 (64 Bit) wurde nicht gefunden.\n\n"
            "Installiere eine dieser Versionen von python.org und starte den Bootstrap erneut.",
        )
        return 2

    try:
        selected = _choose_build_python(options)
    except Exception as exc:
        _show_bootstrap_message("error", "Python-Auswahl fehlgeschlagen", str(exc))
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
            raise RuntimeError("Das GitHub-Quellcodearchiv wurde nicht korrekt heruntergeladen.")

        extraction_root = extract_root.resolve()
        with zipfile.ZipFile(source_zip, "r") as archive:
            for member in archive.infolist():
                destination = (extract_root / member.filename).resolve()
                try:
                    destination.relative_to(extraction_root)
                except ValueError as exc:
                    raise RuntimeError("Das Quellcodearchiv enthält einen ungültigen Dateipfad.") from exc
            archive.extractall(extract_root)

        project_root = None
        for directory in extract_root.iterdir():
            if directory.is_dir() and (directory / "pyproject.toml").is_file() and (directory / "build_windows.ps1").is_file():
                project_root = directory
                break
        if project_root is None:
            raise RuntimeError("Im heruntergeladenen Quellcode wurden pyproject.toml und build_windows.ps1 nicht gefunden.")

        powershell = shutil.which("powershell.exe")
        if not powershell:
            system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
            fallback = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            if fallback.is_file():
                powershell = str(fallback)
        if not powershell:
            raise RuntimeError("Windows PowerShell wurde nicht gefunden.")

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
            "Build konnte nicht gestartet werden",
            f"{exc}\n\nTemporäre Dateien für die Fehlersuche:\n{work_root}",
        )
        return 2

    _show_bootstrap_message(
        "info",
        "Build gestartet",
        "Der Build läuft in einem neuen PowerShell-Fenster.\n\n"
        f"Ausgewählte Python-Version: {selected['version']} (64 Bit)\n"
        f"Python-Pfad: {selected['path']}\n\n"
        "Am Ende zeigt PowerShell den Speicherort des Programmordners und der ZIP-Datei an.",
    )
    return 0


PROJECT_ROOT = Path(__file__).resolve().parent
SOURCE_DIRECTORY = PROJECT_ROOT / "src"
source_text = str(SOURCE_DIRECTORY)
if source_text not in sys.path:
    sys.path.insert(0, source_text)

if __name__ == "__main__":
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
