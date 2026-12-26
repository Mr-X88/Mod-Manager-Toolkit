# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from mo2_vortex_bridge.localization_quality import format_fields
from mo2_vortex_bridge import manager_dialogs, vortex_direct
from mo2_vortex_bridge.manager_dialogs import (
    close_manager_from_guard_error, manager_prompt_text, normalize_manager_names, request_manager_close,
    request_manager_close_async, required_managers_for_transfer,
)


class ManagerClosePromptTests(unittest.TestCase):
    def test_prompt_names_only_the_single_detected_manager(self):
        translations = {
            "manager_close_prompt_single": "{manager} ist noch geöffnet. Soll {manager} geschlossen werden?",
            "manager_close_prompt_multiple": "{managers} sind noch geöffnet. Sollen beide geschlossen werden?",
            "manager_close_joiner": " und ",
        }
        translate = lambda key: translations[key]
        self.assertEqual(
            manager_prompt_text(["MO2"], translate),
            "MO2 ist noch geöffnet. Soll MO2 geschlossen werden?",
        )
        self.assertEqual(
            manager_prompt_text(["Vortex"], translate),
            "Vortex ist noch geöffnet. Soll Vortex geschlossen werden?",
        )

    def test_both_managers_have_stable_mo2_then_vortex_order(self):
        translations = {
            "manager_close_prompt_single": "{manager} ist noch geöffnet. Soll {manager} geschlossen werden?",
            "manager_close_prompt_multiple": "{managers} sind noch geöffnet. Sollen beide geschlossen werden?",
            "manager_close_joiner": " und ",
        }
        self.assertEqual(normalize_manager_names(["Vortex", "MO2"]), ["MO2", "Vortex"])
        self.assertEqual(
            manager_prompt_text(["Vortex", "MO2"], lambda key: translations[key]),
            "MO2 und Vortex sind noch geöffnet. Sollen beide geschlossen werden?",
        )

    def test_english_multiple_manager_prompt_uses_english_joiner(self):
        translations = {
            "manager_close_prompt_multiple": "{managers} are still open. Should both be closed?",
            "manager_close_joiner": " and ",
        }
        self.assertEqual(
            manager_prompt_text(["MO2", "Vortex"], lambda key: translations[key]),
            "MO2 and Vortex are still open. Should both be closed?",
        )

    def test_required_managers_match_the_actual_transfer_workflow(self):
        self.assertEqual(required_managers_for_transfer("MO2", "MO2"), ("MO2",))
        self.assertEqual(required_managers_for_transfer("Vortex", "Vortex"), ("Vortex",))
        self.assertEqual(required_managers_for_transfer("MO2", "Vortex"), ("MO2", "Vortex"))
        self.assertEqual(required_managers_for_transfer("Vortex", "MO2"), ("MO2", "Vortex"))
        # A handoff package does not access the destination Vortex database.
        self.assertEqual(
            required_managers_for_transfer("MO2", "Vortex", direct_vortex=False), ("MO2",),
        )

    def test_close_only_sends_wm_close_to_approved_manager(self):
        initial = [("Vortex", 23308), ("MO2", 1776)]
        with patch.object(vortex_direct, "find_running_mod_manager_processes", side_effect=[initial, []]), \
             patch.object(vortex_direct, "_post_windows_close_to_pids") as close_windows:
            remaining = vortex_direct.close_running_mod_managers(
                platform_name="nt", manager_names=("MO2",), timeout=1.0,
            )
        self.assertEqual(remaining, [])
        close_windows.assert_called_once_with({1776})

    def test_backend_guard_can_require_only_one_manager(self):
        with patch.object(vortex_direct, "find_running_mod_managers", return_value=["Vortex"]):
            # Vortex being open is irrelevant to an MO2-only operation.
            vortex_direct.ensure_mod_managers_closed(manager_names=("MO2",))
        with patch.object(vortex_direct, "find_running_mod_managers", return_value=["MO2"]):
            with self.assertRaisesRegex(vortex_direct.DirectVortexMigrationError, "MO2 is still open"):
                vortex_direct.ensure_mod_managers_closed(manager_names=("MO2",))

    def test_confirm_and_close_uses_yes_abort_dialog_and_only_detected_manager(self):
        status = SimpleNamespace(value="", set=lambda value: setattr(status, "value", value))
        parent = SimpleNamespace(update_idletasks=lambda: None)
        translations = {
            "manager_close_title": "Mod-Manager schließen",
            "manager_close_prompt_single": "{manager} ist noch geöffnet. Soll {manager} geschlossen werden?",
            "manager_close_prompt_multiple": "{managers} sind noch geöffnet. Sollen beide geschlossen werden?",
            "manager_close_joiner": " und ",
            "manager_close_yes": "Ja",
            "manager_close_cancel": "Abbrechen",
            "manager_close_closing": "Schließe {managers} kontrolliert.",
            "manager_close_still_running_mo2": "MO2 läuft noch.",
            "manager_close_still_running_vortex": "Vortex läuft noch.",
            "manager_close_closed": "{managers} geschlossen.",
            "manager_close_cancelled": "Abgebrochen.",
            "manager_close_detection_failed": "Fehler: {error}",
        }
        calls = {}
        def ask(_parent, title, prompt, yes, cancel):
            calls.update(title=title, prompt=prompt, yes=yes, cancel=cancel)
            return True
        with patch.object(manager_dialogs, "find_running_mod_managers", return_value=["Vortex", "MO2"]), \
             patch.object(manager_dialogs, "_show_centered_yes_cancel", side_effect=ask), \
             patch.object(manager_dialogs, "close_running_mod_managers", return_value=[]) as closer:
            result = manager_dialogs.confirm_and_close_running_mod_managers(
                parent, lambda key: translations[key], manager_names=("MO2",), status_var=status,
            )
        self.assertTrue(result)
        self.assertEqual(calls["prompt"], "MO2 ist noch geöffnet. Soll MO2 geschlossen werden?")
        self.assertEqual(calls["yes"], "Ja")
        self.assertEqual(calls["cancel"], "Abbrechen")
        closer.assert_called_once()
        self.assertEqual(closer.call_args.kwargs["manager_names"], ["MO2"])


    def test_request_manager_close_only_prompts_and_returns_approved_names(self):
        translations = {
            "manager_close_title": "Mod-Manager schließen",
            "manager_close_prompt_single": "{manager} ist noch geöffnet. Soll {manager} geschlossen werden?",
            "manager_close_prompt_multiple": "{managers} sind noch geöffnet. Sollen beide geschlossen werden?",
            "manager_close_joiner": " und ",
            "manager_close_yes": "Ja",
            "manager_close_cancel": "Abbrechen",
            "manager_close_closing": "Schließe {managers} kontrolliert.",
            "manager_close_cancelled": "Abgebrochen.",
            "manager_close_detection_failed": "Fehler: {error}",
        }
        status = SimpleNamespace(value="", set=lambda value: setattr(status, "value", value))
        with patch.object(manager_dialogs, "find_running_mod_managers", return_value=["Vortex", "MO2"]), \
             patch.object(manager_dialogs, "_show_centered_yes_cancel", return_value=True) as prompt, \
             patch.object(manager_dialogs, "close_running_mod_managers") as closer:
            approved = request_manager_close(
                SimpleNamespace(), lambda key: translations[key],
                manager_names=("MO2",), status_var=status,
            )
        self.assertEqual(approved, ["MO2"])
        self.assertEqual(status.value, "Schließe MO2 kontrolliert.")
        prompt.assert_called_once()
        closer.assert_not_called()

    def test_request_manager_close_returns_none_when_user_cancels(self):
        translations = {
            "manager_close_title": "Close manager",
            "manager_close_prompt_single": "{manager} is open. Close {manager}?",
            "manager_close_prompt_multiple": "{managers} are open.",
            "manager_close_joiner": " and ",
            "manager_close_yes": "Yes",
            "manager_close_cancel": "Cancel",
            "manager_close_cancelled": "Cancelled",
            "manager_close_detection_failed": "Error: {error}",
        }
        status = SimpleNamespace(value="", set=lambda value: setattr(status, "value", value))
        with patch.object(manager_dialogs, "find_running_mod_managers", return_value=["MO2"]), \
             patch.object(manager_dialogs, "_show_centered_yes_cancel", return_value=False):
            approved = request_manager_close(
                SimpleNamespace(), lambda key: translations[key], manager_names=("MO2",), status_var=status,
            )
        self.assertIsNone(approved)
        self.assertEqual(status.value, "Cancelled")

    def test_close_status_uses_the_localized_manager_joiner(self):
        status = SimpleNamespace(value="", set=lambda value: setattr(status, "value", value))
        parent = SimpleNamespace(update_idletasks=lambda: None)
        translations = {
            "manager_close_title": "Close mod manager",
            "manager_close_prompt_single": "{manager} is still open. Close {manager}?",
            "manager_close_prompt_multiple": "{managers} are still open. Close both?",
            "manager_close_joiner": " and ",
            "manager_close_yes": "Yes",
            "manager_close_cancel": "Cancel",
            "manager_close_closing": "Closing {managers}.",
            "manager_close_still_running_mo2": "MO2 is still open.",
            "manager_close_still_running_vortex": "Vortex is still open.",
            "manager_close_closed": "{managers} closed.",
            "manager_close_cancelled": "Cancelled.",
            "manager_close_detection_failed": "Error: {error}",
        }
        with patch.object(manager_dialogs, "find_running_mod_managers", return_value=["MO2", "Vortex"]), \
             patch.object(manager_dialogs, "_show_centered_yes_cancel", return_value=True), \
             patch.object(manager_dialogs, "close_running_mod_managers", return_value=[]):
            result = manager_dialogs.confirm_and_close_running_mod_managers(
                parent, lambda key: translations[key], manager_names=("MO2", "Vortex"), status_var=status,
            )
        self.assertTrue(result)
        self.assertEqual(status.value, "MO2 and Vortex closed.")

    def test_late_manager_guard_error_uses_yes_abort_dialog(self):
        status = SimpleNamespace(value="", set=lambda value: setattr(status, "value", value))
        parent = SimpleNamespace(update_idletasks=lambda: None)
        translations = {
            "manager_close_title": "Mod-Manager schließen",
            "manager_close_prompt_single": "{manager} ist noch geöffnet. Soll {manager} geschlossen werden?",
            "manager_close_prompt_multiple": "{managers} sind noch geöffnet. Sollen beide geschlossen werden?",
            "manager_close_joiner": " und ",
            "manager_close_yes": "Ja",
            "manager_close_cancel": "Abbrechen",
            "manager_close_closing": "Schließe {managers} kontrolliert.",
            "manager_close_still_running_mo2": "MO2 läuft noch.",
            "manager_close_still_running_vortex": "Vortex läuft noch.",
            "manager_close_closed": "{managers} geschlossen.",
            "manager_close_cancelled": "Abgebrochen.",
            "manager_close_detection_failed": "Fehler: {error}",
            "manager_close_retry": "Der Vorgang wurde sicher gestoppt. Bitte starte ihn erneut.",
        }
        with patch.object(manager_dialogs, "find_running_mod_managers", return_value=["MO2"]), \
             patch.object(manager_dialogs, "confirm_and_close_running_mod_managers", return_value=True) as confirm:
            handled, closed = close_manager_from_guard_error(
                parent, lambda key: translations[key],
                "MO2 is still open. Close MO2 completely, including background processes, and retry.",
                status_var=status,
            )
        self.assertTrue(handled)
        self.assertTrue(closed)
        self.assertEqual(status.value, translations["manager_close_retry"])
        confirm.assert_called_once()
        self.assertEqual(confirm.call_args.kwargs["manager_names"], ["MO2"])

    def test_non_manager_and_stale_lock_errors_keep_their_original_diagnostics(self):
        parent = SimpleNamespace(update_idletasks=lambda: None)
        translate = lambda key: key
        with patch.object(manager_dialogs, "find_running_mod_managers", return_value=[]), \
             patch.object(manager_dialogs, "confirm_and_close_running_mod_managers") as confirm:
            handled, closed = close_manager_from_guard_error(
                parent, translate, "Vortex state.v2 LOCK file is stale; Vortex is not currently running.",
            )
        self.assertFalse(handled)
        self.assertFalse(closed)
        confirm.assert_not_called()

        handled, closed = close_manager_from_guard_error(
            parent, translate, "The Vortex merge window closed, but a Vortex background process is still running.",
        )
        self.assertFalse(handled)
        self.assertFalse(closed)

    def test_async_manager_detection_runs_off_ui_and_uses_non_modal_prompt(self):
        import inspect
        import threading

        translations = {
            "manager_close_title": "Close mod manager",
            "manager_close_prompt_single": "{manager} is still open. Close {manager}?",
            "manager_close_prompt_multiple": "{managers} are still open.",
            "manager_close_joiner": " and ",
            "manager_close_yes": "Yes",
            "manager_close_cancel": "Cancel",
            "manager_close_closing": "Closing {managers}.",
            "manager_close_cancelled": "Cancelled",
            "manager_close_checking": "Checking",
        }
        scheduled = []
        parent = SimpleNamespace(
            after=lambda delay, callback: scheduled.append((delay, callback)),
            winfo_toplevel=lambda: None,
        )
        ui_thread = threading.current_thread()
        detector_threads = []
        prompts = []
        completed = []
        status = SimpleNamespace(value="", set=lambda value: setattr(status, "value", value))

        def detect():
            detector_threads.append(threading.current_thread())
            return ["MO2"]

        with patch.object(manager_dialogs, "find_running_mod_managers", side_effect=detect), \
             patch.object(manager_dialogs, "_show_centered_yes_cancel_async",
                          side_effect=lambda *args: prompts.append(args)):
            thread = request_manager_close_async(
                parent, lambda key: translations[key], manager_names=("MO2",),
                status_var=status, on_complete=completed.append, poll_interval_ms=10,
            )
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertIsNot(detector_threads[0], ui_thread)
            self.assertEqual(status.value, "Checking")
            self.assertTrue(scheduled)
            scheduled.pop(0)[1]()

        self.assertEqual(len(prompts), 1)
        self.assertEqual(completed, [])
        # The async prompt's final argument is its non-blocking decision callback.
        prompts[0][-1](True)
        self.assertEqual(completed, [["MO2"]])
        self.assertIn("MO2", status.value)

        prompt_source = inspect.getsource(manager_dialogs._show_centered_yes_cancel_async)
        self.assertNotIn("dialog.grab_set(", prompt_source)
        self.assertNotIn("dialog.wait_window(", prompt_source)

    def test_manager_dialog_strings_are_loaded_from_translation_section(self):
        import json
        from pathlib import Path
        from mo2_vortex_bridge.gui import _load_language_files

        language_root = Path(__file__).resolve().parents[1] / "languages"
        languages = _load_language_files(language_root)
        required_keys = {
            "manager_close_title", "manager_close_prompt_single", "manager_close_prompt_multiple",
            "manager_close_joiner", "manager_close_yes", "manager_close_cancel",
            "manager_close_closing", "manager_close_still_running_mo2",
            "manager_close_still_running_vortex", "manager_close_closed", "manager_close_cancelled",
            "manager_close_detection_failed", "manager_close_checking",
        }
        for code, language in languages.items():
            self.assertTrue(required_keys.issubset(language["translations"]), code)
        german = languages["de"]["translations"]
        project_root = Path(__file__).resolve().parents[1]
        worklist = json.loads((project_root / "localization" / "worklists" / "LOCALIZATION_UI_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        entries = {entry["key"]: entry for entry in worklist["entries"]}
        archived = {key: entry.get("previous_values", {}) for key, entry in entries.items()}
        self.assertEqual(
            archived["manager_close_prompt_single"]["de"],
            "{manager} ist noch geöffnet. Soll {manager} geschlossen werden?",
        )
        self.assertEqual(archived["manager_close_yes"]["de"], "Ja")
        self.assertEqual(archived["manager_close_cancel"]["de"], "Abbrechen")
        self.assertEqual(archived["manager_close_joiner"]["de"], " und ")
        # The German texts are translated; no worklist placeholder may be left.
        for key in required_keys:
            self.assertTrue(german[key].strip(), key)
            self.assertNotEqual(german[key], entries[key]["placeholder"], key)
            self.assertEqual(format_fields(german[key]), set(entries[key]["format_fields"]), key)



if __name__ == "__main__":
    unittest.main()
