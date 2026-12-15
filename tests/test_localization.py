# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import hashlib
import unittest

from mo2_vortex_bridge.localization import (
    configure_localization, set_language, translate_source_text,
)


class LocalizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.source = "Kein Skyrim-Installationsordner ausgewählt."
        key = "legacy_source_" + hashlib.sha1(self.source.encode("utf-8")).hexdigest()[:20]
        configure_localization({
            "en": {"translations": {key: "No Skyrim installation folder is selected."}},
            "de": {"translations": {key: self.source}},
        }, "en")

    def tearDown(self) -> None:
        configure_localization({}, "en")

    def test_english_is_the_default(self) -> None:
        self.assertEqual(translate_source_text(self.source), "No Skyrim installation folder is selected.")

    def test_german_uses_the_de_catalogue(self) -> None:
        set_language("de")
        self.assertEqual(translate_source_text(self.source), self.source)

    def test_unknown_language_falls_back_to_english(self) -> None:
        set_language("fr")
        self.assertEqual(translate_source_text(self.source), "No Skyrim installation folder is selected.")


    def test_pyinstaller_language_directory_uses_internal_bundle_root(self) -> None:
        import shutil
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        import mo2_vortex_bridge.gui as gui

        source_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            temporary_root = Path(temporary)
            bundle_root = temporary_root / "_internal"
            app_root = temporary_root / "Mod Manager Toolkit"
            app_root.mkdir()
            shutil.copytree(source_root / "languages", bundle_root / "languages")
            # An empty same-named folder beside the EXE must not shadow the
            # catalogs that PyInstaller placed under sys._MEIPASS.
            (app_root / "languages").mkdir()

            with (
                patch.object(gui.sys, "frozen", True, create=True),
                patch.object(gui.sys, "_MEIPASS", str(bundle_root), create=True),
                patch.object(gui, "_project_root", return_value=app_root),
            ):
                language_dir = gui._language_directory()
                self.assertEqual(language_dir, bundle_root / "languages")
                catalogs = gui._load_language_files(language_dir)

            self.assertEqual(
                catalogs["en"]["translations"]["tab_profile_transfer"],
                "Profile Transfer",
            )
            self.assertEqual(
                catalogs["de"]["translations"]["tab_profile_transfer"],
                "Profilübertragung",
            )
            self.assertEqual(
                catalogs["en"]["translations"]["matching_filter_name"],
                "Name",
            )

    def test_all_source_templates_have_english_and_german_catalogue_entries(self) -> None:
        import ast
        import json
        from pathlib import Path

        project_root = Path(__file__).resolve().parents[1]
        en = json.loads((project_root / "languages" / "en.json").read_text(encoding="utf-8"))["translations"]
        de = json.loads((project_root / "languages" / "de.json").read_text(encoding="utf-8"))["translations"]
        missing = []
        for source_file in (project_root / "src" / "mo2_vortex_bridge").glob("*.py"):
            tree = ast.parse(source_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                function_name = (node.func.id if isinstance(node.func, ast.Name)
                                 else getattr(node.func, "attr", ""))
                if function_name not in {"_tr_source", "translate_source_text"}:
                    continue
                template_node = node.args[0]
                if not isinstance(template_node, ast.Constant) or not isinstance(template_node.value, str):
                    continue
                key = "legacy_source_" + hashlib.sha1(template_node.value.encode("utf-8")).hexdigest()[:20]
                if key not in en or key not in de:
                    missing.append(f"{source_file.name}:{node.lineno}:{template_node.value}")
        self.assertEqual(missing, [], "Missing localization catalogue entries: " + "; ".join(missing))

    def test_hpatchz_current_file_phase_is_translated_at_operation_time(self) -> None:
        import json
        from pathlib import Path
        from mo2_vortex_bridge.skyrim_patch_sources import _HPATCHZ_PROGRESS_PHASE

        project_root = Path(__file__).resolve().parents[1]
        en = json.loads((project_root / "languages" / "en.json").read_text(encoding="utf-8"))["translations"]
        de = json.loads((project_root / "languages" / "de.json").read_text(encoding="utf-8"))["translations"]
        configure_localization({"en": {"translations": en}, "de": {"translations": de}}, "de")
        self.assertEqual(translate_source_text(_HPATCHZ_PROGRESS_PHASE), "Delta-Patch anwenden (SSEVSS / hpatchz; aktuelle Datei)")
        set_language("en")
        self.assertEqual(translate_source_text(_HPATCHZ_PROGRESS_PHASE), _HPATCHZ_PROGRESS_PHASE)

    def test_dynamic_values_and_format_specs_are_preserved(self) -> None:
        set_language("en")
        self.assertEqual(
            translate_source_text("SSEVSS-Quellprüfung: {count:.1f} GiB", count=2.5),
            "SSEVSS-Quellprüfung: 2.5 GiB",
        )


if __name__ == "__main__":
    unittest.main()
