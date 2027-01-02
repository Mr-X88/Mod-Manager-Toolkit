# SPDX-License-Identifier: GPL-3.0-or-later
"""Every finished, failed or unsafely cancelled run ends in the same window."""
import queue
from unittest.mock import MagicMock

import pytest

from mo2_vortex_bridge import collection_gui, transfer_gui
from mo2_vortex_bridge.completion_window import segments_text
from mo2_vortex_bridge.logging_setup import finish_run, start_run
from mo2_vortex_bridge.user_notifications import user_note


@pytest.fixture
def shown(monkeypatch):
    windows = []
    for module in (transfer_gui, collection_gui):
        monkeypatch.setattr(module, "show_completion_window",
                            lambda _parent, _t, title, segments, log_dir: windows.append(
                                (title, segments_text(segments), log_dir)))
        monkeypatch.setattr(module, "offer_target_manager_launch", lambda *_args: windows.append("start question"),
                            raising=False)
        monkeypatch.setattr(module, "close_manager_from_guard_error", lambda *_args, **_kwargs: (False, False))
        monkeypatch.setattr(module, "messagebox", MagicMock())
    return windows


@pytest.fixture
def run_dir(tmp_path):
    context = start_run(tmp_path, operation="test")
    context.logger.info("note", extra=user_note("user_note_rules_global"))
    finish_run(context, "success")
    return context.run_dir


def _drain(cls, message):
    panel = MagicMock()
    panel._t = lambda key, **_values: key
    panel._last_transfer_options = {"source_manager": "MO2", "target_manager": "Vortex"}
    panel._last_step_position = None
    panel.messages = queue.Queue()
    panel.messages.put(message)
    for name in ("_show_transfer_completion", "_completion_facts", "_describe_transfer_issue", "_show_completion",
                 "_format_profile_result"):
        if hasattr(cls, name):
            setattr(panel, name, getattr(cls, name).__get__(panel))
    if hasattr(cls, "_format_result"):
        panel._format_result = cls._format_result
    panel._offer_manager_launch = lambda _result: None
    cls._drain(panel)


def test_profile_transfer_shows_notes_and_asks_afterwards(shown, run_dir):
    _drain(transfer_gui.ProfileTransferDialog,
           ("transfer_complete", {"status": "created", "targetProfile": "Main", "matchedMods": 3}, str(run_dir)))
    (_title, text, log_dir), question = shown
    assert text.startswith("transfer_status_created\ntransfer_direction MO2 → Vortex\ncollection_target Main")
    assert "user_notification_notice\n- " in text and "WARNING" not in text
    assert log_dir == str(run_dir) and question == "start question"


def test_profile_transfer_error_and_unsafe_cancellation(shown, run_dir):
    _drain(transfer_gui.ProfileTransferDialog, ("transfer_error", "disk full", str(run_dir)))
    _drain(transfer_gui.ProfileTransferDialog, ("transfer_cancelled", False, "BACKUP", "locked", str(run_dir)))
    _drain(transfer_gui.ProfileTransferDialog, ("transfer_cancelled", True, "BACKUP", ""))
    assert len(shown) == 2, "a clean cancellation needs no window"
    assert "import_notice_error_label (1)\n- disk full" in shown[0][1] and "BACKUP" in shown[1][1]


@pytest.mark.parametrize("operation, result", [
    ("import", {"destination": "Vortex Profile", "modsInProfile": 3}),
    ("export", {"destination": "Package", "mods": 3}),
    ("wabbajack-import", {"destination": "MO2", "list": "List"}),
])
def test_collections_and_wabbajack_show_notes(shown, run_dir, operation, result):
    _drain(collection_gui.CollectionTransferPanel, ("done", operation, result, run_dir))
    assert len(shown) == 1 and "user_notification_notice\n- " in shown[0][1]


def test_collection_error_and_unsafe_cancellation(shown, run_dir):
    _drain(collection_gui.CollectionTransferPanel, ("error", "disk full", run_dir))
    _drain(collection_gui.CollectionTransferPanel, ("cancelled", "import", run_dir, False, "BACKUP — locked"))
    _drain(collection_gui.CollectionTransferPanel, ("cancelled", "import", run_dir, True, "BACKUP"))
    assert len(shown) == 2
    assert "- disk full" in shown[0][1] and "BACKUP" in shown[1][1]
