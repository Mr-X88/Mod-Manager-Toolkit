"""Install and verify the optional direct Vortex LevelDB dependency.

The binding is installed into a per-user, interpreter-specific directory rather
than relying on ``--user`` site-packages. This works even when Python disables
its user site and does not require administrator privileges.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from .localization import translate_source_text as _tr_source

import importlib
import importlib.util
import os
from pathlib import Path
import platform
import subprocess
import sys
import sysconfig
from typing import Any, Callable

PACKAGE_SPEC = 'plyvel-next>=2.1.2'
MODULE_NAME = 'plyvel_next'


def dependency_target_directory(
    python_version: tuple[int, int] | None = None,
    *,
    base_directory: str | Path | None = None,
    platform_tag: str | None = None,
) -> Path:
    """Return a writable dependency directory unique to Python ABI/platform."""
    version = python_version or (sys.version_info.major, sys.version_info.minor)
    if base_directory is not None:
        base = Path(base_directory)
    elif os.name == 'nt':
        base = Path(os.environ.get('LOCALAPPDATA') or (Path.home() / 'AppData' / 'Local'))
    else:
        base = Path(os.environ.get('XDG_DATA_HOME') or (Path.home() / '.local' / 'share'))
    tag = platform_tag or sysconfig.get_platform()
    safe_tag = ''.join(ch if ch.isalnum() else '-' for ch in tag.lower()).strip('-')
    return base / 'MO2VortexTransferBridge' / 'python-deps' / f'py{version[0]}{version[1]}-{safe_tag}'


def add_dependency_directory_to_path(directory: str | Path | None = None) -> Path:
    """Add the persistent local wheel target to this process' import path."""
    target = Path(directory) if directory is not None else dependency_target_directory()
    target = target.expanduser().resolve()
    if target.is_dir():
        text = str(target)
        if text not in sys.path:
            sys.path.insert(0, text)
        importlib.invalidate_caches()
    return target


def _run(
    command: list[str],
    *,
    runner: Callable[..., Any],
    timeout: int = 180,
) -> Any:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "check": False,
    }
    if os.name == "nt":
        # Do not flash a console when pip/ensurepip must be run the first time.
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        kwargs["startupinfo"] = startupinfo
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return runner(command, **kwargs)


def _output(result: Any) -> str:
    stdout = str(getattr(result, 'stdout', '') or '').strip()
    stderr = str(getattr(result, 'stderr', '') or '').strip()
    return '\n'.join(part for part in (stdout, stderr) if part)


def _try_import(importer: Callable[[str], Any]) -> tuple[bool, str]:
    try:
        module = importer(MODULE_NAME)
    except (ImportError, OSError) as exc:
        return False, f'{type(exc).__name__}: {exc}'
    return True, str(getattr(module, '__version__', 'import successful'))


def build_pip_install_command(
    interpreter: str | None = None,
    *,
    in_virtualenv: bool | None = None,
    target_directory: str | Path | None = None,
) -> list[str]:
    """Build a wheel-only pip command using a persistent local target path.

    ``in_virtualenv`` is retained for backwards compatibility with callers,
    but installation deliberately uses ``--target`` in all environments.
    """
    del in_virtualenv
    executable = interpreter or sys.executable
    target = Path(target_directory) if target_directory is not None else dependency_target_directory()
    return [
        executable,
        '-m', 'pip', 'install',
        '--disable-pip-version-check',
        '--only-binary=:all:',
        '--upgrade',
        '--target', str(target),
        PACKAGE_SPEC,
    ]


