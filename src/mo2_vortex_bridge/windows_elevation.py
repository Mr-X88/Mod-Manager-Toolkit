"""Read-only Windows process elevation diagnostics.

The Bridge does not force an administrator restart. Normal user permissions
are used by default; Windows Shell may still request elevation for an
individual operation if the selected filesystem object truly requires it.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import ctypes
import os


def is_process_elevated() -> bool:
    """Return whether the current Windows process has an elevated token."""
    if os.name != "nt":
        return False
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        check = shell32.IsUserAnAdmin
        check.argtypes = []
        check.restype = ctypes.c_int
        return bool(check())
    except Exception:
        return False
