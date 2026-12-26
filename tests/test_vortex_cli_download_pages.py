# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import json
import unittest
from pathlib import Path

from mo2_vortex_bridge.localization import configure_localization
from mo2_vortex_bridge.vortex_direct import (
    _build_mod_download_page_entries,
    _mod_download_page_url,
)


class VortexCliDownloadPageTests(unittest.TestCase):
    def test_nexus_mod_name_uses_source_custom_filename_and_files_tab(self):
        record = {
            "id": "alpha",
            "name": "Internal Alpha",
            "identifiers": {"nexusModId": 123, "nexusFileId": 456},
            "source": {"kind": "nexus", "url": "https://www.nexusmods.com/skyrimspecialedition/mods/123?tab=description"},
            "extensions": {"vortex": {"modAttributes": {"customFileName": "(A) Alpha"}}},
        }

        items = _build_mod_download_page_entries(
            [{"modRef": "alpha-ref", "enabled": True}],
            {"alpha-ref": record}, {"alpha-ref": "target-alpha"},
            {"game": {"domain": "skyrimspecialedition"}},
        )

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "(A) Alpha")
        self.assertEqual(
            items[0]["url"],
            "https://www.nexusmods.com/skyrimspecialedition/mods/123?tab=files",
        )

    def test_nexus_url_can_be_built_from_real_mod_id_and_game_domain(self):
        record = {"name": "Alpha", "identifiers": {"nexusModId": "123"}}
        self.assertEqual(
            _mod_download_page_url(record, "skyrimspecialedition"),
            "https://www.nexusmods.com/skyrimspecialedition/mods/123?tab=files",
        )

    def test_explicit_external_source_url_is_used_without_guessing(self):
        record = {
            "name": "External Mod",
            "source": {"kind": "website", "url": "http://mods.example.org/downloads/alpha"},
        }
        self.assertEqual(
            _mod_download_page_url(record, "skyrimspecialedition"),
            "http://mods.example.org/downloads/alpha",
        )

    def test_download_page_respects_source_and_identifier_checkboxes(self):
        record = {
            "name": "Private Mod Name",
            "identifiers": {"nexusModId": 123},
            "source": {"kind": "nexus", "url": "https://www.nexusmods.com/skyrimspecialedition/mods/123"},
        }
        self.assertIsNone(_mod_download_page_url(
            record, "skyrimspecialedition", {"identifiers": False, "source": False},
        ))
        # With IDs selected, the real ID and canonical domain are sufficient;
        # unchecked source URL/provider fields are not consulted.
        self.assertEqual(_mod_download_page_url(
            record, "skyrimspecialedition", {"identifiers": True, "source": False},
        ), "https://www.nexusmods.com/skyrimspecialedition/mods/123?tab=files")
        # With source selected, a real external URL remains usable even when IDs
        # are unchecked.
        external = {"name": "External", "source": {"kind": "website", "url": "https://mods.example.invalid/a"}}
        self.assertEqual(_mod_download_page_url(
            external, "skyrimspecialedition", {"identifiers": False, "source": True},
        ), "https://mods.example.invalid/a")

    def test_download_page_entry_does_not_leak_unselected_name(self):
        record = {
            "name": "Private Source Name",
            "identifiers": {"nexusModId": 123},
        }
        result = _build_mod_download_page_entries(
            [{"modRef": "source-ref", "enabled": True}],
            {"source-ref": record}, {"source-ref": "TargetLocalKey"},
            {"game": {"domain": "skyrimspecialedition"}, "extensions": {
                "transferSelection": {"mod_name": False, "identifiers": True},
            }},
        )
        self.assertEqual(result[0]["name"], "TargetLocalKey")
        self.assertEqual(result[0]["url"], "https://www.nexusmods.com/skyrimspecialedition/mods/123?tab=files")

    def test_no_identifier_or_source_url_does_not_fabricate_a_link(self):
        self.assertIsNone(_mod_download_page_url({"name": "Local Mod"}, "skyrimspecialedition"))

    def test_website_source_does_not_fall_back_to_a_stale_nexus_id(self):
        record = {
            "name": "Custom Website Mod",
            "identifiers": {"nexusModId": 123},
            "source": {"kind": "website"},
        }
        self.assertIsNone(_mod_download_page_url(record, "skyrimspecialedition"))

    def test_nexus_id_without_canonical_game_domain_does_not_guess_vortex_game_id(self):
        record = {"name": "Alpha", "identifiers": {"nexusModId": 123}}
        self.assertIsNone(_mod_download_page_url(record, ""))

    def test_only_profile_entries_with_mapped_targets_are_listed_and_duplicates_are_removed(self):
        records = {
            "one": {"name": "One", "identifiers": {"nexusModId": 1}},
            "two": {"name": "Two", "identifiers": {"nexusModId": 2}},
        }
        entries = [
            {"modRef": "one", "enabled": True},
            {"modRef": "two", "enabled": True},
            {"modRef": "one", "enabled": True},
            {"modRef": "missing", "enabled": True},
        ]
        result = _build_mod_download_page_entries(
            entries, records, {"one": "target-one", "two": "target-two"},
            {"game": {"domain": "skyrimspecialedition"}},
        )
        self.assertEqual([item["name"] for item in result], ["One", "Two"])
        self.assertEqual(len({item["modKey"] for item in result}), 2)
        self.assertTrue(all(item["url"].endswith("?tab=files") for item in result))


