"""Consistent user confirmation for closing running mod managers."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import os
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable, Iterable

from .vortex_direct import (
    DirectVortexMigrationError,
    close_running_mod_managers,
    find_running_mod_managers,
)

_MANAGER_ORDER = ("MO2", "Vortex")


def normalize_manager_names(names: Iterable[str] | None) -> list[str]:
    """Return canonical manager labels in a stable, user-friendly order."""
    found = {str(name).strip().casefold() for name in (names or ()) if str(name).strip()}
    return [label for label in _MANAGER_ORDER if label.casefold() in found]


def required_managers_for_transfer(
    source_manager: str, target_manager: str, *, direct_vortex: bool = True,
) -> tuple[str, ...]:
    """Return only managers whose live state is read or written by this transfer.

    The Vortex handoff mode only prepares a package; it does not access the
    target Vortex database, so a Vortex target need not be closed in that mode.
    """
    required = [str(source_manager).strip(),]
    if target_manager == "MO2" or (target_manager == "Vortex" and direct_vortex):
        required.append(str(target_manager).strip())
    return tuple(normalize_manager_names(required))


def manager_prompt_text(names: Iterable[str], translate: Callable[[str], str]) -> str:
    """Build the singular or plural prompt from the managers actually detected."""
    canonical = normalize_manager_names(names)
    if len(canonical) == 1:
        return translate("manager_close_prompt_single").format(manager=canonical[0])
    if len(canonical) == 2:
        joiner = translate("manager_close_joiner")
        return translate("manager_close_prompt_multiple").format(
            first=canonical[0], second=canonical[1], managers=f"{canonical[0]}{joiner}{canonical[1]}",
        )
    return ""


def _show_centered_yes_cancel(
    parent: Any, title: str, prompt: str, yes_label: str, cancel_label: str,
) -> bool:
    """Show a centered modal prompt with the requested Yes/Cancel actions."""
    dialog = tk.Toplevel(parent)
    dialog.withdraw()
    dialog.title(title)
    dialog.transient(parent.winfo_toplevel())
    dialog.resizable(False, False)
    ttk.Label(dialog, text=prompt, justify="left", wraplength=440).pack(
        fill="both", padx=20, pady=(18, 14),
    )
    buttons = ttk.Frame(dialog)
    buttons.pack(fill="x", padx=20, pady=(0, 16))
    accepted = {"value": False}

    def accept() -> None:
        accepted["value"] = True
        dialog.destroy()

    def cancel() -> None:
        dialog.destroy()

    yes_button = ttk.Button(buttons, text=yes_label, command=accept)
    yes_button.pack(side="left")
    ttk.Button(buttons, text=cancel_label, command=cancel).pack(side="right")
    dialog.protocol("WM_DELETE_WINDOW", cancel)
    dialog.bind("<Escape>", lambda _event: cancel())
    dialog.bind("<Return>", lambda _event: accept())
    dialog.update_idletasks()
    width = max(460, dialog.winfo_reqwidth())
    height = dialog.winfo_reqheight()
    x = max(0, (dialog.winfo_screenwidth() - width) // 2)
    y = max(0, (dialog.winfo_screenheight() - height) // 2)
    dialog.geometry(f"{width}x{height}+{x}+{y}")
    dialog.deiconify()
    dialog.wait_visibility()
    sounded = False
    if os.name == "nt":
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONHAND)
            sounded = True
        except (ImportError, RuntimeError, OSError):
            pass
    if not sounded:
        try:
            dialog.bell()
        except tk.TclError:
            pass
    dialog.grab_set()
    dialog.lift()
    dialog.focus_force()
    yes_button.focus_set()
    dialog.wait_window()
    return accepted["value"]




def _show_centered_yes_cancel_async(
    parent: Any, title: str, prompt: str, yes_label: str, cancel_label: str,
    on_decision: Callable[[bool], None],
) -> None:
    """Show a non-modal manager prompt so the owning UI stays interactive.

    The traditional synchronous dialog intentionally grabs Tk input and waits
    for its window to close. That is suitable for legacy one-shot actions, but
    scan/export preflight must not prevent scrolling or repainting while the
    user decides whether the manager should close.
    """
    dialog = tk.Toplevel(parent)
    dialog.withdraw()
    dialog.title(title)
    dialog.transient(parent.winfo_toplevel())
    dialog.resizable(False, False)
    ttk.Label(dialog, text=prompt, justify="left", wraplength=440).pack(
        fill="both", padx=20, pady=(18, 14),
    )
    buttons = ttk.Frame(dialog)
    buttons.pack(fill="x", padx=20, pady=(0, 16))
    completed = {"value": False}

    def finish(accepted: bool) -> None:
        if completed["value"]:
            return
        completed["value"] = True
        try:
            dialog.destroy()
        except tk.TclError:
            pass
        on_decision(bool(accepted))

    yes_button = ttk.Button(buttons, text=yes_label, command=lambda: finish(True))
    yes_button.pack(side="left")
    ttk.Button(buttons, text=cancel_label, command=lambda: finish(False)).pack(side="right")
    dialog.protocol("WM_DELETE_WINDOW", lambda: finish(False))
    dialog.bind("<Escape>", lambda _event: finish(False))
    dialog.bind("<Return>", lambda _event: finish(True))
    dialog.update_idletasks()
    width = max(460, dialog.winfo_reqwidth())
    height = dialog.winfo_reqheight()
    x = max(0, (dialog.winfo_screenwidth() - width) // 2)
    y = max(0, (dialog.winfo_screenheight() - height) // 2)
    dialog.geometry(f"{width}x{height}+{x}+{y}")
    dialog.deiconify()
    dialog.lift()
    # Keep the prompt non-blocking so the user can still scroll the workflow.
    yes_button.focus_set()

def request_manager_close(
    parent: Any,
    translate: Callable[[str], str],
    *,
    manager_names: Iterable[str] | None = None,
    status_var: Any = None,
) -> list[str] | None:
    """Ask permission to close detected managers without waiting for them.

    Returns the approved manager names (possibly an empty list). Returns None
    when detection failed or the user cancelled. The actual close/polling must
    run on a worker thread so the Tk event loop is never blocked.
    """
    allowed = normalize_manager_names(manager_names) if manager_names is not None else None
    try:
        running = normalize_manager_names(find_running_mod_managers())
    except DirectVortexMigrationError as exc:
        messagebox.showwarning(
            translate("manager_close_title"),
            translate("manager_close_detection_failed").format(error=str(exc)),
            parent=parent,
        )
        return None
    if allowed is not None:
        running = [name for name in running if name in allowed]
    if not running:
        return []

    if not _show_centered_yes_cancel(
        parent,
        translate("manager_close_title"),
        manager_prompt_text(running, translate),
        translate("manager_close_yes"),
        translate("manager_close_cancel"),
    ):
        if status_var is not None:
            status_var.set(translate("manager_close_cancelled"))
        return None

    if status_var is not None:
        display_names = translate("manager_close_joiner").join(running)
        status_var.set(translate("manager_close_closing").format(managers=display_names))
    return running


def request_manager_close_async(
    parent: Any,
    translate: Callable[[str], str],
    *,
    manager_names: Iterable[str] | None = None,
    status_var: Any = None,
    on_complete: Callable[[list[str] | None], None],
    poll_interval_ms: int = 30,
) -> threading.Thread:
    """Detect running managers off-thread, then prompt and complete on Tk's thread.

    Process enumeration can launch ``tasklist`` and, when needed, PowerShell/CIM.
    Doing that work in a button callback blocks the whole Tk event loop (including
    scrolling and repainting).  This helper keeps all OS/process work on a daemon
    thread and uses ``after`` only from the UI thread to collect the result.

    ``on_complete`` receives the approved manager names, ``[]`` when none is open,
    or ``None`` when the user cancels or detection fails.  Closing the approved
    applications remains the caller's responsibility and must happen on a worker.
    """
    allowed = normalize_manager_names(manager_names) if manager_names is not None else None
    results: queue.Queue[tuple[list[str] | None, Exception | None]] = queue.Queue(maxsize=1)

    def detect() -> None:
        try:
            running = normalize_manager_names(find_running_mod_managers())
            if allowed is not None:
                running = [name for name in running if name in allowed]
            results.put((running, None))
        except Exception as exc:  # noqa: BLE001 - delivered to the UI callback
            results.put((None, exc))

    thread = threading.Thread(target=detect, name="mvtb-manager-detection", daemon=True)
    thread.start()

    def finish(value: list[str] | None) -> None:
        try:
            on_complete(value)
        except Exception:
            # A continuation is application code; keep an unexpected callback
            # failure visible in logs without breaking Tk's periodic event loop.
            import logging
            logging.getLogger(__name__).exception("Async manager-check continuation failed")

    def poll() -> None:
        try:
            running, error = results.get_nowait()
        except queue.Empty:
            try:
                parent.after(max(10, int(poll_interval_ms)), poll)
            except Exception:
                # The owning window may have been destroyed while tasklist/CIM
                # was still running.  There is no safe UI to resume into.
                return
            return

        if error is not None:
            messagebox.showwarning(
                translate("manager_close_title"),
                translate("manager_close_detection_failed").format(error=str(error)),
                parent=parent,
            )
            finish(None)
            return

        running = normalize_manager_names(running or [])
        if not running:
            finish([])
            return

        def decision(accepted: bool) -> None:
            if not accepted:
                if status_var is not None:
                    status_var.set(translate("manager_close_cancelled"))
                finish(None)
                return
            if status_var is not None:
                display_names = translate("manager_close_joiner").join(running)
                status_var.set(translate("manager_close_closing").format(managers=display_names))
            finish(running)

        _show_centered_yes_cancel_async(
            parent,
            translate("manager_close_title"),
            manager_prompt_text(running, translate),
            translate("manager_close_yes"),
            translate("manager_close_cancel"),
            decision,
        )

    if status_var is not None:
        status_var.set(translate("manager_close_checking"))
    parent.after(max(10, int(poll_interval_ms)), poll)
    return thread

def confirm_and_close_running_mod_managers(
    parent: Any,
    translate: Callable[[str], str],
    *,
    manager_names: Iterable[str] | None = None,
    status_var: Any = None,
    timeout: float = 25.0,
) -> bool:
    """Ask before gracefully closing only the detected/required manager(s).

    Returns True when no relevant manager was running or all approved managers
    exited cleanly. The function never terminates a process forcibly.
    """
    allowed = normalize_manager_names(manager_names) if manager_names is not None else None
    try:
        running = normalize_manager_names(find_running_mod_managers())
    except DirectVortexMigrationError as exc:
        messagebox.showwarning(
            translate("manager_close_title"),
            translate("manager_close_detection_failed").format(error=str(exc)),
            parent=parent,
        )
        return False
    if allowed is not None:
        running = [name for name in running if name in allowed]
    if not running:
        return True

    prompt = manager_prompt_text(running, translate)
    if not _show_centered_yes_cancel(
        parent,
        translate("manager_close_title"),
        prompt,
        translate("manager_close_yes"),
        translate("manager_close_cancel"),
    ):
        if status_var is not None:
            status_var.set(translate("manager_close_cancelled"))
        return False

    display_names = translate("manager_close_joiner").join(running)
    if status_var is not None:
        status_var.set(translate("manager_close_closing").format(managers=display_names))
        try:
            parent.update_idletasks()
        except Exception:
            pass
    try:
        remaining = close_running_mod_managers(
            manager_names=running,
            timeout=timeout,
            poll_interval=0.5,
            pump=getattr(parent, "update_idletasks", None),
        )
    except DirectVortexMigrationError as exc:
        messagebox.showwarning(
            translate("manager_close_title"),
            translate("manager_close_detection_failed").format(error=str(exc)),
            parent=parent,
        )
        return False

    if remaining:
        instructions: list[str] = []
        for name in normalize_manager_names(remaining):
            if name == "MO2":
                instructions.append(translate("manager_close_still_running_mo2"))
            elif name == "Vortex":
                instructions.append(translate("manager_close_still_running_vortex"))
        messagebox.showwarning(
            translate("manager_close_title"),
            "\n\n".join(instructions),
            parent=parent,
        )
        if status_var is not None:
            status_var.set(translate("manager_close_cancelled"))
        return False

    if status_var is not None:
        status_var.set(translate("manager_close_closed").format(managers=display_names))
        try:
            parent.update_idletasks()
        except Exception:
            pass
    return True

def close_manager_from_guard_error(
    parent: Any,
    translate: Callable[[str], str],
    detail: Any,
    *,
    status_var: Any = None,
) -> tuple[bool, bool]:
    """Turn a late backend "manager still open" guard into the same GUI prompt.

    Returns ``(handled, closed)``. A matching error is handled only when the
    named manager is actually detected as running; stale LOCK-file and other
    unrelated failures keep their original diagnostics. The interrupted action
    is never resumed automatically: after a successful close, the user can
    restart it from a clean preflight.
    """
    message = str(detail or "")
    folded = message.casefold()
    guard_markers = (
        "is still open",
        "are still open",
        "is currently running",
        "appears to be running",
        "another process is using its database",
        "is still running. its state.v2",
    )
    if not any(marker in folded for marker in guard_markers):
        return False, False

    candidates: list[str] = []
    if "mo2" in folded or "mod organizer 2" in folded:
        candidates.append("MO2")
    if "vortex" in folded:
        candidates.append("Vortex")
    candidates = normalize_manager_names(candidates)
    if not candidates:
        return False, False

    try:
        currently_running = normalize_manager_names(find_running_mod_managers())
    except DirectVortexMigrationError:
        return False, False
    detected = [name for name in candidates if name in currently_running]
    if not detected:
        return False, False

    closed = confirm_and_close_running_mod_managers(
        parent, translate, manager_names=detected, status_var=status_var,
    )
    if closed and status_var is not None:
        status_var.set(translate("manager_close_retry"))
    return True, closed

