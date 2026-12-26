"""Small helpers for keeping background jobs responsive on desktop systems."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import os
import sys
import threading
import weakref

_thread_state = threading.local()


def keep_ui_responsive(interval: float = 0.0005) -> None:
    """Let the Tk thread take over quickly while a worker runs Python code.

    With Python's default of 5 ms the window needs up to one full interval for
    every single event, so a calculating worker thread freezes the UI. On
    Windows 1 ms is still too long because of the timer resolution.
    """
    sys.setswitchinterval(min(interval, sys.getswitchinterval()))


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


def set_thread_cancel_event(cancel_event: object | None) -> None:
    """Remember the Cancel button's event for long calculations in this thread.

    Only a weak reference is kept: the event ends with its operation and can
    never cancel a later one.
    """
    try:
        reference = None if cancel_event is None else weakref.ref(cancel_event)
    except TypeError:  # a stand-in without weak reference support
        reference = lambda: cancel_event  # noqa: E731
    _thread_state.cancel_event = reference


def thread_cancel_event() -> object | None:
    """Return the Cancel button's event of this thread, to hand it to helper threads."""
    reference = getattr(_thread_state, "cancel_event", None)
    return None if reference is None else reference()


def check_thread_cancelled() -> None:
    """Raise :class:`OperationCancelled` when this worker's operation was cancelled."""
    check_cancelled(thread_cancel_event())
