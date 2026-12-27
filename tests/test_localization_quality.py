# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.localization_quality import (
    DuplicateLanguageKeyError,
    audit_language_directory,
    discover_active_translation_keys,
    format_fields,
    load_language_json,
    NON_PLACEHOLDER_TRANSLATED_KEYS,
    NON_TRANSLATABLE_DISPLAY_NAME_KEYS,
    NON_TRANSLATABLE_EXACT_KEYS_BY_LOCALE,
    TRANSLATABLE_DISPLAY_NAME_TERMS,
    display_name_is_valid,
)


class LocalizationQualityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.project_root = Path(__file__).resolve().parents[1]
        self.language_dir = self.project_root / "languages"

    def test_language_files_are_valid_unique_json_objects(self) -> None:
        files = sorted(self.language_dir.glob("*.json"))
        self.assertEqual(len(files), 20)
        for path in files:
            with self.subTest(language=path.stem):
                data = load_language_json(path)
                self.assertIsInstance(data, dict)
                self.assertIsInstance(data.get("translations"), dict)

    def test_translation_strings_are_nested_under_translations(self) -> None:
        metadata = {"language_name", "locale", "fallback_language", "translations"}
        for path in sorted(self.language_dir.glob("*.json")):
            with self.subTest(language=path.stem):
                data = load_language_json(path)
                stray = [
                    key for key, value in data.items()
                    if key not in metadata and isinstance(value, str)
                ]
                self.assertEqual(stray, [], f"Translation keys outside translations in {path.name}: {stray}")

    def test_english_and_german_are_complete_against_each_other(self) -> None:
        en = load_language_json(self.language_dir / "en.json")["translations"]
        de = load_language_json(self.language_dir / "de.json")["translations"]
        self.assertEqual(set(en), set(de))

    def test_all_twenty_languages_are_included_in_the_active_ui_audit(self) -> None:
        report = audit_language_directory(self.language_dir, self.project_root)
        self.assertEqual(report["language_count"], 20)
        self.assertGreater(report["active_key_count"], 700)
        self.assertEqual(set(report["languages"]), {
            "ar", "arz", "bn", "de", "en", "es", "fr", "ha", "hi", "id",
            "ja", "mr", "pcm", "pt", "ru", "sw", "te", "ur", "vi", "zh",
        })
        # The report deliberately exposes incomplete locales instead of silently
        # treating the English fallback as a completed translation.
        for code, item in report["languages"].items():
            if code != "en":
                self.assertIn("missing_keys", item)
                self.assertIn("untranslated_english", item)
                self.assertIn("placeholder_mismatches", item)

    def test_source_discovery_includes_static_and_dynamic_messages(self) -> None:
        discovered = discover_active_translation_keys(self.project_root)
        self.assertGreater(len(discovered["static_keys"]), 400)
        self.assertGreater(len(discovered["dynamic_keys"]), 250)
        self.assertEqual(discovered["keys"], discovered["static_keys"] | discovered["dynamic_keys"])
        self.assertEqual(discovered["parse_errors"], {})
        self.assertEqual(discovered["dynamic_calls"], 0, discovered["dynamic_sites"])

    def test_existing_translation_values_keep_exact_format_placeholders(self) -> None:
        en = load_language_json(self.language_dir / "en.json")["translations"]
        worklist_path = self.project_root / "localization" / "worklists" / "LOCALIZATION_LONG_TEXT_WORKLIST.json"
        worklist = json.loads(worklist_path.read_text(encoding="utf-8"))
        ui_worklist = json.loads((self.project_root / "localization" / "worklists" / "LOCALIZATION_UI_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        reserved = {entry["key"]: entry["placeholder"] for entry in worklist["entries"]}
        reserved.update({entry["key"]: entry["placeholder"] for entry in ui_worklist["entries"]})
        for path in sorted(self.language_dir.glob("*.json")):
            if path.stem == "en":
                continue
            trans = load_language_json(path)["translations"]
            for key in set(en) & set(trans):
                with self.subTest(language=path.stem, key=key):
                    if path.stem != "en" and reserved.get(key) == trans[key]:
                        continue
                    self.assertNotEqual(format_fields(trans[key]), {"<invalid-format-string>"})
                    self.assertEqual(format_fields(trans[key]), format_fields(en[key]))

    def test_each_long_text_has_its_own_registered_placeholder_and_preserved_source(self) -> None:
        worklist = json.loads((self.project_root / "localization" / "worklists" / "LOCALIZATION_LONG_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        en = load_language_json(self.language_dir / "en.json")["translations"]
        self.assertEqual(worklist["entry_count"], len(worklist["entries"]))
        self.assertGreaterEqual(worklist["entry_count"], 50)
        keys = [entry["key"] for entry in worklist["entries"]]
        tokens = [entry["placeholder"] for entry in worklist["entries"]]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(len(tokens), len(set(tokens)))
        for entry in worklist["entries"]:
            with self.subTest(key=entry["key"]):
                self.assertEqual(en[entry["key"]], entry["source_en"])
                self.assertRegex(entry["placeholder"], r"^\[\[LONGTEXT_\d{3,}_[A-Z0-9_]+\]\]$")
                self.assertIn("format_fields", entry)
                previous = entry["previous_values"]
                for locale, old_value in previous.items():
                    self.assertIsInstance(old_value, str)
                for path in sorted(self.language_dir.glob("*.json")):
                    if path.stem == "en":
                        continue
                    translations = load_language_json(path)["translations"]
                    actual = translations.get(entry["key"])
                    if actual == entry["placeholder"]:
                        continue
                    self.assertIsInstance(actual, str, path.stem)
                    english_value = load_language_json(self.language_dir / "en.json")["translations"][entry["key"]]
                    self.assertEqual(format_fields(actual), format_fields(english_value), path.stem)

    def test_long_text_worklist_is_reported_as_reserved_not_as_format_mismatch(self) -> None:
        report = audit_language_directory(self.language_dir, self.project_root)
        self.assertIsNone(report["long_text_worklist_error"])
        ui_worklist = json.loads((self.project_root / "localization" / "worklists" / "LOCALIZATION_UI_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        long_worklist = json.loads((self.project_root / "localization" / "worklists" / "LOCALIZATION_LONG_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        self.assertEqual(report["long_text_placeholder_count"], len(long_worklist["entries"]))
        self.assertEqual(report["ui_text_placeholder_count"], len(ui_worklist["entries"]))
        self.assertEqual(report["total_registered_placeholder_count"], len(ui_worklist["entries"]) + len(long_worklist["entries"]))
        self.assertEqual(report["unreserved_english_catalog_keys"], [])
        self.assertIsNone(report["ui_text_worklist_error"])
        for code, item in report["languages"].items():
            if code == "en":
                continue
            actual = load_language_json(self.language_dir / f"{code}.json")["translations"]
            actual_reserved = sum(
                1 for value in actual.values()
                if isinstance(value, str) and (value.startswith("[[LONGTEXT_") or value.startswith("[[UITEXT_"))
            )
            self.assertEqual(
                len(item["reserved_long_text_placeholders"]) + len(item["reserved_ui_text_placeholders"]),
                actual_reserved, code
            )
            self.assertLessEqual(len(item["reserved_long_text_placeholders"]), len(long_worklist["entries"]))
            self.assertLessEqual(len(item["reserved_ui_text_placeholders"]), len(ui_worklist["entries"]))
            self.assertEqual(item["ui_text_placeholder_mismatches"], [], code)
            self.assertEqual(item["brand_value_mismatches"], [], code)
            self.assertEqual(item["non_translatable_display_name_mismatches"], [], code)
            self.assertEqual(item["long_text_placeholder_mismatches"], [], code)
            self.assertEqual(item["unregistered_long_text_placeholders"], [], code)

    def test_every_catalog_ui_key_has_a_unique_placeholder_in_every_non_english_locale(self) -> None:
        en = load_language_json(self.language_dir / "en.json")["translations"]
        long_worklist = json.loads((self.project_root / "localization" / "worklists" / "LOCALIZATION_LONG_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        ui_worklist = json.loads((self.project_root / "localization" / "worklists" / "LOCALIZATION_UI_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        long_entries = {entry["key"]: entry for entry in long_worklist["entries"]}
        ui_entries = {entry["key"]: entry for entry in ui_worklist["entries"]}
        brand_keys = {"window_title", "app_title", "error_title"}
        self.assertEqual(set(long_entries) & set(ui_entries), set())
        self.assertTrue(NON_TRANSLATABLE_DISPLAY_NAME_KEYS.isdisjoint(ui_entries))
        self.assertEqual(
            set(long_entries) | set(ui_entries) | brand_keys | NON_TRANSLATABLE_DISPLAY_NAME_KEYS
            | NON_PLACEHOLDER_TRANSLATED_KEYS,
            set(en),
        )
        tokens = [entry["placeholder"] for entry in [*long_entries.values(), *ui_entries.values()]]
        self.assertEqual(len(tokens), len(set(tokens)))
        for path in sorted(self.language_dir.glob("*.json")):
            if path.stem == "en":
                continue
            trans = load_language_json(path)["translations"]
            self.assertEqual(set(trans), set(en), path.stem)
            for key, entry in {**long_entries, **ui_entries}.items():
                with self.subTest(language=path.stem, key=key):
                    self.assertIn(path.stem, entry["previous_values"] | {locale: "" for locale in entry.get("previously_missing_locales", [])})
                    if trans[key] == entry["placeholder"]:
                        continue
                    self.assertEqual(format_fields(trans[key]), format_fields(en[key]), f"{path.stem}:{key}")
            for key in brand_keys:
                self.assertEqual(trans[key], en[key], f"Product brand must remain intact in {path.stem}: {key}")

    def test_ui_placeholder_worklist_preserves_every_previous_value_or_missing_state(self) -> None:
        worklist = json.loads((self.project_root / "localization" / "worklists" / "LOCALIZATION_UI_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        self.assertEqual(worklist["ui_text_placeholder_count"], len(worklist["entries"]))
        self.assertGreater(worklist["ui_text_placeholder_count"], 1000)
        english = load_language_json(self.language_dir / "en.json")["translations"]
        for entry in worklist["entries"]:
            with self.subTest(key=entry["key"]):
                self.assertRegex(entry["placeholder"], r"^\[\[UITEXT_\d{4,}_[A-Z0-9_]+\]\]$")
                self.assertEqual(entry["source_en"], english[entry["key"]])
                self.assertEqual(set(entry["previous_values"]) | set(entry["previously_missing_locales"]), set(worklist["locales"]))

        retired = worklist["non_translatable_display_name_entries"]
        self.assertEqual({entry["key"] for entry in retired}, NON_TRANSLATABLE_DISPLAY_NAME_KEYS)
        self.assertEqual(set(worklist["non_translatable_display_name_keys"]), NON_TRANSLATABLE_DISPLAY_NAME_KEYS)
        for entry in retired:
            with self.subTest(retired_key=entry["key"]):
                self.assertEqual(entry["source_en"], english[entry["key"]])
                self.assertRegex(entry["placeholder"], r"^\[\[UITEXT_\d{4,}_[A-Z0-9_]+\]\]$")
                self.assertEqual(set(entry["previous_values"]) | set(entry["previously_missing_locales"]), set(worklist["locales"]))

    def test_display_names_are_english_or_a_valid_translation(self) -> None:
        english = load_language_json(self.language_dir / "en.json")["translations"]
        report = audit_language_directory(self.language_dir, self.project_root)
        self.assertEqual(set(report["non_translatable_display_name_keys"]), NON_TRANSLATABLE_DISPLAY_NAME_KEYS)
        for path in sorted(self.language_dir.glob("*.json")):
            if path.stem == "en":
                continue
            translations = load_language_json(path)["translations"]
            for key in NON_TRANSLATABLE_DISPLAY_NAME_KEYS:
                with self.subTest(language=path.stem, key=key):
                    self.assertTrue(display_name_is_valid(key, translations[key], english[key]), translations[key])
            self.assertEqual(report["languages"][path.stem]["non_translatable_display_name_mismatches"], [])

    def test_display_name_rule_allows_dlc_translations_and_protects_manager_names(self) -> None:
        english = load_language_json(self.language_dir / "en.json")["translations"]
        self.assertTrue(set(TRANSLATABLE_DISPLAY_NAME_TERMS) < NON_TRANSLATABLE_DISPLAY_NAME_KEYS)
        for key, terms in TRANSLATABLE_DISPLAY_NAME_TERMS.items():
            for term in terms:
                self.assertIn(term, english[key])
        check = lambda key, value: display_name_is_valid(key, value, english[key])
        for key in sorted(k for k in NON_TRANSLATABLE_DISPLAY_NAME_KEYS if k.startswith("info_dlc_")):
            with self.subTest(key=key):
                self.assertTrue(check(key, english[key]))
                self.assertTrue(check(key, "Translated title"))
                for invalid in ("", "  ", None, "[[UITEXT_0001_X]]"):
                    self.assertFalse(check(key, invalid))
        self.assertTrue(check("collection_source_mo2_profile", "MO2-Profil"))
        self.assertFalse(check("collection_source_mo2_profile", "Profil"))
        self.assertFalse(check("transfer_direction_vortex_to_mo2", "Vortex nach MO2"))

    def test_pending_placeholders_are_shown_in_english_and_never_as_tokens(self) -> None:
        from mo2_vortex_bridge.gui import _load_language_files
        english = load_language_json(self.language_dir / "en.json")["translations"]
        for code, payload in _load_language_files(self.language_dir).items():
            with self.subTest(language=code):
                texts = payload["translations"]
                self.assertEqual([k for k, v in texts.items() if v.startswith(("[[UITEXT_", "[[LONGTEXT_"))], [])
        with tempfile.TemporaryDirectory() as temp:
            for code, texts in {
                "en": {"no": "No", "yes": "Yes"},
                "xx": {"no": "[[UITEXT_0001_NO]]", "yes": "Ja", "gone": "[[LONGTEXT_001_GONE]]"},
            }.items():
                (Path(temp) / f"{code}.json").write_text(
                    json.dumps({"language_name": code, "translations": texts}), encoding="utf-8")
            loaded = _load_language_files(Path(temp))["xx"]
        self.assertEqual(loaded["translations"], {"no": "No", "yes": "Ja"})
        self.assertEqual(loaded["reserved_placeholders"], ["gone", "no"])
        self.assertIn("info_dlc_none", english)

    def test_every_language_translates_the_no_dlc_note(self) -> None:
        english = load_language_json(self.language_dir / "en.json")["translations"]["info_dlc_none"]
        for path in sorted(self.language_dir.glob("*.json")):
            if path.stem != "en":
                with self.subTest(language=path.stem):
                    value = load_language_json(path)["translations"]["info_dlc_none"]
                    self.assertTrue(value.strip() and not value.startswith("[["))
                    self.assertNotEqual(value, english)

    def test_pack_column_may_be_english_or_translated(self) -> None:
        key = "wj_column_pack_mods"
        english = load_language_json(self.language_dir / "en.json")["translations"][key]
        report = audit_language_directory(self.language_dir, self.project_root)
        for path in sorted(self.language_dir.glob("*.json")):
            if path.stem == "en":
                continue
            with self.subTest(language=path.stem):
                value = load_language_json(path)["translations"][key]
                self.assertTrue(value.strip())
                self.assertFalse(value.startswith("[["))
                self.assertNotIn(key, report["languages"][path.stem]["untranslated_english"])
        russian = load_language_json(self.language_dir / "ru.json")["translations"][key]
        self.assertNotEqual(russian, english)

    def test_duplicate_json_keys_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "duplicate.json"
            path.write_text('{"language_name":"X","translations":{"ok":"one","ok":"two"}}', encoding="utf-8")
            with self.assertRaises(DuplicateLanguageKeyError):
                load_language_json(path)

    def test_audit_reports_missing_keys_and_unchanged_english(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "en.json").write_text(
                json.dumps({"language_name": "English", "translations": {"hello": "Hello", "path": "File: {path}"}}),
                encoding="utf-8",
            )
            (folder / "xx.json").write_text(
                json.dumps({"language_name": "Test", "translations": {"hello": "Hello"}}),
                encoding="utf-8",
            )
            report = audit_language_directory(folder, project_root=Path(temp) / "no_source")
            item = report["languages"]["xx"]
            self.assertEqual(item["missing_keys"], ["path"])
            self.assertEqual(item["untranslated_english"], ["hello"])

    def test_audit_reports_placeholder_mismatches(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "en.json").write_text(
                json.dumps({"language_name": "English", "translations": {"message": "File: {path}"}}),
                encoding="utf-8",
            )
            (folder / "xx.json").write_text(
                json.dumps({"language_name": "Test", "translations": {"message": "Datei: {file}"}}),
                encoding="utf-8",
            )
            report = audit_language_directory(folder, project_root=Path(temp) / "no_source")
            self.assertEqual(report["languages"]["xx"]["placeholder_mismatches"], ["message"])

    def test_bilingual_technical_labels_keep_english_term_first(self) -> None:
        expected = {
            "matching_filter_archive_filename": "Archive file name",
            "matching_filter_nexus_mod_id": "Nexus Mod ID",
            "matching_filter_file_id": "Nexus File ID",
            "skyrim_vm_file_id": "File ID",
            "check_mod_name": "Mod name",
            "matching_filter_name": "Name",
            "matching_filter_name_version": "Name and version",
            "matching_filter_version": "Version",
            "check_archive": "Archive filename and format",
            "check_identifiers": "Nexus Mod ID",
            "transfer_vortex_game_id": "Vortex internal game ID",
            "skyrim_vm_file_version": "File name / version",
        }
        en = load_language_json(self.language_dir / "en.json")["translations"]
        ui_worklist = json.loads((self.project_root / "localization" / "worklists" / "LOCALIZATION_UI_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        long_worklist = json.loads((self.project_root / "localization" / "worklists" / "LOCALIZATION_LONG_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        entries = {entry["key"]: entry for entry in [*ui_worklist["entries"], *long_worklist["entries"]]}
        for key, english_term in expected.items():
            with self.subTest(key=key):
                self.assertTrue(str(en[key]).startswith(english_term))
                self.assertIn(key, entries)
                for locale in sorted(p.stem for p in self.language_dir.glob("*.json") if p.stem != "en"):
                    archived = entries[key].get("previous_values", {}).get(locale)
                    self.assertIsInstance(archived, str, f"Original {locale} value was not preserved for {key}")
                    self.assertTrue(archived.startswith(english_term))
                    if not (locale == "de" and key in {"matching_filter_name", "matching_filter_version"}):
                        self.assertIn(" / ", archived)

    def test_runtime_loader_recognizes_pending_placeholders_without_false_incomplete_warnings(self) -> None:
        from mo2_vortex_bridge.gui import _load_language_files
        loaded = _load_language_files(self.language_dir)
        report = audit_language_directory(self.language_dir, self.project_root)
        self.assertEqual(len(loaded), 20)
        for code, payload in loaded.items():
            with self.subTest(language=code):
                self.assertEqual(payload.get("missing_keys"), [])
                self.assertEqual(payload.get("untranslated_keys"), [])
                self.assertEqual(payload.get("placeholder_mismatches"), [])
                if code != "en":
                    actual = load_language_json(self.language_dir / f"{code}.json")["translations"]
                    expected_reserved = sum(
                        1 for key in actual
                        if isinstance(actual[key], str) and actual[key].startswith("[[LONGTEXT_") or
                        isinstance(actual[key], str) and actual[key].startswith("[[UITEXT_")
                    )
                    self.assertEqual(len(payload.get("reserved_placeholders", [])), expected_reserved)

    def test_wabbajack_translation_keys_have_english_and_reserved_locale_entries(self) -> None:
        import re
        import json

        source_keys: set[str] = set()
        for path in sorted((self.project_root / "src").rglob("*.py")):
            source_keys.update(re.findall(r"[\"'](wj_[a-z0-9_]+)[\"']", path.read_text(encoding="utf-8")))
        english = load_language_json(self.language_dir / "en.json")["translations"]
        ui_worklist = json.loads((self.project_root / "localization" / "worklists" / "LOCALIZATION_UI_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        tokens = {entry["key"]: entry["placeholder"] for entry in ui_worklist["entries"]}
        active_keys = discover_active_translation_keys(self.project_root)["keys"]
        translated_locales = {"de", "fr", "es", "pt", "ru", "ja", "zh", "ar", "hi", "vi", "id", "bn", "ur", "sw", "arz", "ha", "mr", "pcm", "te"}
        self.assertTrue(source_keys)
        self.assertTrue(source_keys.issubset(english.keys()))
        self.assertTrue(source_keys.issubset(tokens.keys()))
        for key in source_keys:
            with self.subTest(key=key):
                self.assertIsInstance(english[key], str)
                self.assertFalse(english[key].startswith("[["))
                for path in sorted(self.language_dir.glob("*.json")):
                    if path.stem == "en":
                        continue
                    localized = load_language_json(path)["translations"]
                    if path.stem in translated_locales and key in active_keys:
                        self.assertIsInstance(localized.get(key), str, f"{path.stem}:{key}")
                        self.assertFalse(localized[key].startswith("[["), f"{path.stem}:{key}")
                        if key not in NON_TRANSLATABLE_EXACT_KEYS_BY_LOCALE.get(path.stem, set()):
                            self.assertNotEqual(localized[key], english[key], f"{path.stem}:{key}")
                        self.assertEqual(format_fields(localized[key]), format_fields(english[key]), f"{path.stem}:{key}")
                    elif localized.get(key) != tokens[key]:
                        # Not found by the usage scan (for example table columns), but translated.
                        self.assertIsInstance(localized.get(key), str, f"{path.stem}:{key}")
                        self.assertFalse(localized[key].startswith("[["), f"{path.stem}:{key}")
                        self.assertEqual(format_fields(localized[key]), format_fields(english[key]), f"{path.stem}:{key}")

    def test_visible_widget_and_messagebox_text_is_never_hardcoded(self) -> None:
        import ast
        ui_call_names = {
            "Label", "Button", "Checkbutton", "Radiobutton", "LabelFrame",
            "showinfo", "showwarning", "showerror", "askyesno", "askokcancel",
            "askquestion", "askretrycancel", "askyesnocancel", "heading", "add_command",
            "add_radiobutton", "add_checkbutton", "add_cascade", "tab", "askopenfilename",
            "asksaveasfilename", "askopenfilenames", "askdirectory",
        }
        hardcoded: list[str] = []
        for path in sorted((self.project_root / "src").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            # Wabbajack UI is now fully registered in the English catalogue;
            # scan it under the same hardcoded-text rules as every other page.
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                function_name = (
                    node.func.attr if isinstance(node.func, ast.Attribute)
                    else node.func.id if isinstance(node.func, ast.Name) else ""
                )
                if function_name not in ui_call_names:
                    continue
                for keyword in node.keywords:
                    if keyword.arg in {"text", "title", "message", "detail", "label", "prompt", "caption"} and isinstance(keyword.value, ast.Constant):
                        value = keyword.value.value
                        if isinstance(value, str) and value.strip():
                            hardcoded.append(f"{path.relative_to(self.project_root)}:{node.lineno}:{keyword.arg}={value!r}")
                if function_name in {
                    "showinfo", "showwarning", "showerror", "askyesno", "askokcancel",
                    "askquestion", "askretrycancel", "askyesnocancel",
                }:
                    for index, argument in enumerate(node.args[:2]):
                        if isinstance(argument, ast.Constant) and isinstance(argument.value, str) and argument.value.strip():
                            hardcoded.append(f"{path.relative_to(self.project_root)}:{node.lineno}:arg{index}={argument.value!r}")
        self.assertEqual(hardcoded, [], "Visible UI text must come from the language catalogs: " + "; ".join(hardcoded))

    def test_status_defaults_use_translation_keys_instead_of_hardcoded_english(self) -> None:
        gui = (self.project_root / "src/mo2_vortex_bridge/gui.py").read_text(encoding="utf-8")
        transfer = (self.project_root / "src/mo2_vortex_bridge/transfer_gui.py").read_text(encoding="utf-8")
        collections = (self.project_root / "src/mo2_vortex_bridge/collection_gui.py").read_text(encoding="utf-8")
        self.assertNotIn('StringVar(value="Select the Vortex data folder and scan it.")', gui)
        self.assertNotIn('StringVar(value="No source file loaded.")', gui)
        self.assertNotIn('StringVar(value="No backup loaded.")', gui)
        self.assertNotIn('StringVar(value="Scan the source manager to list its profiles.")', transfer)
        self.assertNotIn('StringVar(value="Ready")', collections)


if __name__ == "__main__":
    unittest.main()