def ensure_plyvel_next_available(
    *,
    interpreter: str | None = None,
    python_version: tuple[int, int] | None = None,
    in_virtualenv: bool | None = None,
    target_directory: str | Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
    importer: Callable[[str], Any] = importlib.import_module,
) -> tuple[bool, str]:
    """Check/import or automatically install a compatible wheel.

    The install is performed with the exact active interpreter and writes into
    an interpreter/platform-specific per-user directory. The same process then
    adds that directory to ``sys.path`` and imports the extension, so a pip
    success message alone can never mark the dependency as available.
    """
    executable = interpreter or sys.executable
    version = python_version or (sys.version_info.major, sys.version_info.minor)
    if version < (3, 12) or version >= (3, 15):
        return False, (
            f'plyvel-next supports Python 3.12–3.14, but this application is running '
            f'Python {version[0]}.{version[1]} ({executable}). Use Python 3.12, 3.13 '
            'or 3.14, or select the Vortex CLI / JSON method.'
        )

    target = Path(target_directory) if target_directory is not None else dependency_target_directory(version)
    target = add_dependency_directory_to_path(target)

    available, initial_error = _try_import(importer)
    if available:
        return True, f'plyvel-next is available in {executable}: {initial_error}'

    try:
        pip_check = _run([executable, '-m', 'pip', '--version'], runner=runner, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        pip_check = None
        pip_error = str(exc)
    else:
        pip_error = _output(pip_check)

    if pip_check is None or getattr(pip_check, 'returncode', 1) != 0:
        try:
            ensurepip = _run(
                [executable, '-m', 'ensurepip', '--upgrade'],
                runner=runner,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, (
                f'plyvel-next is missing and pip could not be enabled for {executable}: {exc}\n'
                f'Initial import check: {initial_error}\n'
                'Repair pip for this Python installation, then retry.'
            )
        if getattr(ensurepip, 'returncode', 1) != 0:
            return False, (
                f'plyvel-next is missing and ensurepip failed for {executable}.\n'
                f'pip check: {pip_error or "unavailable"}\n'
                f'ensurepip output: {_output(ensurepip) or "no details"}'
            )

    command = build_pip_install_command(
        executable, in_virtualenv=in_virtualenv, target_directory=target,
    )
    try:
        install = _run(command, runner=runner, timeout=180)
    except subprocess.TimeoutExpired as exc:
        return False, (
            f'Installing {PACKAGE_SPEC} timed out after 180 seconds using {executable}.\n'
            f'Command: {subprocess.list2cmdline(command)}\n{exc}'
        )
    except OSError as exc:
        return False, (
            f'Could not run pip using {executable}: {exc}\n'
            f'Command: {subprocess.list2cmdline(command)}'
        )

    if getattr(install, 'returncode', 1) != 0:
        return False, (
            f'Automatic installation of {PACKAGE_SPEC} failed using the same Python '
            f'interpreter that runs this tool.\nCommand: {subprocess.list2cmdline(command)}\n'
            f'pip output:\n{_output(install) or "No output from pip."}\n'
            f'Initial import error:\n{initial_error}'
        )

    # Installation completed in a separate pip process; make the local target
    # visible to this already-running GUI process and verify the real import.
    add_dependency_directory_to_path(target)
    importlib.invalidate_caches()
    available, verify_error = _try_import(importer)
    if not available:
        return False, (
            f'pip reported success, but {MODULE_NAME} still cannot be imported by '
            f'{executable}. Target directory: {target}\n'
            f'Verification error: {verify_error}\n'
            f'Install command: {subprocess.list2cmdline(command)}'
        )
    return True, (
        f'Installed and verified {PACKAGE_SPEC} for {executable} in {target}: '
        f'{verify_error}'
    )


def dependency_unavailable_message(diagnostic: str) -> str:
    """Build an actionable message for the GUI startup warning."""
    return (
        _tr_source('Die direkte Vortex-Datenbankmethode ist derzeit nicht verfügbar.\n\n{__mvtb_0}\n\nDie Anwendung startet ersatzweise mit der Vortex-CLI-/JSON-Methode. Nach erfolgreicher Installation kannst du das Programm neu starten und wieder die direkte Datenbankmethode auswählen.', __mvtb_0=diagnostic)
    )


if __name__ == '__main__':
    available, diagnostic = ensure_plyvel_next_available()
    print(diagnostic)
    raise SystemExit(0 if available else 1)


def ensure_pyyaml_available(
    *,
    interpreter: str | None = None,
    target_directory: str | Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
    importer: Callable[[str], Any] = importlib.import_module,
) -> tuple[bool, str]:
    """Check/import or install PyYAML for safe LOOT userlist merging.

    Installation uses the same interpreter-specific per-user dependency cache
    as the optional LevelDB binding and never requires administrator privileges.
    """
    executable = interpreter or sys.executable
    target = Path(target_directory) if target_directory is not None else dependency_target_directory()
    add_dependency_directory_to_path(target)

    try:
        module = importer("yaml")
        return True, f"PyYAML is available in {executable}: {getattr(module, '__version__', 'import successful')}"
    except (ImportError, OSError) as initial_exc:
        initial_error = f"{type(initial_exc).__name__}: {initial_exc}"

    try:
        pip_check = _run([executable, "-m", "pip", "--version"], runner=runner, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        pip_check = None
        pip_error = str(exc)
    else:
        pip_error = _output(pip_check)

    if pip_check is None or getattr(pip_check, "returncode", 1) != 0:
        try:
            ensurepip = _run([executable, "-m", "ensurepip", "--upgrade"], runner=runner, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"PyYAML is missing and pip could not be enabled for {executable}: {exc}\nInitial import: {initial_error}"
        if getattr(ensurepip, "returncode", 1) != 0:
            return False, (
                f"PyYAML is missing and ensurepip failed for {executable}.\n"
                f"pip check: {pip_error or 'unavailable'}\nensurepip output: {_output(ensurepip) or 'no details'}"
            )

    command = [
        executable, "-m", "pip", "install", "--disable-pip-version-check",
        "--only-binary=:all:", "--upgrade", "--target", str(target), "PyYAML>=6.0",
    ]
    try:
        install = _run(command, runner=runner, timeout=180)
    except subprocess.TimeoutExpired as exc:
        return False, f"Installing PyYAML timed out after 180 seconds using {executable}: {exc}"
    except OSError as exc:
        return False, f"Could not install PyYAML using {executable}: {exc}"

    if getattr(install, "returncode", 1) != 0:
        return False, (
            f"Automatic installation of PyYAML failed using {executable}.\n"
            f"pip output: {_output(install) or 'no output'}\nInitial import error: {initial_error}"
        )

    add_dependency_directory_to_path(target)
    importlib.invalidate_caches()
    try:
        module = importer("yaml")
    except (ImportError, OSError) as exc:
        return False, f"pip reported success, but PyYAML cannot be imported from {target}: {type(exc).__name__}: {exc}"
    return True, f"Installed and verified PyYAML {getattr(module, '__version__', '')} for {executable} in {target}"
