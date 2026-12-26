import json
import unittest
from pathlib import Path

from mo2_vortex_bridge.localization import (
    configure_localization,
    translate_progress_text,
    translate_source_text,
    refresh_status_if_default,
    progress_translation_sources,
)


ROOT = Path(__file__).resolve().parents[1]


def _catalogs():
    return {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in (ROOT / "languages").glob("*.json")
    }


class _FakeStatusVar:
    def __init__(self, value: str):
        self.value = value

    def get(self) -> str:
        return self.value

    def set(self, value: str) -> None:
        self.value = value


class ProgressDisplayLocalizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalogs = _catalogs()

    def tearDown(self):
        configure_localization(self.catalogs, "en")

    def test_profile_transfer_fixed_and_unit_captions_use_english_source(self):
        configure_localization(self.catalogs, "en")
        self.assertEqual(
            translate_progress_text("Scanning MO2 source profile (scan)"),
            "Scanning MO2 source profile (scan)",
        )

    def test_dynamic_paths_and_mod_names_are_preserved_in_english(self):
        configure_localization(self.catalogs, "en")
        self.assertEqual(
            translate_progress_text("Moved mod folder: My German Mod"),
            "Moved mod folder: My German Mod",
        )
        self.assertEqual(
            translate_progress_text("Scanned Vortex mod: Example Mod"),
            "Scanned Vortex mod: Example Mod",
        )


    def test_all_progress_sources_are_catalogued_and_included_in_active_audit(self):
        import hashlib
        from mo2_vortex_bridge.localization_quality import discover_active_translation_keys

        english = self.catalogs["en"]["translations"]
        discovered = discover_active_translation_keys(ROOT)
        for source in progress_translation_sources():
            key = "legacy_source_" + hashlib.sha1(source.encode("utf-8")).hexdigest()[:20]
            with self.subTest(source=source):
                self.assertIn(key, english)
                self.assertIn(key, discovered["dynamic_keys"])

    def test_profile_transfer_phase_suffixes_are_translated_without_losing_status(self):
        configure_localization(self.catalogs, "en")
        cases = {
            "Transferring target mods (transfer)": "Transferring target mods (transfer)",
            "Transferring profile data (profile_data)": "Transferring profile data (profile data)",
            "Quick manifest structure check (manifest)": "Quick manifest structure check (manifest)",
            "Importing profile data into MO2 (metadata_apply)": "Importing profile data into MO2 (metadata application)",
            "MO2 native archive installation: 2/4 Example Mod (archive_install)":
                "MO2 native archive installation: 2/4 Example Mod (archive installation)",
            "Waiting for MO2 to close (archive_install_close)":
                "Waiting for MO2 to close (waiting for manager)",
            "Transfer complete (complete)": "Transfer complete (complete)",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(translate_progress_text(source), expected)

    def test_dynamic_progress_templates_preserve_mod_names_and_file_names(self):
        configure_localization(self.catalogs, "en")
        cases = {
            "Copying MO2 mod file: meshes\\Example.nif": "Copying MO2 mod file: meshes\\Example.nif",
            "Copied MO2 mod file: Example.nif": "Copied MO2 mod file: Example.nif",
            "Copying Example Mod: meshes\\Example.nif": "Copying Example Mod: meshes\\Example.nif",
            "Copying bundled mod Example Mod: meshes\\Example.nif":
                "Copying bundled mod Example Mod: meshes\\Example.nif",
            "MO2 native archive installation: 1/3": "MO2 native archive installation: 1/3",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(translate_progress_text(source), expected)

    def test_deferred_progress_placeholders_keep_dynamic_file_details_visible(self):
        configure_localization(self.catalogs, "de")
        german = self.catalogs["de"]["translations"]
        phase_key = "legacy_source_5ae83fc09847decf7dfd"
        self.assertEqual(
            translate_progress_text("Copying MO2 mod file: Example.nif"),
            "MO2-Mod-Datei wird kopiert: Example.nif",
        )
        self.assertEqual(
            translate_progress_text("MO2 native archive installation: 2/4 Example Mod (archive_install)"),
            f"Native MO2-Archivinstallation: 2/4 Example Mod ({german[phase_key]})",
        )
        self.assertEqual(
            translate_progress_text("Copying bundled Collection files: archive.zip"),
            "Enthaltene Collection-Dateien werden kopiert: archive.zip",
        )
        self.assertEqual(
            translate_progress_text("Copying bundled mod Example Mod: meshes\\Example.nif"),
            "Enthaltene Mod Example Mod wird kopiert: meshes\\Example.nif",
        )

    def test_collection_archive_phase_uses_english_and_preserves_deferred_locale_placeholders(self):
        source = (
            "Creating installed mod-files ZIP archive (4 threads) · "
            "7-Zip is scanning and preparing the input file list"
        )
        configure_localization(self.catalogs, "en")
        self.assertEqual(translate_progress_text(source), source)

        configure_localization(self.catalogs, "fr")
        french = self.catalogs["fr"]["translations"]
        self.assertEqual(
            translate_progress_text(source),
            " · ".join((
                french["legacy_source_adf9e4acd46a12d96435"].format(threads=4),
                french["legacy_source_0dec8f76a7813491503c"],
            )),
        )

    def test_skyrim_patch_phase_keeps_deferred_locale_placeholder(self):
        configure_localization(self.catalogs, "en")
        self.assertEqual(translate_progress_text("Compare patched files"), "Compare patched files")
        configure_localization(self.catalogs, "pcm")
        self.assertEqual(
            translate_progress_text("Compare patched files"),
            self.catalogs["pcm"]["translations"]["legacy_source_887029b43dff6ca2d4d9"],
        )

    def test_requested_static_ui_labels_remain_available_pending_non_english_translation(self):
        english = self.catalogs["en"]["translations"]
        requested_keys = ("status_ready", "logs_group", "cleanup_idle")
        for locale, payload in sorted(self.catalogs.items()):
            translations = payload["translations"]
            with self.subTest(locale=locale):
                for key in requested_keys:
                    self.assertIsInstance(translations.get(key), str)
                    self.assertTrue(translations[key].strip(), f"{locale}:{key} is empty")
                    # Non-English entries may be existing translations or
                    # reserved worklist placeholders until their later review.
                # English keeps the two synonymous headings in sync. Other
                # locales may hold distinct reserved placeholders until the
                # later translation pass.
                if locale == "en":
                    self.assertEqual(
                        translations["collection_log_group"],
                        translations["logs_group"],
                    )

    def test_default_status_refreshes_across_repeated_language_changes_without_clobbering_active_status(self):
        status = _FakeStatusVar("Ready")
        marker = "Ready"
        marker = refresh_status_if_default(status, marker, "Готово")
        self.assertEqual(status.get(), "Готово")
        marker = refresh_status_if_default(status, marker, "Bereit")
        self.assertEqual(status.get(), "Bereit")

        status.set("Scanning source profile…")
        marker = refresh_status_if_default(status, marker, "Prêt")
        self.assertEqual(status.get(), "Scanning source profile…")

        status.set(marker)
        refresh_status_if_default(status, marker, "Pronto")
        self.assertEqual(status.get(), "Pronto")

    def test_gui_language_refresh_rebinds_the_four_reported_ui_locations(self):
        gui = (ROOT / "src/mo2_vortex_bridge/gui.py").read_text(encoding="utf-8")
        collections = (ROOT / "src/mo2_vortex_bridge/collection_gui.py").read_text(encoding="utf-8")
        transfer = (ROOT / "src/mo2_vortex_bridge/transfer_gui.py").read_text(encoding="utf-8")
        self.assertIn('backup_logs_frame.configure(text=self._t("logs_group"))', gui)
        self.assertIn('cleanup_logs_frame.configure(text=self._t("logs_group"))', gui)
        self.assertIn('log_frame.configure(text=self._t("collection_log_group"))', collections)
        self.assertIn('translated_hint = _tr_source(', transfer)
        self.assertIn('self.status_var.set(translated_hint)', transfer)
        self.assertIn('self.cleanup_status_var, getattr(self, "_cleanup_default_status_text", "")', gui)
        self.assertIn('self.backup_status_var, getattr(self, "_backup_default_status_text", "")', gui)
        self.assertIn('self.status_var, getattr(self, "_ready_status_text", "")', collections)

    def test_direction_hint_uses_source_target_placeholders_in_every_locale(self):
        source = "{source} → {target}: scan the source profile before transferring."
        for locale, payload in sorted(self.catalogs.items()):
            configure_localization(self.catalogs, locale)
            with self.subTest(locale=locale):
                expected_template = payload["translations"][
                    "legacy_source_c8526af739f13d98eeba"
                ]
                actual = translate_source_text(
                    source, source="Vortex", target="MO2"
                )
                if expected_template.startswith("[[UITEXT_"):
                    self.assertEqual(actual, expected_template)
                else:
                    self.assertEqual(
                        actual, expected_template.format(source="Vortex", target="MO2")
                    )


if __name__ == "__main__":
    unittest.main()