class _FakeTextWidget:
    def __init__(self):
        self.inserted = []
        self.bindings = {}
        self.tags = {}
        self.configurations = []

    def configure(self, **kwargs):
        self.configurations.append(kwargs)

    def insert(self, index, text, tags=()):
        self.inserted.append((index, text, tuple(tags) if isinstance(tags, (tuple, list)) else tags))

    def tag_configure(self, tag, **kwargs):
        self.tags[tag] = kwargs

    def tag_bind(self, tag, sequence, callback):
        self.bindings[(tag, sequence)] = callback

    def see(self, index):
        pass


class _TransferLogHarness:
    def __init__(self):
        self.log_text = _FakeTextWidget()
        self.opened_urls = []
        self.warnings = []

    def _open_mod_download_page(self, url):
        self.opened_urls.append(url)

    def _append_log(self, message, level=None):
        self.warnings.append((message, level))


class VortexCliDownloadLinkOutputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        language_root = Path(__file__).resolve().parents[1] / "languages"
        catalogs = {
            path.stem: json.loads(path.read_text(encoding="utf-8"))
            for path in language_root.glob("*.json")
        }
        cls.catalogs = catalogs

    def setUp(self):
        configure_localization(self.catalogs, "en")

    def tearDown(self):
        configure_localization(self.catalogs, "en")
    def test_vortex_cli_output_renders_mod_name_as_clickable_link(self):
        from mo2_vortex_bridge.transfer_gui import ProfileTransferDialog

        harness = _TransferLogHarness()
        result = {
            "operation": "direct_mo2_to_vortex",
            "report": {
                "modDownloadPages": [{
                    "modKey": "Alpha-123",
                    "name": "(A) Alpha",
                    "url": "https://www.nexusmods.com/skyrimspecialedition/mods/123?tab=files",
                }]
            },
        }

        ProfileTransferDialog._append_vortex_cli_mod_download_pages(harness, result)

        rendered_text = "".join(part[1] for part in harness.log_text.inserted)
        self.assertIn("VORTEX CLI", rendered_text)
        self.assertIn("(A) Alpha", rendered_text)
        link_tag = next(tag for tag, event in harness.log_text.bindings if event == "<Button-1>")
        harness.log_text.bindings[(link_tag, "<Button-1>")](None)
        self.assertEqual(harness.opened_urls, [result["report"]["modDownloadPages"][0]["url"]])
        self.assertTrue(harness.log_text.tags[link_tag]["underline"])

    def test_missing_download_url_keeps_mod_name_visible_without_link(self):
        from mo2_vortex_bridge.transfer_gui import ProfileTransferDialog

        harness = _TransferLogHarness()
        ProfileTransferDialog._append_vortex_cli_mod_download_pages(harness, {
            "operation": "direct_mo2_to_vortex",
            "report": {"modDownloadPages": [{"modKey": "LocalMod", "name": "Local Mod", "url": None}]},
        })

        rendered_text = "".join(part[1] for part in harness.log_text.inserted)
        self.assertIn("Local Mod", rendered_text)
        self.assertIn("no verified download link is available", rendered_text)
        self.assertFalse(harness.log_text.bindings)

    def test_other_operations_do_not_show_vortex_cli_download_links(self):
        from mo2_vortex_bridge.transfer_gui import ProfileTransferDialog

        harness = _TransferLogHarness()
        ProfileTransferDialog._append_vortex_cli_mod_download_pages(harness, {
            "operation": "direct_mo2_to_vortex_leveldb",
            "report": {"modDownloadPages": [{"name": "Alpha", "url": "https://example.org/mod"}]},
        })
        self.assertEqual(harness.log_text.inserted, [])


if __name__ == "__main__":
    unittest.main()
