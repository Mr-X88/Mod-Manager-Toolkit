# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import configparser
import logging
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.companion import (
    EXPORT_FORMAT,
    _manifest_base,
    apply_to_mo2,
    vortex_export_to_manifest,
)
from mo2_vortex_bridge.mod_matching import ModMatchingContext
from mo2_vortex_bridge.selection import apply_export_selection, apply_manifest_selection
from mo2_vortex_bridge.vortex_direct import (
    _attach_download_metadata,
    _build_new_vortex_mod_record,
    _merge_selected_vortex_metadata,
)


LOGGER = logging.getLogger("test.profile-transfer-metadata-selection")
LOGGER.addHandler(logging.NullHandler())


class ProfileTransferMetadataSelectionTests(unittest.TestCase):
    def _all_metadata_off(self):
        return {
            "mod_name": False,
            "archive": False,
            "identifiers": False,
            "version": False,
            "categories": False,
            "mod_type": False,
            "source": False,
            "fomod": False,
        }

    def test_vortex_export_private_match_identity_obeys_metadata_selection(self):
        source_export = {
            "format": EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim Special Edition"},
            "profile": {"id": "source-profile", "name": "Source"},
            "activeOnly": True,
            "mods": [{
                "id": "source-vortex-key",
                "name": "Original Display Name",
                "enabled": True,
                "version": "4.2.1",
                "archiveName": "Original-Display-Name-123-456-4.2.1.7z",
                "archiveFormat": "7z",
                "nexusModId": "123",
                "nexusFileId": "456",
            }],
        }
        selection = self._all_metadata_off()
        selection.update({"version": True})
        filtered = apply_export_selection(
            source_export, selection, LOGGER,
            preserve_matching_identity=True,
        )
        manifest, _members = vortex_export_to_manifest(filtered, None, LOGGER)
        mod = manifest["mods"][0]

        self.assertEqual(mod["name"], "Vortex Mod source-vortex-key")
        self.assertEqual(mod["version"], "4.2.1")
        self.assertIsNone(mod["archive"])
        self.assertIsNone(mod["identifiers"]["nexusModId"])
        self.assertEqual(
            mod["extensions"]["transferBridge"]["matchingIdentity"],
            {"version": "4.2.1"},
        )
        self.assertEqual(
            mod["extensions"]["transferBridge"]["matchingSelection"]["mod_name"],
            False,
        )

        # The checked Version field can still be used by configured matching,
        # but the unchecked Mod Name field (including the generated placeholder)
        # must not participate.
        context = ModMatchingContext([["version"]], LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"destination-key": {"attributes": {
            "customFileName": "Original Display Name",
            "modName": "Original Display Name",
            "version": "4.2.1",
        }}})
        found = context.find_candidates(mod, configured_rules_only=True)
        self.assertEqual([key for key, _value in found], ["destination-key"])
        self.assertFalse(context.last_source_matching_fields["name"]["available"])
        self.assertEqual(context.last_source_matching_fields["version"]["value"], "4.2.1")
        name_context = ModMatchingContext([["name"]], LOGGER, game_id="skyrimse")
        name_context.add_vortex_targets({"destination-key": {"attributes": {
            "customFileName": "Vortex Mod source-vortex-key",
        }}})
        self.assertEqual(name_context.find_candidates(mod, configured_rules_only=True), [])

    def test_manifest_filter_captures_identity_before_clearing_source_metadata(self):
        manifest = _manifest_base("skyrimse", "Skyrim", "mo2", "Source", "test")
        manifest["mods"] = [{
            "id": "mo2-source-ref",
            "name": "Target Mod [v2.0]",
            "version": "2.0",
            "archive": {"fileName": "Target-Mod-123-456-2.0.7z", "format": "7z"},
            "identifiers": {"nexusModId": "123", "nexusFileId": "456", "other": {}},
            "categories": [{"id": "10", "name": "Body", "path": [{"name": "Body"}]}],
            "modType": "custom-type",
            "source": {"kind": "nexus", "name": "Nexus", "url": "https://nexusmods.com/mods/123"},
            "fomod": {"selectionState": "known"},
        }]
        selection = self._all_metadata_off()
        selection["archive"] = True
        filtered = apply_manifest_selection(
            manifest, selection, LOGGER,
            preserve_matching_identity=True,
        )
        record = filtered["mods"][0]
        identity = record["extensions"]["transferBridge"]["matchingIdentity"]
        self.assertEqual(identity, {
            "archive_filename": "Target-Mod-123-456-2.0.7z",
            "archive_format": "7z",
        })
        self.assertEqual(record["archive"]["fileName"], "Target-Mod-123-456-2.0.7z")
        self.assertEqual(record["categories"], [])
        self.assertIsNone(record["modType"])
        self.assertIsNone(record["source"])
        self.assertIsNone(record["fomod"])

        context = ModMatchingContext([["archive_filename"]], LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"target": {"attributes": {
            "fileName": "Target-Mod-123-456-2.0.7z",
        }}})
        found = context.find_candidates(record, configured_rules_only=True)
        self.assertEqual([key for key, _value in found], ["target"])
        self.assertFalse(context.last_source_matching_fields["name"]["available"])

    def test_identifiers_checkbox_disables_vortex_source_key_identity_matching(self):
        manifest = _manifest_base("skyrimse", "Skyrim", "vortex", "Source", "test")
        manifest["mods"] = [{
            "id": "source-ref", "name": "Generated Name",
            "identifiers": {"nexusModId": None, "nexusFileId": None, "other": {}},
            "extensions": {"vortex": {"vortexModKey": "source-instance-key"}},
        }]
        selection = self._all_metadata_off()
        selection["mod_name"] = True
        filtered = apply_manifest_selection(
            manifest, selection, LOGGER, preserve_matching_identity=True,
        )
        context = ModMatchingContext([], LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"source-instance-key": {
            "id": "source-instance-key",
            "attributes": {"name": "source-instance-key", "customFileName": "Generated Name"},
        }})
        self.assertEqual(context.find_candidates(filtered["mods"][0]), [])
        self.assertIsNone(context.last_source_matching_fields["vortex_mod_id"]["value"])

    def test_vortex_existing_mod_preserves_every_unchecked_metadata_group(self):
        existing = {
            "id": "target-key", "type": "target-type", "state": "installed",
            "installationPath": "target-key", "rules": [],
            "fileOverrides": [{"fileName": "existing.nif", "winner": True}],
            "attributes": {
                "name": "target-key", "modName": "Existing Name", "customFileName": "Existing Name",
                "logicalFileName": "Existing Logical", "fileName": "Existing.7z",
                "fileMD5": "old-md5", "fileSize": 100,
                "modId": 10, "fileId": 20, "newestFileId": 20,
                "version": "1.0", "source": "nexus", "homepage": "https://old.invalid",
                "url": "https://old.invalid", "category": "old-category",
                "installerChoices": {"old": True},
            },
        }
        source = {
            "id": "source-ref", "name": "New Name", "version": "9.0",
            "archive": {"fileName": "New.7z", "format": "7z", "fileMD5": "new-md5", "sizeBytes": 900},
            "identifiers": {"nexusModId": "99", "nexusFileId": "88", "other": {}},
            "categories": [{"id": "new-category", "name": "New Category"}],
            "modType": "source-type",
            "source": {"kind": "website", "name": "Website", "url": "https://new.invalid"},
            "fomod": {"selectionState": "known", "rawVortexChoices": {"new": True}},
            "fileOverrides": [{"fileName": "new.nif", "winner": False}],
            "extensions": {"vortex": {
                "modTypeId": "source-type",
                "fileOverrides": [{"fileName": "new.nif", "winner": False}],
            }},
        }
        selection = self._all_metadata_off()
        selection["mod_rules"] = False
        merged = _merge_selected_vortex_metadata(
            existing, source, "skyrimse", 1_700_000_000_000, "target-key", selection,
        )
        attrs = merged["attributes"]
        for field in (
            "modName", "customFileName", "logicalFileName", "fileName", "fileMD5", "fileSize",
            "modId", "fileId", "newestFileId", "version", "source", "homepage", "url",
            "category", "installerChoices",
        ):
            self.assertEqual(attrs.get(field), existing["attributes"].get(field), field)
        self.assertEqual(merged["type"], "target-type")
        self.assertEqual(merged["fileOverrides"], existing["fileOverrides"])

    def test_new_vortex_mod_does_not_receive_unchecked_metadata(self):
        source = {
            "id": "source-ref", "name": "New Name", "version": "9.0",
            "archive": {"fileName": "New.7z", "format": "7z", "fileMD5": "new-md5", "sizeBytes": 900},
            "identifiers": {"nexusModId": "99", "nexusFileId": "88", "other": {}},
            "categories": [{"id": "new-category", "name": "New Category"}],
            "modType": "source-type",
            "source": {"kind": "website", "name": "Website", "url": "https://new.invalid"},
            "fomod": {"selectionState": "known", "rawVortexChoices": {"new": True}},
            "fileOverrides": [{"fileName": "new.nif", "winner": False}],
            "extensions": {"vortex": {"modTypeId": "source-type"}},
        }
        selection = self._all_metadata_off()
        selection["mod_rules"] = False
        result = _build_new_vortex_mod_record(
            source, "destination-generated-key", "skyrimse", 1_700_000_000_000, 900, selection,
        )
        attrs = result["attributes"]
        for field in (
            "modName", "customFileName", "logicalFileName", "fileName", "fileMD5", "fileSize",
            "modId", "fileId", "newestFileId", "version", "source", "homepage", "url",
            "category", "installerChoices",
        ):
            self.assertNotIn(field, attrs, field)
        self.assertEqual(result["type"], "")
        self.assertEqual(result["fileOverrides"], [])
        self.assertEqual(attrs["name"], "destination-generated-key")

    def test_archive_checkbox_prevents_vortex_download_row_creation(self):
        source = {
            "id": "source-ref", "name": "Mod", "archive": {"fileName": "Mod.7z"},
            "extensions": {"vortex": {"downloadMetadata": {"localPath": "Mod.7z"}}},
        }
        new_downloads = {}
        result = _attach_download_metadata(
            source, "target-key", "skyrimse", 1_700_000_000_000,
            {}, new_downloads, set(), LOGGER,
            transfer_selection={"archive": False},
        )
        self.assertIsNone(result)
        self.assertEqual(new_downloads, {})

    def test_mo2_target_writer_respects_all_metadata_checkboxes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            target = mods_dir / "Target Mod"
            target.mkdir(parents=True)
            target_ini = target / "meta.ini"
            target_ini.write_text(
                "[General]\nname=Target Mod\nversion=1.0\ncategory=7\n"
                "installationFile=Old.7z\nmodid=12\nrepository=Nexus\n"
                "url=https://old.invalid\nhasCustomURL=true\n\n"
                "[Bridge Metadata]\nsourceFolderName=Old Name\narchiveName=Old.7z\n"
                "nexusModId=12\nnexusFileId=34\nversion=1.0\ncategoryId=7\n"
                "categoryName=Old Category\nmodTypeId=old-type\nsourceName=old\n"
                "sourceUrl=https://old.invalid\nfomodSelectionsJson={\"old\":true}\n",
                encoding="utf-8",
            )
            manifest = _manifest_base("skyrimse", "Skyrim", "vortex", "Source", "test")
            manifest["mods"] = [{
                "id": "source-ref", "name": "New Name", "version": "9.0",
                "archive": {"fileName": "New.7z", "format": "7z"},
                "identifiers": {"nexusModId": "99", "nexusFileId": "88", "other": {}},
                "categories": [{"id": "new-cat", "name": "New Category", "path": [{"name": "New Category"}]}],
                "modType": "new-type",
                "source": {"kind": "website", "name": "Website", "url": "https://new.invalid"},
                "fomod": {"selectionState": "known", "choices": {"new": True}},
                "dependencies": [{"name": "Required Mod"}],
                "extensions": {"vortex": {
                    "modTypeId": "new-type", "modRules": [{"type": "before"}],
                    "modAttributes": {"customFileName": "New Name", "modName": "New Name"},
                    "downloadMetadata": {"modInfo": {"meta": {"fileVersion": "9.0"}}},
                    "fileOverrides": [{"fileName": "new.nif"}],
                    "profileModState": {"enabled": True},
                }},
            }]
            selection = self._all_metadata_off()
            selection.update({"dependencies": False, "mod_rules": False, "mod_status": False})
            filtered = apply_manifest_selection(
                manifest, selection, LOGGER, preserve_matching_identity=True,
            )
            apply_to_mo2(
                root / "unused.mvtb", mods_dir, None, False, True, True, LOGGER,
                bundle_data=(filtered, {}),
                precomputed_target_by_mod_ref={"source-ref": target},
            )

            ini = configparser.ConfigParser(interpolation=None)
            ini.optionxform = str.lower
            ini.read(target_ini, encoding="utf-8")
            general = ini["General"]
            custom = ini["Bridge Metadata"]
            self.assertEqual(general.get("version"), "1.0")
            self.assertEqual(general.get("category"), "7")
            self.assertEqual(general.get("installationfile"), "Old.7z")
            self.assertEqual(general.get("modid"), "12")
            self.assertEqual(general.get("url"), "https://old.invalid")
            self.assertEqual(custom.get("sourcefoldername"), "Old Name")
            self.assertEqual(custom.get("archivename"), "Old.7z")
            self.assertEqual(custom.get("nexusmodid"), "12")
            self.assertEqual(custom.get("nexusfileid"), "34")
            self.assertEqual(custom.get("version"), "1.0")
            self.assertEqual(custom.get("categoryname"), "Old Category")
            self.assertEqual(custom.get("modtypeid"), "old-type")
            self.assertEqual(custom.get("sourcename"), "old")
            self.assertEqual(custom.get("sourceurl"), "https://old.invalid")
            self.assertEqual(custom.get("fomodselectionsjson"), '{"old":true}')

    def test_mo2_writer_sanitizes_raw_vortex_sidecar_against_checkbox_selection(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            target = mods_dir / "Target Mod"
            target.mkdir(parents=True)
            (target / "meta.ini").write_text("[General]\nname=Target Mod\n", encoding="utf-8")
            manifest = _manifest_base("skyrimse", "Skyrim", "vortex", "Source", "test")
            manifest["extensions"]["transferSelection"] = self._all_metadata_off()
            manifest["mods"] = [{
                "id": "source-ref", "name": "Synthetic Source Name", "version": "9.0",
                "archive": {"fileName": "New.7z", "format": "7z"},
                "identifiers": {"nexusModId": "99", "nexusFileId": "88", "other": {}},
                "categories": [{"id": "new-cat", "name": "New Category"}],
                "modType": "new-type",
                "source": {"kind": "website", "name": "Website", "url": "https://new.invalid"},
                "extensions": {"vortex": {
                    "vortexModKey": "source-instance-key", "archiveId": "source-archive-id",
                    "modAttributes": {
                        "name": "source-instance-key", "modName": "Synthetic Source Name",
                        "customFileName": "Synthetic Source Name", "logicalFileName": "Synthetic Source Name",
                        "fileName": "New.7z", "fileMD5": "new-md5", "fileSize": 900,
                        "modId": 99, "fileId": 88, "newestFileId": 88, "version": "9.0",
                        "source": "website", "homepage": "https://new.invalid",
                        "url": "https://new.invalid", "category": "new-cat",
                        "installerChoices": {"new": True},
                    },
                    "downloadMetadata": {"modInfo": {"meta": {
                        "fileVersion": "9.0", "sourceURI": "nxm://skyrimse/mods/99/files/88",
                        "details": {"modId": 99, "fileId": 88, "category": "new-cat",
                                    "homepage": "https://new.invalid"},
                    }}},
                }},
            }]
            apply_to_mo2(
                root / "unused.mvtb", mods_dir, None, False, True, True, LOGGER,
                bundle_data=(manifest, {}),
                precomputed_target_by_mod_ref={"source-ref": target},
            )
            ini = configparser.ConfigParser(interpolation=None)
            ini.optionxform = str.lower
            ini.read(target / "meta.ini", encoding="utf-8")
            custom = ini["Bridge Metadata"]
            self.assertEqual(custom.get("vortexmodkey", ""), "")
            self.assertEqual(custom.get("vortexmodattributesjson", ""), "")
            self.assertEqual(custom.get("vortexdownloadmetadatajson", ""), "")
            self.assertEqual(custom.get("vortexarchiveid", ""), "")



if __name__ == "__main__":
    unittest.main()
