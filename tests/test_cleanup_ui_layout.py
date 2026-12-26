# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import ast
import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
GUI_SOURCE = ROOT / "src" / "mo2_vortex_bridge" / "gui.py"


def _cleanup_builder() -> ast.FunctionDef:
    tree = ast.parse(GUI_SOURCE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_build_cleanup_tab":
            return node
    raise AssertionError("_build_cleanup_tab() was not found")


def _translation_key(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return None
    if node.func.attr != "_t" or not node.args:
        return None
    value = node.args[0]
    return value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else None


class CleanupUiLayoutTests(unittest.TestCase):
    def test_manager_actions_and_game_folder_cleanup_have_separate_groups(self):
        function = _cleanup_builder()
        label_frames: dict[str, str] = {}
        checkboxes: dict[str, str] = {}
        separator_found = False

        for node in ast.walk(function):
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
                continue
            call = node.value
            if not isinstance(call.func, ast.Attribute):
                continue
            variable_name = None
            for target in node.targets:
                if isinstance(target, ast.Name):
                    variable_name = target.id
                    break
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Attribute)
                    and target.value.attr == "_cleanup_widgets"
                    and isinstance(target.slice, ast.Constant)
                    and isinstance(target.slice.value, str)
                ):
                    variable_name = target.slice.value
                    break
            if variable_name is None:
                continue
            if call.func.attr == "LabelFrame" and call.args:
                parent = call.args[0]
                heading = next((kw.value for kw in call.keywords if kw.arg == "text"), None)
                if isinstance(parent, ast.Name) and parent.id == "options":
                    label_frames[variable_name] = _translation_key(heading) or ""
            elif call.func.attr == "Checkbutton" and call.args:
                parent = call.args[0]
                text_kw = next((kw.value for kw in call.keywords if kw.arg == "text"), None)
                if isinstance(parent, ast.Name):
                    checkboxes[variable_name] = parent.id
            elif call.func.attr == "Separator" and call.args:
                parent = call.args[0]
                if isinstance(parent, ast.Name) and parent.id == "options":
                    separator_found = True

        self.assertEqual(label_frames.get("manager_group"), "cleanup_modmanager_group")
        self.assertEqual(label_frames.get("gamefolder_group"), "cleanup_gamefolder_group")
        self.assertEqual(
            {key: checkboxes.get(key) for key in (
                "mode_uninstalled", "mode_disabled", "mode_all", "mode_archives_uninstalled", "game_category",
            )},
            {
                "mode_uninstalled": "manager_group",
                "mode_disabled": "manager_group",
                "mode_all": "manager_group",
                "mode_archives_uninstalled": "manager_group",
                "game_category": "manager_group",
            },
        )
        self.assertEqual(checkboxes.get("gamefolder"), "gamefolder_group")
        self.assertTrue(separator_found, "A visible divider must separate the two cleanup groups")

    def test_cleanup_group_titles_exist_in_english_and_german(self):
        expected = {
            "en": ("Clean Modmanager", "Clean game folder", "⚠ Delete a game category"),
            "de": ("Mod-Manager bereinigen", "Spieleordner bereinigen", "⚠ Spielkategorie löschen"),
        }
        ui_worklist = json.loads((ROOT / "localization" / "worklists" / "LOCALIZATION_UI_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        archived = {entry["key"]: entry.get("previous_values", {}) for entry in ui_worklist["entries"]}
        for language, (manager_title, game_folder_title, game_category_text) in expected.items():
            with self.subTest(language=language):
                payload = json.loads((ROOT / "languages" / f"{language}.json").read_text(encoding="utf-8"))
                translations = payload["translations"]
                if language == "de":
                    original_values = {key: values.get(language) for key, values in archived.items()}
                    self.assertEqual(original_values["cleanup_modmanager_group"], manager_title)
                    self.assertEqual(original_values["cleanup_gamefolder_group"], game_folder_title)
                    self.assertEqual(original_values["cleanup_game_category_option"], game_category_text)
                    for key, expected_value in (
                        ("cleanup_modmanager_group", manager_title),
                        ("cleanup_gamefolder_group", game_folder_title),
                        ("cleanup_game_category_option", game_category_text),
                    ):
                        value = translations[key]
                        if isinstance(value, str) and value.startswith("[[UITEXT_"):
                            # This locale has a registered placeholder; the
                            # original German wording remains preserved in the
                            # localization worklist until restoration/translation.
                            self.assertIn(value, {
                                entry["placeholder"] for entry in ui_worklist["entries"]
                                if entry.get("key") == key
                            })
                        else:
                            self.assertEqual(value, expected_value)
                else:
                    self.assertEqual(translations["cleanup_modmanager_group"], manager_title)
                    self.assertEqual(translations["cleanup_gamefolder_group"], game_folder_title)
                    self.assertEqual(translations["cleanup_game_category_option"], game_category_text)
                self.assertIn("cleanup_mo2_game_category_confirm_message", translations)
                self.assertIn("cleanup_mo2_game_category_done_message", translations)


if __name__ == "__main__":
    unittest.main()
