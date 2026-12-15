"""Ensure the Windows GUI entry point runs under pythonw.exe without a console."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Callable, Sequence, Any


def relaunch_with_pythonw_if_needed(
    *,
    script_path: str | Path,
    argv: Sequence[str] | None = None,
    executable: str | Path | None = None,
    platform_name: str | None = None,
    popen: Callable[..., Any] = subprocess.Popen,
) -> bool:
    """Start this GUI script with its sibling ``pythonw.exe`` when needed.

    ``.pyw`` normally maps to ``pythonw.exe`` in Windows, but that association
    can be changed or registered incorrectly. In that case Windows may launch
    the GUI with ``python.exe`` and briefly display a console. Restarting via
    the matching ``pythonw.exe`` makes the application independent of that
    file association. Returns True when a replacement process was started.
    """
    current_platform = platform_name or os.name
    if current_platform != "nt":
        return False

    current_executable = Path(executable or sys.executable).expanduser().resolve()
    executable_name = current_executable.name.casefold()
    if executable_name == "pythonw.exe":
        return False
    if not (executable_name.startswith("python") and executable_name.endswith(".exe")):
        return False

    pythonw = current_executable.with_name("pythonw.exe")
    if not pythonw.is_file():
        return False

    script = Path(script_path).expanduser().resolve()
    arguments = list(sys.argv[1:] if argv is None else argv)
    command = [str(pythonw), str(script), *arguments]
    popen(
        command,
        cwd=str(script.parent),
        close_fds=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return True
