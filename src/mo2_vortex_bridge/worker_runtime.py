"""Small helpers for keeping background jobs responsive on desktop systems."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import os


def lower_current_thread_priority() -> bool:
    """Set the current worker below normal priority on Windows when possible.

    Long Python-heavy scans and archive assembly can compete with Tk's UI
    thread for CPU time. Lowering only the worker thread's priority gives the
    foreground window and event loop preference without changing process-wide
    priority or affecting other application threads. Other platforms simply
    keep their normal scheduler behavior.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_current_thread = kernel32.GetCurrentThread
        get_current_thread.argtypes = []
        get_current_thread.restype = ctypes.c_void_p
        set_thread_priority = kernel32.SetThreadPriority
        set_thread_priority.argtypes = [ctypes.c_void_p, ctypes.c_int]
        set_thread_priority.restype = ctypes.c_int
        # THREAD_PRIORITY_BELOW_NORMAL = -1
        return bool(set_thread_priority(get_current_thread(), -1))
    except (AttributeError, OSError, TypeError, ValueError):
        return False


class OperationCancelled(RuntimeError):
    """Raised when a user requests a cooperative background-operation stop."""


def check_cancelled(cancel_event: object | None) -> None:
    """Raise :class:`OperationCancelled` when the supplied event is set."""
    is_set = getattr(cancel_event, "is_set", None)
    if callable(is_set) and is_set():
        raise OperationCancelled("Operation cancelled by user.")
