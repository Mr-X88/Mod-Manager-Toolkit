# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import unittest

from mo2_vortex_bridge.skyrim_version_gui import _parse_ssevss_archive_name, _store_matches


class TestSkyrimVersionGuiCatalogHelpers(unittest.TestCase):
    def test_ssevss_filename_extracts_store_and_source_target(self):
        self.assertEqual(
            _parse_ssevss_archive_name("Steam-1.7.104-To-1.6.1170.zip"),
            {"store": "steam", "source_version": "1.7.104", "target_version": "1.6.1170"},
        )
        self.assertEqual(
            _parse_ssevss_archive_name("GOG_1.6.1179_to_1.6.659.zip"),
            {"store": "gog", "source_version": "1.6.1179", "target_version": "1.6.659"},
        )

    def test_zip_7z_and_rar_are_recognized_as_ssevss_patch_archives(self):
        expected = {"store": "steam", "source_version": "1.7.104", "target_version": "1.6.1170"}
        for suffix in ("zip", "7z", "rar"):
            with self.subTest(suffix=suffix):
                self.assertEqual(
                    _parse_ssevss_archive_name(f"Steam-1.7.104-To-1.6.1170.{suffix}"), expected
                )

    def test_unrelated_or_unsupported_file_is_not_treated_as_ssevss_patch(self):
        self.assertIsNone(_parse_ssevss_archive_name("my-skyrim-patch.zip"))
        self.assertIsNone(_parse_ssevss_archive_name("Steam-1.7.104-to-1.6.1170.exe"))

    def test_store_filter_only_allows_matching_known_store(self):
        self.assertTrue(_store_matches("steam", "steam"))
        self.assertTrue(_store_matches("gog", "gog"))
        self.assertFalse(_store_matches("steam", "gog"))
        self.assertFalse(_store_matches("unknown", "steam"))
        self.assertFalse(_store_matches("epic", "epic"))

    def test_manage_skyrim_version_does_not_expose_a_nexus_api_key_entry(self):
        import inspect
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        build_source = inspect.getsource(SkyrimVersionManagerPanel._build)
        language_source = inspect.getsource(SkyrimVersionManagerPanel.apply_language)
        self.assertNotIn("nexus_key_check", build_source)
        self.assertNotIn("nexus_key_entry", build_source)
        self.assertNotIn("skyrim_vm_nexus_key_enable", language_source)

    def test_manage_skyrim_version_has_no_nexus_key_or_live_catalog_refresh(self):
        import inspect
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        source = inspect.getsource(SkyrimVersionManagerPanel._refresh_catalog_files)
        self.assertNotIn("list_public_nexus_mod_files", source)
        self.assertNotIn("urlopen", source)
        self.assertIn("_load_ssevss_file_id_cache", source)

    def test_bundled_ssevss_catalog_contains_only_exact_standard_patch_mappings(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from mo2_vortex_bridge.skyrim_version_gui import _load_ssevss_file_id_cache

        with tempfile.TemporaryDirectory() as temporary:
            user_cache = Path(temporary) / "ssevss-file-id-map.json"
            with patch("mo2_vortex_bridge.skyrim_version_gui._ssevss_file_id_cache_path", return_value=user_cache):
                loaded = _load_ssevss_file_id_cache()

        self.assertEqual(len(loaded), 18)
        self.assertEqual(sum(1 for pair in loaded if pair[0] == "steam"), 12)
        self.assertEqual(sum(1 for pair in loaded if pair[0] == "gog"), 6)
        self.assertEqual(loaded[("steam", "1.7.104", "1.6.1170")]["file_id"], "829987")
        self.assertEqual(loaded[("gog", "1.6.659", "1.6.1170")]["file_id"], "830800")
        self.assertEqual(loaded[("steam", "1.6.640", "1.5.97")]["file_id"], "830767")
        self.assertEqual(loaded[("steam", "1.6.1170", "1.7.104")]["size_label"], "1,006.0MB")
        for row in json.loads((Path(__file__).resolve().parents[1] / "src/mo2_vortex_bridge/data/ssevss-file-id-map.json").read_text(encoding="utf-8"))["files"]:
            self.assertRegex(row["file_name"], r"^(Steam|GOG)-\d+(?:\.\d+){1,2}-To-\d+(?:\.\d+){1,2}$")
            self.assertTrue(row["file_id"].isdigit())
            self.assertTrue(row["size_label"])


if __name__ == "__main__":
    unittest.main()

class TestSkyrimVersionGuiMetadata(unittest.TestCase):
    def test_file_size_formatter_matches_decimal_download_units(self):
        from mo2_vortex_bridge.skyrim_version_gui import _format_file_size

        self.assertEqual(_format_file_size(1_600_000_000), "1.60 GB")
        self.assertEqual(_format_file_size(1_006_000_000), "1.01 GB")
        self.assertEqual(_format_file_size(675_600_000), "675.6 MB")
        self.assertEqual(_format_file_size(8_800_000), "8.8 MB")
        self.assertEqual(_format_file_size(None), "—")

    def test_nexus_metadata_indexes_only_exact_standard_patch_rows(self):
        from mo2_vortex_bridge.skyrim_version_gui import _build_ssevss_metadata

        rows = [
            {"file_id": 123, "file_name": "Steam-1.7.104-To-1.6.1170.zip", "size_kb": 1024},
            {"file_id": 124, "file_name": "Steam-German-1.7.104-To-1.6.1170.zip", "size_kb": 2048},
            {"file_id": 125, "file_name": "GOG-1.6.1179-To-1.6.659.zip", "size_kb": 512},
        ]
        indexed = _build_ssevss_metadata(rows)
        self.assertEqual(set(indexed), {
            ("steam", "1.7.104", "1.6.1170"),
            ("gog", "1.6.1179", "1.6.659"),
        })
        self.assertEqual(indexed[("steam", "1.7.104", "1.6.1170")]["size_bytes"], 1024 * 1024)
        self.assertEqual(indexed[("steam", "1.7.104", "1.6.1170")]["file_id"], "123")

    def test_nexus_metadata_accepts_extensionless_file_titles_and_excludes_language_variants(self):
        from mo2_vortex_bridge.skyrim_version_gui import _build_ssevss_metadata

        indexed = _build_ssevss_metadata([
            {"file_id": "837570", "file_name": "Steam-1.5.97-To-1.6.640"},
            {"file_id": "833638", "file_name": "Steam-1.6.640-To-1.5.97"},
            {"file_id": "900002", "file_name": "GOG-1.6.1179-To-1.6.659"},
            {"file_id": "900001", "file_name": "Steam-Spanish-1.5and1.6-to-1.7.104"},
            {"file_id": "900003", "file_name": "Steam-BOBW-1.5.97-To-1.6.640"},
        ])
        self.assertEqual(indexed[("steam", "1.5.97", "1.6.640")]["file_id"], "837570")
        self.assertEqual(indexed[("steam", "1.6.640", "1.5.97")]["file_id"], "833638")
        self.assertEqual(indexed[("gog", "1.6.1179", "1.6.659")]["file_id"], "900002")
        self.assertEqual(len(indexed), 3)

    def test_nexus_remote_size_is_shown_as_actual_decimal_download_size(self):
        from mo2_vortex_bridge.skyrim_version_gui import _build_ssevss_metadata

        indexed = _build_ssevss_metadata([
            {"file_id": "900500", "file_name": "Steam-1.6.640-To-1.5.97", "size_kb": 659765.625},
        ])
        row = indexed[("steam", "1.6.640", "1.5.97")]
        self.assertEqual(row["size_bytes"], 675_600_000)
        self.assertEqual(row["size_label"], "675.6 MB")

    def test_nexus_metadata_keeps_first_current_exact_pair_not_later_duplicate(self):
        from mo2_vortex_bridge.skyrim_version_gui import _build_ssevss_metadata

        indexed = _build_ssevss_metadata([
            {"file_id": "910001", "file_name": "Steam-1.7.104-To-1.6.1170.zip", "size_kb": 1000},
            {"file_id": "910099", "file_name": "Steam-1.7.104-To-1.6.1170.zip", "size_kb": 900},
            {"file_id": "910100", "file_name": "Steam-BOBW-1.7.104-To-1.6.1170.zip", "size_kb": 800},
            {"file_id": "910101", "file_name": "Steam-SKSE-1.7.104-To-1.6.1170.zip", "size_kb": 700},
        ])
        self.assertEqual(indexed[("steam", "1.7.104", "1.6.1170")]["file_id"], "910001")

    def test_supported_ssevss_storefront_versions_are_separate_and_explicit(self):
        from mo2_vortex_bridge.skyrim_version_gui import SSEVSS_BUILDS, SSEVSS_KNOWN_FILE_SIZES

        self.assertEqual(set(SSEVSS_BUILDS["steam"]), {"1.5.97", "1.6.640", "1.6.1170", "1.7.104"})
        self.assertEqual(set(SSEVSS_BUILDS["gog"]), {"1.6.659", "1.6.1170", "1.6.1179"})
        self.assertIn(("gog", "1.6.1179", "1.6.659"), SSEVSS_KNOWN_FILE_SIZES)
        self.assertNotIn(("steam", "1.6.1179", "1.6.659"), SSEVSS_KNOWN_FILE_SIZES)
        self.assertNotIn(("gog", "1.7.104", "1.6.659"), SSEVSS_KNOWN_FILE_SIZES)

    def test_researched_fallback_sizes_cover_published_steam_and_gog_pairs(self):
        from mo2_vortex_bridge.skyrim_version_gui import SSEVSS_KNOWN_FILE_SIZES

        expected = {
            ("steam", "1.5.97", "1.6.640"): "1.6 GB",
            ("steam", "1.5.97", "1.6.1170"): "2.1 GB",
            ("steam", "1.5.97", "1.7.104"): "3.0 GB",
            ("steam", "1.6.640", "1.5.97"): "675.6 MB",
            ("steam", "1.6.640", "1.6.1170"): "568.0 MB",
            ("steam", "1.6.640", "1.7.104"): "1.5 GB",
            ("steam", "1.6.1170", "1.5.97"): "755.7 MB",
            ("steam", "1.6.1170", "1.6.640"): "125.6 MB",
            ("steam", "1.6.1170", "1.7.104"): "1.01 GB",
            ("steam", "1.7.104", "1.5.97"): "1.7 GB",
            ("steam", "1.7.104", "1.6.640"): "1.1 GB",
            ("steam", "1.7.104", "1.6.1170"): "1.02 GB",
            ("gog", "1.6.659", "1.6.1170"): "551.6 MB",
            ("gog", "1.6.659", "1.6.1179"): "548.3 MB",
            ("gog", "1.6.1170", "1.6.659"): "108.3 MB",
            ("gog", "1.6.1170", "1.6.1179"): "8.8 MB",
            ("gog", "1.6.1179", "1.6.659"): "104.8 MB",
            ("gog", "1.6.1179", "1.6.1170"): "8.8 MB",
        }
        self.assertEqual(SSEVSS_KNOWN_FILE_SIZES, expected)


    def test_cache_discards_language_and_mismatched_file_titles(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from mo2_vortex_bridge.skyrim_version_gui import _load_ssevss_file_id_cache

        rows = [
            {
                "store": "steam", "source_version": "1.5.97", "target_version": "1.7.104",
                "file_id": "830772", "file_name": "Steam-Italian-1.7.104-To-1.5and1.6.zip",
                "size_bytes": 1_000_000_000,
            },
            {
                "store": "steam", "source_version": "1.5.97", "target_version": "1.7.104",
                "file_id": "830773", "file_name": "Steam-1.5.97-To-1.6.640.zip",
                "size_bytes": 1_000_000_000,
            },
            {
                "store": "steam", "source_version": "1.5.97", "target_version": "1.7.104",
                "file_id": "830774", "file_name": "Steam-1.5.97-To-1.7.104.zip",
                "size_bytes": 3_000_000_000,
            },
        ]
        with tempfile.TemporaryDirectory() as temporary:
            cache_path = Path(temporary) / "ssevss-file-id-map.json"
            cache_path.write_text(json.dumps({"files": rows}), encoding="utf-8")
            with patch("mo2_vortex_bridge.skyrim_version_gui._ssevss_file_id_cache_path", return_value=cache_path):
                loaded = _load_ssevss_file_id_cache()

        # The built-in catalog is loaded as well; the valid user mapping must
        # override that bundled pair, while invalid rows must not override it.
        self.assertEqual(loaded[("steam", "1.5.97", "1.7.104")]["file_id"], "830774")
        self.assertEqual(loaded[("steam", "1.5.97", "1.7.104")]["file_name"], "Steam-1.5.97-To-1.7.104.zip")
        self.assertEqual(loaded[("steam", "1.7.104", "1.6.1170")]["file_id"], "829987")

    def test_old_binary_size_label_is_reformatted_as_decimal_download_size(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from mo2_vortex_bridge.skyrim_version_gui import _load_ssevss_file_id_cache

        with tempfile.TemporaryDirectory() as temporary:
            cache_path = Path(temporary) / "ssevss-file-id-map.json"
            cache_path.write_text(json.dumps({"files": [{
                "store": "steam", "source_version": "1.5.97", "target_version": "1.6.640",
                "file_id": "910003", "file_name": "Steam-1.5.97-To-1.6.640.zip",
                "size_bytes": 1_600_000_000, "size_label": "1.5 GiB",
            }]}), encoding="utf-8")
            with patch("mo2_vortex_bridge.skyrim_version_gui._ssevss_file_id_cache_path", return_value=cache_path):
                loaded = _load_ssevss_file_id_cache()

        self.assertEqual(loaded[("steam", "1.5.97", "1.6.640")]["size_label"], "1.60 GB")


class TestSkyrimVersionCatalogOrdering(unittest.TestCase):
    def test_four_catalog_groups_follow_download_and_compatibility_order(self):
        from mo2_vortex_bridge.skyrim_version_gui import _catalog_group

        current_store = "steam"
        current_version = "1.7.104"
        local_match = {
            "entry_type": "local_patch", "store": "steam", "source_version": "1.7.104",
            "target_version": "1.6.1170", "download_available": False, "_incompatible": False,
        }
        online_match = {
            "entry_type": "version", "store": "steam", "source_version": "1.7.104",
            "target_version": "1.6.640", "download_available": True, "_incompatible": False,
        }
        online_other_source = {
            "entry_type": "version", "store": "steam", "source_version": "1.6.640",
            "target_version": "1.6.1170", "download_available": True, "_incompatible": True,
        }
        remaining = {
            "entry_type": "version", "store": "gog", "source_version": "1.6.1179",
            "target_version": "1.6.659", "download_available": False, "_incompatible": True,
        }

        self.assertEqual(_catalog_group(local_match, current_store, current_version), 0)
        self.assertEqual(_catalog_group(online_match, current_store, current_version), 1)
        self.assertEqual(_catalog_group(online_other_source, current_store, current_version), 2)
        self.assertEqual(_catalog_group(remaining, current_store, current_version), 3)

    def test_versions_sort_numerically_descending_inside_a_group(self):
        from mo2_vortex_bridge.skyrim_version_gui import _catalog_sort_key

        newer = {"entry_type": "version", "store": "steam", "source_version": "1.7.104",
                 "target_version": "1.6.1170", "download_available": True, "_incompatible": False}
        older = {"entry_type": "version", "store": "steam", "source_version": "1.7.104",
                 "target_version": "1.6.640", "download_available": True, "_incompatible": False}
        ordered = sorted([older, newer], key=lambda row: _catalog_sort_key(row, "steam", "1.7.104"))
        self.assertEqual([row["target_version"] for row in ordered], ["1.6.1170", "1.6.640"])


class TestSkyrimVersionGuiFromVersionDisplay(unittest.TestCase):
    def test_universal_full_builds_display_all_and_unknown_archives_display_question_marks(self):
        from mo2_vortex_bridge.skyrim_version_gui import _catalog_from_version_label

        self.assertEqual(_catalog_from_version_label({"entry_type": "full_build", "source_version": "—"}), "All")
        self.assertEqual(_catalog_from_version_label({"entry_type": "local_build", "source_version": "—"}), "All")
        self.assertEqual(
            _catalog_from_version_label({"entry_type": "local_patch", "source_version": "1.7.104"}),
            "1.7.104",
        )
        self.assertEqual(
            _catalog_from_version_label({"entry_type": "local_patch", "source_version": "—"}),
            "??",
        )

class SkyrimVersionManagerNexusManualTests(unittest.TestCase):
    def test_expected_ssevss_filename_uses_selected_store_source_and_target(self):
        from mo2_vortex_bridge.skyrim_version_gui import _expected_ssevss_filename

        self.assertEqual(
            _expected_ssevss_filename({
                "store": "steam", "source_version": "1.7.104.0",
                "target_version": "1.5.97", "file_name": "",
            }),
            "STEAM-1.7.104-To-1.5.97.zip",
        )

    def test_expected_ssevss_filename_prefers_live_nexus_file_name(self):
        from mo2_vortex_bridge.skyrim_version_gui import _expected_ssevss_filename

        self.assertEqual(
            _expected_ssevss_filename({"file_name": "Steam-1.7.104-To-1.5.97.zip"}),
            "Steam-1.7.104-To-1.5.97.zip",
        )



class TestSSEVSSFileIdCache(unittest.TestCase):
    def test_cache_round_trip_keeps_version_to_file_id_mapping_without_credentials(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from mo2_vortex_bridge.skyrim_version_gui import (
            _load_ssevss_file_id_cache, _save_ssevss_file_id_cache,
        )

        metadata = {
            ("steam", "1.7.104", "1.5.97"): {
                "file_id": "910001", "file_name": "Steam-1.7.104-To-1.5.97.zip",
                "size_bytes": 1000, "size_label": "1.0 KB",
            },
            ("gog", "1.6.1179", "1.6.659"): {
                "file_id": "910002", "file_name": "GOG-1.6.1179-To-1.6.659.zip",
                "size_bytes": 2000, "size_label": "2.0 KB",
            },
        }
        with tempfile.TemporaryDirectory() as temporary:
            cache_path = Path(temporary) / "ssevss-file-id-map.json"
            with patch("mo2_vortex_bridge.skyrim_version_gui._ssevss_file_id_cache_path", return_value=cache_path):
                _save_ssevss_file_id_cache(metadata)
                loaded = _load_ssevss_file_id_cache()
            for pair, value in metadata.items():
                self.assertEqual(loaded[pair], value)
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertNotIn("api_key", raw)
            self.assertEqual(len(raw["files"]), 2)

    def test_old_binary_size_label_is_reformatted_as_decimal_download_size(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from mo2_vortex_bridge.skyrim_version_gui import _load_ssevss_file_id_cache

        with tempfile.TemporaryDirectory() as temporary:
            cache_path = Path(temporary) / "ssevss-file-id-map.json"
            cache_path.write_text(json.dumps({"files": [{
                "store": "steam", "source_version": "1.5.97", "target_version": "1.6.640",
                "file_id": "910003", "file_name": "Steam-1.5.97-To-1.6.640.zip",
                "size_bytes": 1_600_000_000, "size_label": "1.5 GiB",
            }]}), encoding="utf-8")
            with patch("mo2_vortex_bridge.skyrim_version_gui._ssevss_file_id_cache_path", return_value=cache_path):
                loaded = _load_ssevss_file_id_cache()

        self.assertEqual(loaded[("steam", "1.5.97", "1.6.640")]["size_label"], "1.60 GB")


class TestSSEVSSCompatibleVersionActions(unittest.TestCase):
    def test_only_exact_current_store_source_pairs_are_eligible_for_the_action_dialog(self):
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
        panel.current = {"store": "steam", "label": "1.5.97"}
        eligible = {
            "entry_type": "version", "source_id": "nexus_ssevss", "store": "steam",
            "source_version": "1.5.97", "target_version": "1.7.104", "_incompatible": False,
        }
        wrong_source = dict(eligible, source_version="1.6.640")
        wrong_store = dict(eligible, store="gog")
        locked = dict(eligible, _incompatible=True)
        self.assertTrue(panel._is_compatible_ssevss_item(eligible))
        self.assertFalse(panel._is_compatible_ssevss_item(wrong_source))
        self.assertFalse(panel._is_compatible_ssevss_item(wrong_store))
        self.assertFalse(panel._is_compatible_ssevss_item(locked))

    def test_clicking_compatible_catalog_row_schedules_the_action_dialog(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
        item = {
            "entry_type": "version", "source_id": "nexus_ssevss", "store": "steam",
            "source_version": "1.5.97", "target_version": "1.7.104", "_incompatible": False,
        }
        panel.current = {"store": "steam", "label": "1.5.97"}
        panel.catalog_tree = SimpleNamespace(identify_row=lambda _y: "row-1")
        panel.catalog_by_iid = {"row-1": item}
        callbacks = []
        panel.after_idle = lambda callback: callbacks.append(callback)
        panel._show_ssevss_patch_actions = Mock()

        panel._on_catalog_row_click(SimpleNamespace(y=24))
        self.assertEqual(len(callbacks), 1)
        callbacks[0]()
        panel._show_ssevss_patch_actions.assert_called_once_with(item)

    def test_ssevss_download_action_opens_exact_matching_file_id_deep_link(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
        panel.current = {"store": "steam", "label": "1.5.97"}
        panel.status_var = SimpleNamespace(set=lambda _value: None)
        panel._t = lambda key, **values: key.format(**values)
        panel._append_log = lambda _message: None
        panel.ssevss_remote_metadata = {
            ("steam", "1.5.97", "1.7.104"): {
                "file_id": "830772", "file_name": "Steam-1.5.97-To-1.7.104",
            },
        }
        panel._ssevss_metadata_fresh = True
        item = {
            "entry_type": "version", "source_id": "nexus_ssevss", "store": "steam",
            "source_version": "1.5.97", "target_version": "1.7.104",
        }
        with patch("mo2_vortex_bridge.skyrim_version_gui.webbrowser.open", return_value=True) as open_browser, \
             patch("mo2_vortex_bridge.skyrim_version_gui.messagebox.showinfo"):
            panel._open_ssevss_files_page(item)
        open_browser.assert_called_once_with(
            "https://www.nexusmods.com/skyrimspecialedition/mods/195088?tab=files&file_id=830772&nmm=0"
        )

    def test_ssevss_download_action_uses_cached_file_id_without_live_refresh(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
        panel.current = {"store": "steam", "label": "1.5.97"}
        panel.ssevss_remote_metadata = {
            ("steam", "1.5.97", "1.7.104"): {
                "file_id": "830772", "file_name": "Steam-1.5.97-To-1.7.104",
            },
        }
        panel.status_var = SimpleNamespace(set=lambda _value: None)
        panel._t = lambda key, **values: key.format(**values)
        panel._append_log = lambda _message: None
        item = {
            "entry_type": "version", "source_id": "nexus_ssevss", "store": "steam",
            "source_version": "1.5.97", "target_version": "1.7.104",
        }
        with patch("mo2_vortex_bridge.skyrim_version_gui.webbrowser.open", return_value=True) as open_browser, \
             patch("mo2_vortex_bridge.skyrim_version_gui.messagebox.showinfo"):
            panel._open_ssevss_files_page(item)
        open_browser.assert_called_once_with(
            "https://www.nexusmods.com/skyrimspecialedition/mods/195088?tab=files&file_id=830772&nmm=0"
        )

    def test_ssevss_missing_cached_file_id_opens_generic_files_page_without_network_request(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
        panel.ssevss_remote_metadata = {}
        panel.status_var = SimpleNamespace(set=lambda _value: None)
        panel._t = lambda key, **values: key.format(**values)
        panel._append_log = lambda _message: None
        item = {"store": "gog", "source_version": "1.6.1179", "target_version": "1.6.659"}
        with patch("mo2_vortex_bridge.skyrim_version_gui.webbrowser.open", return_value=True) as open_browser, \
             patch("mo2_vortex_bridge.skyrim_version_gui.messagebox.showinfo"), \
             patch("mo2_vortex_bridge.skyrim_version_gui.simpledialog.askstring", return_value=None):
            panel._open_ssevss_files_page(item)
        open_browser.assert_called_once_with(
            "https://www.nexusmods.com/skyrimspecialedition/mods/195088?tab=files"
        )


    def test_ssevss_manually_entered_file_id_is_saved_for_next_offline_lookup(self):
        import json
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel, _load_ssevss_file_id_cache

        with tempfile.TemporaryDirectory() as temp:
            cache_path = Path(temp) / "ssevss-file-id-map.json"
            panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
            panel.ssevss_remote_metadata = {}
            panel.status_var = SimpleNamespace(set=lambda _value: None)
            panel._t = lambda key, **values: key.format(**values)
            panel._append_log = lambda _message: None
            panel._rebuild_catalog = lambda: None
            item = {"store": "steam", "source_version": "1.5.97", "target_version": "1.7.104"}
            with patch("mo2_vortex_bridge.skyrim_version_gui._ssevss_file_id_cache_path", return_value=cache_path), \
                 patch("mo2_vortex_bridge.skyrim_version_gui.webbrowser.open", return_value=True), \
                 patch("mo2_vortex_bridge.skyrim_version_gui.messagebox.showinfo"), \
                 patch("mo2_vortex_bridge.skyrim_version_gui.messagebox.askyesno", return_value=True), \
                 patch("mo2_vortex_bridge.skyrim_version_gui.simpledialog.askstring", return_value="830772"):
                panel._open_ssevss_files_page(item)
            saved = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["files"][0]["file_id"], "830772")
            self.assertEqual(saved["files"][0]["file_name"], "STEAM-1.5.97-To-1.7.104.zip")
            with patch("mo2_vortex_bridge.skyrim_version_gui._ssevss_file_id_cache_path", return_value=cache_path):
                self.assertEqual(_load_ssevss_file_id_cache()[("steam", "1.5.97", "1.7.104")]["file_id"], "830772")

    def test_ssevss_exact_file_resolver_rejects_mismatched_language_or_multi_target_rows(self):
        from mo2_vortex_bridge.skyrim_version_gui import _exact_ssevss_file_row

        selected = {
            "store": "steam", "source_version": "1.5.97", "target_version": "1.7.104",
        }
        self.assertIsNone(_exact_ssevss_file_row(selected, {
            ("steam", "1.5.97", "1.7.104"): {
                "file_id": "830772", "file_name": "Steam-Italian-1.7.104-To-1.5and1.6",
            },
        }))

    def test_steam_authentication_failure_is_detected_for_sign_in_fallback(self):
        from mo2_vortex_bridge.skyrim_version_gui import _looks_like_steam_auth_error

        self.assertTrue(_looks_like_steam_auth_error("Steam authentication required"))
        self.assertTrue(_looks_like_steam_auth_error("No session is currently active"))
        self.assertFalse(_looks_like_steam_auth_error("Patch archive has the wrong version"))

    def test_retired_skyrim_manager_buttons_are_not_created(self):
        import inspect
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        build_source = inspect.getsource(SkyrimVersionManagerPanel._build)
        for retired in (
            "source_test_button", "source_open_button", "download_only_button",
            "download_auto_button", "install_download_button", "install_patch_button",
            "open_download_button", "login_button", "switch_button",
        ):
            with self.subTest(button=retired):
                self.assertNotIn(retired, build_source)

    def test_catalog_action_routes_full_build_and_local_build_to_preserved_workflows(self):
        from unittest.mock import Mock
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
        panel._download_and_auto_install = Mock()
        panel._install_downloaded = Mock()
        panel._apply_selected_local_patch = Mock()
        panel._show_ssevss_patch_actions = Mock()
        panel.status_var = type("Status", (), {"set": lambda self, _value: None})()

        panel.selected_catalog_item = {"entry_type": "full_build"}
        panel._download_selected_catalog_item()
        panel._download_and_auto_install.assert_called_once_with()

        panel.selected_catalog_item = {"entry_type": "local_build"}
        panel._download_selected_catalog_item()
        panel._install_downloaded.assert_called_once_with()

        panel.selected_catalog_item = {"entry_type": "local_patch"}
        panel._download_selected_catalog_item()
        panel._apply_selected_local_patch.assert_called_once_with()

    def test_steam_auth_failure_during_download_opens_reliquary_and_keeps_retry_guidance(self):
        import queue
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        runtime = SimpleNamespace(
            executable=Path("Reliquary.exe"), root=Path("reliquary"),
            environment=lambda: {"PATH": ""},
        )
        panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
        panel.events = queue.Queue()
        panel.runtime = runtime
        panel._t = lambda key, **values: key.format(**values)
        panel._run_reliquary_process = Mock(side_effect=RuntimeError("Steam authentication required"))
        with patch("mo2_vortex_bridge.skyrim_version_gui.ensure_reliquary_runtime", return_value=runtime), \
             patch("mo2_vortex_bridge.skyrim_version_gui.subprocess.Popen") as popen:
            panel._worker_main(
                "download_auto", Path("Skyrim"), "1.7.104",
                {"source": "steam_reliquary", "destination": "staging"},
            )
        popen.assert_called_once()
        events = []
        while not panel.events.empty():
            events.append(panel.events.get_nowait())
        self.assertTrue(any(event[0] == "status" and event[1] == "skyrim_vm_steam_login_auto_opened" for event in events))
        self.assertTrue(any(event[0] == "done" and not event[1] and "skyrim_vm_auth_retry_after_login" in event[2] for event in events))

    def test_file_picker_starts_patch_worker_with_selected_pair(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "downloaded-patch.zip"
            archive.write_bytes(b"not inspected until worker preflight")
            panel.current = {"store": "steam", "label": "1.5.97"}
            panel._validate_folder = Mock(return_value=Path(temporary) / "Skyrim")
            panel._t = lambda key, **values: key.format(**values)
            panel._download_base = Mock(return_value=Path(temporary))
            panel.patch_backup_enabled_var = SimpleNamespace(get=lambda: True)
            panel._start_worker = Mock()
            panel.completed_patch_zip = None
            item = {
                "store": "steam", "source_version": "1.5.97", "target_version": "1.7.104",
                "entry_type": "version", "source_id": "nexus_ssevss",
            }
            with patch("mo2_vortex_bridge.skyrim_version_gui.filedialog.askopenfilename", return_value=str(archive)), \
                 patch("mo2_vortex_bridge.skyrim_version_gui.messagebox.askyesno", return_value=True):
                panel._choose_and_apply_ssevss_archive(item)

            panel._start_worker.assert_called_once_with("apply_patch", Path(temporary) / "Skyrim", payload={
                "patch_zip": str(archive), "source_version": "1.5.97", "target_version": "1.7.104",
                "store": "steam", "backup_enabled": True, "reference_folder": "",
            })
            self.assertEqual(panel.completed_patch_zip, archive)


class TestReliquaryLocalBuildVerification(unittest.TestCase):
    def setUp(self):
        import json
        from pathlib import Path
        from mo2_vortex_bridge.localization import configure_localization

        language_root = Path(__file__).resolve().parents[1] / "languages"
        catalogs = {
            path.stem: json.loads(path.read_text(encoding="utf-8"))
            for path in language_root.glob("*.json")
        }
        configure_localization(catalogs, "en")

    def test_local_catalog_build_is_verified_by_reliquary_version_label_not_synthetic_id(self):
        from mo2_vortex_bridge.skyrim_version_gui import _verify_reliquary_build_identity

        identified = {
            "id": "reliquary-catalog-id-opaque",
            "label": "1.7.104",
            "confidence": "high",
        }
        result = _verify_reliquary_build_identity(
            identified, "1.7.104", "1.7.104.0", verification_mode="label",
        )
        self.assertIs(result, identified)

    def test_local_catalog_build_rejects_different_hash_identified_version_with_diagnostics(self):
        from mo2_vortex_bridge.skyrim_version_gui import _verify_reliquary_build_identity

        with self.assertRaisesRegex(RuntimeError, "1.6.1170") as raised:
            _verify_reliquary_build_identity(
                {"id": "opaque", "label": "1.6.1170", "confidence": "high"},
                "1.7.104", "1.7.104", verification_mode="label",
            )
        self.assertIn("1.7.104", str(raised.exception))

    def test_catalog_origin_download_still_requires_exact_reliquary_catalog_id(self):
        from mo2_vortex_bridge.skyrim_version_gui import _verify_reliquary_build_identity

        with self.assertRaisesRegex(RuntimeError, "catalog ID"):
            _verify_reliquary_build_identity(
                {"id": "different-id", "label": "1.7.104", "confidence": "high"},
                "selected-catalog-id", "1.7.104", verification_mode="catalog_id",
            )

    def test_catalog_id_match_also_requires_the_hash_identified_version_label(self):
        from mo2_vortex_bridge.skyrim_version_gui import _verify_reliquary_build_identity

        # This is the regression that previously passed: catalog ID matched,
        # but the downloaded bytes were identified as another Skyrim build.
        with self.assertRaisesRegex(RuntimeError, r"identified version 1\.6\.1170"):
            _verify_reliquary_build_identity(
                {"id": "selected-catalog-id", "label": "1.6.1170", "confidence": "high"},
                "selected-catalog-id", "1.7.104", verification_mode="catalog_id",
            )

    def test_catalog_id_match_rejects_missing_hash_identified_version_label(self):
        from mo2_vortex_bridge.skyrim_version_gui import _verify_reliquary_build_identity

        with self.assertRaisesRegex(RuntimeError, "known Steam version"):
            _verify_reliquary_build_identity(
                {"id": "selected-catalog-id", "label": "", "confidence": "unknown"},
                "selected-catalog-id", "1.7.104", verification_mode="catalog_id",
            )

    def test_unknown_folder_is_not_promoted_even_if_exe_version_would_be_available(self):
        from mo2_vortex_bridge.skyrim_version_gui import _verify_reliquary_build_identity

        with self.assertRaisesRegex(RuntimeError, "known Steam version"):
            _verify_reliquary_build_identity(None, "selected-id", "1.7.104", verification_mode="label")


class TestSkyrimVersionOperationLogHelpers(unittest.TestCase):
    def _panel(self):
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel
        panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
        panel._last_logged_progress = {}
        panel.logs = []
        panel._append_log = panel.logs.append
        translations = {
            "skyrim_vm_phase_hashing": "Analyze installed files",
            "skyrim_vm_phase_applying": "Apply file changes",
            "skyrim_vm_log_phase_started": "Phase started: {phase}",
            "skyrim_vm_log_progress_milestone": "{phase}: {percent:.0f}% ({done} of {total})",
        }
        panel._t = lambda key, **values: translations.get(key, key).format(**values)
        return panel

    def test_reliquary_internal_progress_phases_are_human_readable(self):
        panel = self._panel()
        self.assertEqual(panel._progress_phase_label("hashing"), "Analyze installed files")
        self.assertEqual(panel._progress_phase_label("applying"), "Apply file changes")

    def test_skyrim_progress_uses_shared_profile_transfer_display(self):
        import inspect
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        build_source = inspect.getsource(SkyrimVersionManagerPanel._build)
        drain_source = inspect.getsource(SkyrimVersionManagerPanel._drain_events)
        self.assertIn("ProgressDisplay(", build_source)
        self.assertNotIn("ttk.Progressbar", build_source)
        self.assertIn("counter_text=self._step_counter(phase, self._progress_counter_text", drain_source)
        self.assertIn("_set_progress_indeterminate", drain_source)

    def test_downloaded_build_promotion_has_five_ordered_progress_phases(self):
        from mo2_vortex_bridge.skyrim_version_gui import (
            _PROMOTE_DOWNLOAD_PHASES, _promote_download_phase_index,
        )

        self.assertEqual(len(_PROMOTE_DOWNLOAD_PHASES), 5)
        self.assertEqual(_PROMOTE_DOWNLOAD_PHASES, (
            "verify_download", "compare_files", "backup_files", "copy_files", "verify_install",
        ))
        self.assertEqual(_promote_download_phase_index("Vergleiche gepatchte Dateien"), 2)
        self.assertEqual(_promote_download_phase_index("Back up original files"), 3)
        self.assertEqual(_promote_download_phase_index("Copy changed files"), 4)
        self.assertEqual(_promote_download_phase_index("Übertrage geänderte Dateien"), 4)

    def test_skyrim_phase_progress_uses_equal_profile_transfer_segments(self):
        from mo2_vortex_bridge.skyrim_version_gui import _skyrim_phase_progress_percent

        self.assertEqual(_skyrim_phase_progress_percent(0, 100, 1, 5), 0)
        self.assertEqual(_skyrim_phase_progress_percent(50, 100, 2, 5), 30)
        self.assertEqual(_skyrim_phase_progress_percent(100, 100, 2, 5), 39)
        self.assertEqual(_skyrim_phase_progress_percent(0, 0, 5, 5), 80)
        self.assertEqual(_skyrim_phase_progress_percent(100, 100, 5, 5), 99)

    def test_progress_display_shows_phase_counter_and_combines_byte_counter(self):
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        class FakeVariable:
            def __init__(self):
                self.value = ""
            def set(self, value):
                self.value = value

        class FakeProgressDisplay:
            def __init__(self):
                self.calls = []
            def set_progress(self, current, total, status, *, counter_text=None):
                self.calls.append(("progress", current, total, status, counter_text))
            def set_indeterminate(self, status):
                self.calls.append(("indeterminate", status))

        panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
        panel.status_var = FakeVariable()
        panel.progress_display = FakeProgressDisplay()
        panel._progress_phase_position = (2, 5)
        panel._t = lambda key, **values: key

        panel._set_progress_display(50, 100, "Compare files", counter_text="5.00 GiB / 10.00 GiB")
        panel._set_progress_indeterminate("Compare files")

        self.assertEqual(panel.progress_display.calls[0], (
            "progress", 30, 100, "Compare files", "2/5 · 5.00 GiB / 10.00 GiB",
        ))
        self.assertEqual(panel.progress_display.calls[1], (
            "progress", 30, 100, "Compare files", "2/5",
        ))

    def test_indeterminate_status_does_not_reset_completed_work_inside_active_phase(self):
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        class FakeVariable:
            def set(self, value):
                self.value = value

        class FakeProgressDisplay:
            def __init__(self):
                self.calls = []
            def set_progress(self, current, total, status, *, counter_text=None):
                self.calls.append((current, total, status, counter_text))
            def set_indeterminate(self, status):
                self.calls.append(("indeterminate", status))

        panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
        panel.status_var = FakeVariable()
        panel.progress_display = FakeProgressDisplay()
        panel._progress_phase_position = (2, 5)
        panel._progress_phase_last_percent = None
        panel._t = lambda key, **values: key

        panel._set_progress_display(50, 100, "Compare files")
        panel._set_progress_indeterminate("Still comparing files")

        self.assertEqual(panel.progress_display.calls[0][0:2], (30, 100))
        self.assertEqual(panel.progress_display.calls[1], (
            30, 100, "Still comparing files", "2/5",
        ))

    def test_progress_counter_keeps_byte_totals_separate_from_phase_caption(self):
        panel = self._panel()
        self.assertEqual(
            panel._progress_counter_text(0, 12.63 * (1024 ** 3), "Check SSEVSS source files"),
            "0.0 KiB / 12.63 GiB",
        )
        # hpatchz already paints a real percentage in the centre of the bar.
        self.assertEqual(panel._progress_counter_text(425, 1000, "hpatchz patch"), "")
        self.assertEqual(panel._progress_counter_text(1, 0, "unknown"), "")

    def test_progress_display_receives_phase_and_counter_independently(self):
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        class FakeVariable:
            def __init__(self):
                self.value = ""
            def set(self, value):
                self.value = value

        class FakeProgressDisplay:
            def __init__(self):
                self.calls = []
            def set_progress(self, current, total, status, *, counter_text=None):
                self.calls.append(("progress", current, total, status, counter_text))
            def set_indeterminate(self, status):
                self.calls.append(("indeterminate", status))

        panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
        panel.status_var = FakeVariable()
        panel.progress_display = FakeProgressDisplay()
        panel._t = lambda key, **values: "Working …" if key == "skyrim_vm_working" else key

        panel._set_progress_display(5 * (1024 ** 3), 20 * (1024 ** 3), "Create working copy", counter_text="5.00 GiB / 20.00 GiB")
        panel._set_progress_display(0, 0, "Apply delta patch")

        self.assertEqual(panel.status_var.value, "Apply delta patch")
        self.assertEqual(panel.progress_display.calls[0], (
            "progress", 5 * (1024 ** 3), 20 * (1024 ** 3),
            "Create working copy", "5.00 GiB / 20.00 GiB",
        ))
        self.assertEqual(panel.progress_display.calls[1], ("indeterminate", "Apply delta patch"))

    def test_progress_log_is_throttled_to_phase_start_and_ten_percent_milestones(self):
        panel = self._panel()
        panel._log_progress_milestone("steam:hashing", "hashing", 0, 100)
        panel._log_progress_milestone("steam:hashing", "hashing", 8, 100)
        panel._log_progress_milestone("steam:hashing", "hashing", 10, 100)
        panel._log_progress_milestone("steam:hashing", "hashing", 19, 100)
        panel._log_progress_milestone("steam:hashing", "hashing", 100, 100)
        self.assertEqual(len(panel.logs), 3)
        self.assertIn("0%", panel.logs[0])
        self.assertIn("10%", panel.logs[1])
        self.assertIn("100%", panel.logs[2])

    def test_hpatchz_progress_log_uses_percent_not_byte_units(self):
        panel = self._panel()
        phase = "Apply delta patch (SSEVSS / hpatchz; current file)"
        panel._log_progress_milestone("file:hpatchz", phase, 425, 1000)
        panel._log_progress_milestone("file:hpatchz", phase, 502, 1000)
        panel._log_progress_milestone("file:hpatchz", phase, 1000, 1000)
        self.assertEqual(len(panel.logs), 3)
        self.assertIn("42%", panel.logs[0])
        self.assertIn("50%", panel.logs[1])
        self.assertIn("100%", panel.logs[2])
        self.assertNotIn("KiB", " ".join(panel.logs))
        self.assertNotIn("MiB", " ".join(panel.logs))

    def test_selecting_local_build_promotes_with_label_verification_mode(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock, patch
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "game"
            downloaded = base / "downloaded"
            game.mkdir(); downloaded.mkdir()
            panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
            panel._validate_folder = lambda: game
            panel._selected_target = lambda: {"id": "1.7.104", "label": "1.7.104"}
            panel.completed_download_target = "1.7.104"
            panel.completed_download_dir = downloaded
            panel.selected_catalog_item = {"entry_type": "local_build", "path": str(downloaded)}
            panel.download_folder_var = type("Var", (), {"get": lambda self: str(base)})()
            panel._t = lambda key: key
            panel._start_worker = Mock()
            with patch("mo2_vortex_bridge.skyrim_version_gui.messagebox.askyesno", return_value=True):
                panel._install_downloaded()
            args = panel._start_worker.call_args.args
            self.assertEqual(args[0], "promote_download")
            self.assertEqual(args[2], "1.7.104")
            self.assertEqual(args[3]["verification_mode"], "label")

    def test_browsed_build_keeps_catalog_id_verification_mode(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock, patch
        from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "game"
            download_base = base / "downloads"
            game.mkdir(); download_base.mkdir()
            panel = SkyrimVersionManagerPanel.__new__(SkyrimVersionManagerPanel)
            panel._validate_folder = lambda: game
            panel._selected_target = lambda: {"id": "catalog-build-uuid", "label": "1.7.104"}
            panel.completed_download_target = ""
            panel.completed_download_dir = None
            panel.selected_catalog_item = {"entry_type": "full_build", "id": "catalog-build-uuid"}
            panel.download_folder_var = type("Var", (), {"get": lambda self: str(download_base)})()
            panel._t = lambda key: key
            panel._start_worker = Mock()
            with patch("mo2_vortex_bridge.skyrim_version_gui.filedialog.askdirectory", return_value=str(download_base)), \
                    patch("mo2_vortex_bridge.skyrim_version_gui.messagebox.askyesno", return_value=True):
                panel._install_downloaded()
            args = panel._start_worker.call_args.args
            self.assertEqual(args[3]["verification_mode"], "catalog_id")

    def test_only_known_nonfatal_protobuf_unsafe_banner_is_filtered(self):
        from mo2_vortex_bridge.skyrim_version_gui import _is_known_nonfatal_reliquary_warning

        self.assertTrue(_is_known_nonfatal_reliquary_warning(
            "WARNING: A terminally deprecated method in sun.misc.Unsafe has been called"
        ))
        self.assertFalse(_is_known_nonfatal_reliquary_warning(
            "WARNING: Steam download verification failed"
        ))
