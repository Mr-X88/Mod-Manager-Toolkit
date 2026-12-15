# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import inspect
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from mo2_vortex_bridge.gui import VortexTransferApp


class FakeVariable:
    def __init__(self, value=False):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeGridWidget:
    def __init__(self):
        self.visible = True
        self.grid_calls = 0
        self.grid_remove_calls = 0

    def grid(self):
        self.visible = True
        self.grid_calls += 1

    def grid_remove(self):
        self.visible = False
        self.grid_remove_calls += 1

    def configure(self, **kwargs):
        current = getattr(self, "configured", {})
        current.update(kwargs)
        self.configured = current


class CleanupUiVisibilityTests(unittest.TestCase):
    def make_app(self, *, modes=None, gamefolder=False):
        mode_vars = {
            key: FakeVariable(bool((modes or {}).get(key, False)))
            for key in ("uninstalled", "disabled", "all", "uninstalled_archives")
        }
        keys = (
            "source_group", "mode_archives_uninstalled", "game_category", "manager_combo",
            "gamefolder_description", "gamefolder_path_label",
            "gamefolder_entry", "browse_gamefolder", "detect_gamefolder",
            "gamefolder_detection_note", "open_rules", "gamefolder_detection_status",
        )
        return SimpleNamespace(
            cleanup_mode_vars=mode_vars,
            cleanup_manager_var=FakeVariable("MO2"),
            cleanup_game_category_var=FakeVariable(False),
            _t=lambda key: key,
            cleanup_gamefolder_var=FakeVariable(gamefolder),
            _cleanup_widgets={key: FakeGridWidget() for key in keys},
        )

    def test_manager_selection_is_hidden_until_any_manager_mode_is_selected(self):
        app = self.make_app()
        VortexTransferApp._update_cleanup_option_visibility(app)
        self.assertFalse(app._cleanup_widgets["source_group"].visible)

        app.cleanup_mode_vars["uninstalled_archives"].set(True)
        VortexTransferApp._update_cleanup_option_visibility(app)
        self.assertTrue(app._cleanup_widgets["source_group"].visible)

    def test_game_category_checkbox_reveals_manager_selection_and_keeps_manager_selectable(self):
        app = self.make_app()
        app.cleanup_game_category_var.set(True)
        VortexTransferApp._update_cleanup_option_visibility(app)
        self.assertTrue(app._cleanup_widgets["source_group"].visible)
        self.assertEqual(app._cleanup_widgets["manager_combo"].configured["state"], "readonly")

    def test_archive_checkbox_keeps_archive_label_for_both_managers(self):
        app = self.make_app(modes={"uninstalled_archives": True})
        app._t = lambda key: key
        app._cleanup_widgets["mode_archives_uninstalled"].configure(
            text="cleanup_archives_uninstalled_option"
        )
        VortexTransferApp._update_cleanup_option_visibility(app)
        self.assertEqual(
            app._cleanup_widgets["mode_archives_uninstalled"].configured["text"],
            "cleanup_archives_uninstalled_option",
        )

        app.cleanup_manager_var.set("Vortex")
        VortexTransferApp._update_cleanup_option_visibility(app)
        self.assertEqual(
            app._cleanup_widgets["mode_archives_uninstalled"].configured["text"],
            "cleanup_archives_uninstalled_option",
        )

    def test_game_category_toggle_preserves_mo2_manager_and_excludes_other_cleanup_actions(self):
        app = self.make_app(modes={"uninstalled": True, "disabled": True})
        app.cleanup_gamefolder_var.set(True)
        app.cleanup_game_category_var.set(True)
        app._on_cleanup_manager_changed = Mock()
        app._update_cleanup_option_visibility = Mock()
        app._clear_cleanup_preview = Mock()

        VortexTransferApp._on_cleanup_game_category_changed(app)

        self.assertTrue(all(not variable.get() for variable in app.cleanup_mode_vars.values()))
        self.assertFalse(app.cleanup_gamefolder_var.get())
        self.assertEqual(app.cleanup_manager_var.get(), "MO2")
        app._on_cleanup_manager_changed.assert_called_once_with()

    def test_selecting_archive_cleanup_clears_game_category_mode(self):
        app = self.make_app(modes={"uninstalled_archives": True})
        app.cleanup_game_category_var.set(True)
        app._update_cleanup_option_visibility = Mock()
        app._clear_cleanup_preview = Mock()

        VortexTransferApp._on_cleanup_mode_changed(app, "uninstalled_archives")

        self.assertFalse(app.cleanup_game_category_var.get())

    def test_selected_game_category_uses_category_planner_not_archive_deletion_intent(self):
        app = self.make_app()
        app.cleanup_game_category_var.set(True)
        self.assertEqual(
            VortexTransferApp._selected_cleanup_operation(app),
            ("game_category", True),
        )

    def test_uninstalled_archive_cleanup_remains_archive_only_even_for_vortex(self):
        app = self.make_app(modes={"uninstalled_archives": True})
        app.cleanup_manager_var.set("Vortex")
        self.assertEqual(
            VortexTransferApp._selected_cleanup_operation(app),
            ("uninstalled_archives", False),
        )

    def test_game_folder_controls_are_hidden_until_game_folder_mode_is_selected(self):
        app = self.make_app()
        VortexTransferApp._update_cleanup_option_visibility(app)
        controls = [
            widget for key, widget in app._cleanup_widgets.items()
            if key not in {"source_group", "mode_archives_uninstalled", "game_category", "manager_combo"}
        ]
        self.assertTrue(all(not widget.visible for widget in controls))

        app.cleanup_gamefolder_var.set(True)
        VortexTransferApp._update_cleanup_option_visibility(app)
        self.assertTrue(all(widget.visible for widget in controls))
        self.assertFalse(app._cleanup_widgets["source_group"].visible)

    def test_game_folder_detection_starts_only_after_mode_is_enabled(self):
        app = self.make_app(gamefolder=True)
        app.cleanup_gamefolder_detected_count = None
        app._update_cleanup_option_visibility = Mock()
        app._clear_cleanup_preview = Mock()
        app._start_cleanup_gamefolder_detection = Mock()

        VortexTransferApp._on_cleanup_gamefolder_changed(app)
        app._start_cleanup_gamefolder_detection.assert_called_once_with()

    def test_game_folder_detection_is_not_started_again_after_initial_scan(self):
        app = self.make_app(gamefolder=True)
        app.cleanup_gamefolder_detected_count = 0
        app._update_cleanup_option_visibility = Mock()
        app._clear_cleanup_preview = Mock()
        app._start_cleanup_gamefolder_detection = Mock()

        VortexTransferApp._on_cleanup_gamefolder_changed(app)
        app._start_cleanup_gamefolder_detection.assert_not_called()

    def test_game_folder_controls_are_not_scanned_automatically_during_tab_build(self):
        source = inspect.getsource(VortexTransferApp._build_cleanup_tab)
        self.assertNotIn("self.after(350, self._start_cleanup_gamefolder_detection)", source)


if __name__ == "__main__":
    unittest.main()
