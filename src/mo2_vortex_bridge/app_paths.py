"""Where MMT finds its own files and where it may write."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import ctypes
from functools import lru_cache
import importlib
import os
from pathlib import Path
import sys
import tempfile
from typing import Any


def is_standalone() -> bool:
    """True in the Standalone App, where the program is packed into one .exe file."""
    return bool(getattr(sys, "frozen", False))


# Set if all files are inside one .pyw file, see scripts/single_file_loader.py.
_SINGLE_FILE: Any = __spec__.loader if hasattr(__spec__.loader, "resources") else None


def resource_root() -> Any:
    """Folder with the files that belong to the program, such as ``languages``. Read only."""
    if _SINGLE_FILE:
        return _SINGLE_FILE.resources
    if is_standalone():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parents[2]


def package_data(name: str) -> Any:
    """A file of the folder ``data`` in the program."""
    if _SINGLE_FILE:
        return resource_root() / "mo2_vortex_bridge" / "data" / name
    return Path(__file__).resolve().parent / "data" / name


def _is_writable(folder: Path) -> bool:
    try:
        with tempfile.TemporaryFile(dir=folder):
            return True
    except OSError:
        return False


@lru_cache(maxsize=None)
def _standalone_data_root(executable: str) -> Path:
    folder = Path(executable).resolve().parent
    if _is_writable(folder):
        return folder
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return base / "Mod Manager Toolkit"


def data_root() -> Path:
    """Folder for logs, backups, exports and editable lists.

    The packed program is unpacked into a temporary folder that Windows deletes
    again. Its data therefore lies beside the .exe file.
    """
    if _SINGLE_FILE:
        return _standalone_data_root(str(_SINGLE_FILE.program))
    return _standalone_data_root(sys.executable) if is_standalone() else resource_root()


def prepare_standalone() -> None:
    """Stop other programs from searching the unpacked .exe for their libraries.

    Windows hands the library folder of the packed program down to every program it
    starts. Vortex, MO2, 7-Zip or Java could then load a library of MMT. The modules
    that need this folder are loaded first.
    """
    if not is_standalone() or os.name != "nt":
        return
    for name in ("ssl", "tkinter", "plyvel_next"):
        importlib.import_module(name)
    ctypes.windll.kernel32.SetDllDirectoryW(None)
