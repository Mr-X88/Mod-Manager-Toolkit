# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.bundle import read_bundle_contents
from mo2_vortex_bridge.collection_transfer import (
    _download_for_mod,
    _find_related_mod_record,
    _profile_transfer_archive_id,
    export_vortex_profile_as_collection_bundle,
)
from mo2_vortex_bridge.vortex_files import _pick


class CollectionDownloadLookupTests(unittest.TestCase):
    def _state(self, downloads, mods=None):
        return {
            "persistent": {
                "downloads": {"files": downloads},
                "mods": {"skyrimse": mods or {}},
            }
        }

    def assert_profile_transfer_equivalent(self, state, mod):
        """Compare Collections with Profile Transfer's exact selection + lookup."""
        record = mod if isinstance(mod, dict) else {}
        attrs = record.get("attributes") if isinstance(record.get("attributes"), dict) else {}
        archive_id, _source = _pick([record, attrs], ("archiveId", "downloadId"))
        files = state["persistent"]["downloads"]["files"]
        expected = files.get(str(archive_id)) if archive_id is not None else None
        expected_archive_id = str(archive_id) if archive_id is not None else None
        actual_archive_id, actual_download = _download_for_mod(state, mod)
        self.assertEqual(actual_archive_id, expected_archive_id)
        self.assertEqual(actual_download, expected if isinstance(expected, dict) else {})

    def test_reads_archive_id_from_installed_record_like_profile_transfer(self):
        state = self._state({"archive-record": {"marker": "found"}})
        mod = {"id": "mod-a", "archiveId": "archive-record", "attributes": {}}
        self.assertEqual(_profile_transfer_archive_id(mod), "archive-record")
        self.assert_profile_transfer_equivalent(state, mod)
        archive_id, download = _download_for_mod(state, mod)
        self.assertEqual(archive_id, "archive-record")
        self.assertEqual(download.get("marker"), "found")

    def test_reads_legacy_download_id_from_installed_record_like_profile_transfer(self):
        state = self._state({"legacy-download": {"marker": "found"}})
        mod = {"id": "mod-a", "downloadId": "legacy-download", "attributes": {}}
        self.assert_profile_transfer_equivalent(state, mod)
        archive_id, download = _download_for_mod(state, mod)
        self.assertEqual(archive_id, "legacy-download")
        self.assertEqual(download.get("marker"), "found")

    def test_reads_archive_id_from_attributes_like_profile_transfer(self):
        state = self._state({"attributes-archive": {"marker": "found"}})
        mod = {"id": "mod-a", "attributes": {"archiveId": "attributes-archive"}}
        self.assert_profile_transfer_equivalent(state, mod)
        archive_id, download = _download_for_mod(state, mod)
        self.assertEqual(archive_id, "attributes-archive")
        self.assertEqual(download.get("marker"), "found")

    def test_reads_download_id_from_attributes_like_profile_transfer(self):
        state = self._state({"attributes-download": {"marker": "found"}})
        mod = {"id": "mod-a", "attributes": {"downloadId": "attributes-download"}}
        self.assert_profile_transfer_equivalent(state, mod)
        archive_id, download = _download_for_mod(state, mod)
        self.assertEqual(archive_id, "attributes-download")
        self.assertEqual(download.get("marker"), "found")

    def test_uses_profile_transfer_object_and_field_precedence_exactly(self):
        mod = {
            "archiveId": "record-archive",
            "downloadId": "record-download",
            "attributes": {
                "archiveId": "attributes-archive",
                "downloadId": "attributes-download",
            },
        }
        self.assertEqual(_profile_transfer_archive_id(mod), "record-archive")
        mod_without_record_archive = {
            "downloadId": "record-download",
            "attributes": {
                "archiveId": "attributes-archive",
                "downloadId": "attributes-download",
            },
        }
        self.assertEqual(_profile_transfer_archive_id(mod_without_record_archive), "record-download")
        attrs_only = {"attributes": {"archiveId": "attributes-archive", "downloadId": "attributes-download"}}
        self.assertEqual(_profile_transfer_archive_id(attrs_only), "attributes-archive")

    def test_stale_primary_archive_id_is_not_replaced_by_secondary_download_id(self):
        state = self._state({"valid-download": {"marker": "must-not-be-guessed"}})
        mod = {
            "archiveId": "stale-archive-id",
            "attributes": {"downloadId": "valid-download"},
        }
        self.assert_profile_transfer_equivalent(state, mod)
        archive_id, download = _download_for_mod(state, mod)
        self.assertEqual(archive_id, "stale-archive-id")
        self.assertEqual(download, {})

    def test_ignores_installed_mod_key_as_download_source(self):
        state = self._state({
            "download-row": {"installed": {"modId": "vortex-mod-key"}, "marker": "must-not-be-used"}
        })
        mod = {"id": "record-id", "attributes": {}}
        self.assert_profile_transfer_equivalent(state, mod)
        archive_id, download = _download_for_mod(state, mod)
        self.assertIsNone(archive_id)
        self.assertEqual(download, {})

    def test_ignores_nexus_filename_and_md5_as_download_source(self):
        state = self._state({
            "candidate": {
                "fileMD5": "abcd",
                "modInfo": {"meta": {"fileName": "Example-123-1.0.7z", "details": {"modId": "123", "fileId": "456"}}},
            }
        })
        mod = {"attributes": {"modId": "123", "fileId": "456", "fileName": "Example-123-1.0.7z", "fileMD5": "abcd"}}
        self.assert_profile_transfer_equivalent(state, mod)
        archive_id, download = _download_for_mod(state, mod)
        self.assertIsNone(archive_id)
        self.assertEqual(download, {})

    def test_collection_rule_related_mod_search_uses_profile_transfer_link_id(self):
        record = {
            "id": "mod-a",
            "attributes": {"downloadId": "linked-download"},
        }
        state = self._state({}, mods={"mod-key-a": record})
        key, found = _find_related_mod_record(
            state, "skyrimse", {"archiveId": "linked-download"}
        )
        self.assertEqual(key, "mod-key-a")
        self.assertEqual(found, record)

    def test_profile_export_does_not_infer_download_from_installed_mod_key(self):
        state = {
            "persistent": {
                "mods": {"skyrimse": {
                    "vortex-mod-key": {
                        "id": "different-record-id",
                        "attributes": {"modName": "Linked Mod", "version": "1.0"},
                    },
                }},
                "profiles": {"profile-1": {
                    "id": "profile-1", "gameId": "skyrimse", "name": "Test",
                    "modState": {"vortex-mod-key": {"enabled": True}},
                }},
                "downloads": {"files": {
                    "download-row": {
                        "installed": {"modId": "vortex-mod-key"},
                        "modInfo": {"meta": {"fileName": "Linked Mod-123-1.0.7z"}},
                    },
                }},
            },
        }
        logger = logging.getLogger("test.collection.profile_transfer_download_semantics")
        with tempfile.TemporaryDirectory(prefix="mvtb-collection-profile-transfer-source-") as temporary:
            output = Path(temporary) / "profile-data.json"
            with self.assertLogs(logger, level="INFO") as captured:
                export_vortex_profile_as_collection_bundle(
                    state, "skyrimse", "profile-1", output, logger, export_format="profile_data",
                )
            manifest, _members = read_bundle_contents(output)
        log_text = "\n".join(captured.output)
        self.assertIn("without a linked local downloads.files record", log_text)
        self.assertNotIn("installed_mod_key", log_text)
        exported_mod = manifest["mods"][0]
        vortex_ext = exported_mod["extensions"]["vortex"]
        self.assertIsNone(vortex_ext["archiveId"])
        self.assertEqual(vortex_ext["downloadMetadata"], {})


if __name__ == "__main__":
    unittest.main()
