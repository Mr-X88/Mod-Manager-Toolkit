"""Cancellation shared by the native MO2 and Vortex archive queues."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Callable

from .worker_runtime import OperationCancelled

# The manager-side plugins look for this exact name beside ``queue.json``.
CANCEL_REQUEST_NAME = "cancel.json"


def cancel_request_path(queue_path: str | Path) -> Path:
    return Path(queue_path).with_name(CANCEL_REQUEST_NAME)


def request_queue_cancellation(queue_path: str | Path) -> None:
    """Ask the manager-side plugin to stop after its active install.

    While a queue runs, only the plugin writes ``queue.json``. A cancel flag
    inside that file is overwritten by the plugin's next status update, and
    rewriting it here could in turn discard a job result. The existence of a
    separate file is the request, so neither side can lose the other's data.
    """
    cancel_request_path(queue_path).write_text(
        json.dumps({"cancelRequested": True, "requestedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n",
        encoding="utf-8",
    )


def queue_cancellation_requested(queue_path: str | Path) -> bool:
    return cancel_request_path(queue_path).exists()


def clear_queue_cancellation(queue_path: str | Path) -> None:
    """Remove an old request so that it cannot cancel a newly staged queue."""
    cancel_request_path(queue_path).unlink(missing_ok=True)


def abandon_unfinished_queue(queue_path: str | Path, manager: str, logger: logging.Logger | None = None) -> None:
    """Allow a new queue to replace one that an earlier run left unfinished.

    Only the running manager works on a queue. Once it is closed, the earlier
    Toolkit run has ended without it, so waiting for that queue would block every
    later import. Raises ``FileExistsError`` if the manager runs or may be running.
    """
    try:
        from .vortex_direct import find_running_mod_managers

        running = manager in find_running_mod_managers()
    except Exception:
        if logger:
            logger.debug("Could not inspect the %s process state", manager, exc_info=True)
        running = True  # fail closed: the queue may still be in use
    if running:
        raise FileExistsError(
            f"{manager} is still working on an unfinished Toolkit archive queue. "
            f"Close {manager} and start the import again: {queue_path}")
    if logger:
        logger.info("Replacing the archive queue that an earlier run left unfinished in %s: %s", manager, queue_path)


def report_close_progress(
    callback: Callable[[str], None], message: str, manager: str,
    logger: logging.Logger | None, already_warned: bool,
) -> bool:
    """Report progress while waiting for a manager to close.

    GUI progress callbacks raise ``OperationCancelled`` after the user cancels.
    Leaving the wait at that point would start the rollback while the manager is
    still running, so keep waiting. Returns whether the warning was logged.
    """
    try:
        callback(message)
    except OperationCancelled:
        if logger and not already_warned:
            logger.warning("Cancelled. Close %s so that the Toolkit can safely restore the previous state.", manager)
        return True
    return already_warned
