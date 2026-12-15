# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge import collection_transfer, transfer
from mo2_vortex_bridge.bundle import create_bundle, read_bundle_contents
from mo2_vortex_bridge.companion import _manifest_base


class CollectionMissingMetadataFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.logger = logging.getLogger("test.collection.missing-metadata")
        self.temp = tempfile.TemporaryDirectory(prefix="mvtb-collection-metadata-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_incomplete_nexus_identity_becomes_native_manual_collection_mod(self):
        record = {
            "id": "mo2-mod-1", "name": "(Body) Test Mod", "version": None,
            "archive": None,
            "identifiers": {"nexusModId": 12345, "nexusFileId": None, "other": {}},
            "source": {"kind": "nexus", "url": "https://www.nexusmods.com/skyrimspecialedition/mods/12345"},
            "extensions": {"vortex": {"modAttributes": {"modId": 12345, "modName": "Test Mod"}}},
        }
        native = collection_transfer._native_collection_mod_from_manifest_record(
            record, "skyrimspecialedition",
        )
        self.assertEqual(native["name"], "(Body) Test Mod")
        self.assertEqual(native["version"], "1.0.0")
        self.assertEqual(native["domainName"], "skyrimspecialedition")
        self.assertEqual(native["source"]["type"], "browse")
        self.assertNotIn("modId", native["source"])
        self.assertNotIn("fileId", native["source"])
        self.assertEqual(native["source"]["url"], record["source"]["url"])
        rule = collection_transfer._native_collection_member_rule(native)
        self.assertEqual(rule["type"], "requires")
        self.assertEqual(rule["downloadHint"]["mode"], "browse")
        self.assertEqual(rule["reference"]["fileExpression"], "(Body) Test Mod")
        self.assertNotIn("repo", rule["reference"])

    def test_non_nexus_external_source_is_preserved_as_browse(self):
        record = {
            "id": "mo2-github-mod", "name": "GitHub Mod", "version": "3.2",
            "archive": {"fileName": "GitHub-Mod-v3.2.zip", "sizeBytes": 456},
            "identifiers": {"nexusModId": None, "nexusFileId": None, "other": {}},
            "source": {"kind": "website", "name": "github", "url": "https://github.com/example/mod"},
            "metadata": {"fileMD5": "0123456789abcdef0123456789abcdef", "fileSize": 456},
        }
        native = collection_transfer._native_collection_mod_from_manifest_record(record, "skyrimse")
        self.assertEqual(native["source"]["type"], "browse")
        self.assertEqual(native["source"]["url"], "https://github.com/example/mod")
        self.assertEqual(native["source"]["fileExpression"], "GitHub-Mod-v3")
        self.assertEqual(native["source"]["md5"], "0123456789abcdef0123456789abcdef")
        self.assertEqual(native["source"]["fileSize"], 456)
        self.assertNotIn("modId", native["source"])
        self.assertNotIn("fileId", native["source"])

    def test_missing_optional_source_metadata_stays_manual_without_error(self):
        record = {
            "id": "mo2-local-mod", "name": "Locally Created Mod", "version": None,
            "archive": None, "identifiers": {"nexusModId": None, "nexusFileId": None, "other": {}},
            "source": None, "metadata": {}, "extensions": {"mo2": {"installedFiles": []}},
        }
        native = collection_transfer._native_collection_mod_from_manifest_record(record, "skyrimse")
        self.assertEqual(native["source"]["type"], "manual")
        self.assertEqual(native["name"], "Locally Created Mod")
        self.assertEqual(native["version"], "1.0.0")

    def test_complete_nexus_pair_is_native_nexus_source(self):
        record = {
            "id": "mo2-mod-2", "name": "Nexus Mod", "version": "2.5", 
            "archive": {"fileName": "Nexus-Mod-321-99-2-5.7z", "sizeBytes": 234},
            "identifiers": {"nexusModId": 321, "nexusFileId": 99, "other": {}},
            "source": {"kind": "nexus"},
        }
        native = collection_transfer._native_collection_mod_from_manifest_record(
            record, "skyrimspecialedition",
        )
        self.assertEqual(native["source"]["type"], "nexus")
        self.assertEqual(native["source"]["modId"], 321)
        self.assertEqual(native["source"]["fileId"], 99)
        self.assertEqual(native["source"]["fileExpression"], "Nexus-Mod-321-99-2-5")
        rule = collection_transfer._native_collection_member_rule(native, "1704")
        self.assertEqual(rule["reference"]["gameId"], 1704)
        self.assertEqual(rule["reference"]["repo"]["repository"], "nexus")
        self.assertEqual(rule["reference"]["repo"]["fileId"], "99")
        self.assertNotIn("downloadHint", rule)

    def test_mo2_profile_export_contains_native_vortex_collection_even_without_ids(self):
        manifest = _manifest_base(
            "skyrimse", "skyrimspecialedition", "mo2", "MO2 Test Profile", "test",
        )
        manifest["mods"] = [
            {
                "id": "a", "name": "(Body) Source Mod", "archive": None,
                "identifiers": {"nexusModId": None, "nexusFileId": None, "other": {}},
                "version": None, "source": None,
                "extensions": {"vortex": {"modRules": [{
                    "type": "before",
                    "reference": {
                        "id": "old-b", "idHint": "old-b",
                        "mvtbTargetDescriptor": {
                            "id": "b", "name": "(Code) Target Mod", "version": "2.0",
                            "archive": None,
                            "identifiers": {"nexusModId": None, "nexusFileId": None, "other": {}},
                        },
                    },
                }] }},
            },
            {
                "id": "b", "name": "(Code) Target Mod", "archive": None,
                "identifiers": {"nexusModId": None, "nexusFileId": None, "other": {}},
                "version": "2.0", "source": None, "extensions": {},
            },
        ]
        manifest["profiles"] = [{
            "id": "p", "name": "MO2 Test Profile", "manager": "mo2",
            "gameDomain": "skyrimse", "mods": [
                {"modRef": "a", "enabled": True, "priority": 10},
                {"modRef": "b", "enabled": True, "priority": 20},
            ], "extensions": {},
        }]
        source_bundle = self.root / "source.mvtb"
        output_bundle = self.root / "collection.mvtb"

        def fake_export(*_args, **kwargs):
            create_bundle(kwargs.get("output") or _args[3], manifest, text_format=True)
            return {"mods": 2}

        with patch.object(transfer, "export_mo2_bundle", side_effect=fake_export):
            result = collection_transfer.export_mo2_profile_as_collection_bundle(
                self.root / "MO2", "MO2 Test Profile", "skyrimse", output_bundle,
                self.logger,
            )
        exported, _extras = read_bundle_contents(output_bundle)
        info = exported["extensions"]["vortexCollection"]
        native = info["nativeCollection"]
        self.assertEqual(result["mods"], 2)
        self.assertEqual(set(native), {"info", "mods", "modRules"})
        self.assertEqual(set(native["info"]), {
            "author", "authorUrl", "name", "description", "installInstructions", "domainName",
        })
        self.assertEqual(len(native["mods"]), 2)
        self.assertTrue(all(item["source"]["type"] == "manual" for item in native["mods"]))
        self.assertTrue(all(item["name"] and item["version"] and item["domainName"] for item in native["mods"]))
        self.assertEqual(len(info["rules"]), 2)
        self.assertEqual(len(native["modRules"]), 1)
        self.assertEqual(native["modRules"][0]["type"], "before")
        self.assertTrue(native["modRules"][0]["source"]["fileExpression"])
        self.assertEqual(native["modRules"][0]["reference"]["fileExpression"], "(Code) Target Mod")
        self.assertEqual(len(info["nativeModMap"]), 2)


    def test_mo2_profile_export_keeps_conflicting_vortex_profile_ids_per_mod(self):
        from mo2_vortex_bridge.companion import export_mo2
        from mo2_vortex_bridge.selection import DEFAULT_SELECTION

        mods = self.root / "mods"
        profile = self.root / "profiles" / "MixedProfile"
        mods.mkdir()
        profile.mkdir(parents=True)
        for name, profile_id in (("Mod A", "vortex-profile-a"), ("Mod B", "vortex-profile-b")):
            mod_dir = mods / name
            mod_dir.mkdir()
            (mod_dir / "meta.ini").write_text(
                f"[General]\nname={name}\nversion=1.0\n"
                f"[Bridge Metadata]\nvortexProfileId={profile_id}\n",
                encoding="utf-8",
            )
        # A disabled MO2 separator has no physical mod folder and must not be
        # reported as a missing disabled mod during profile membership parsing.
        (profile / "modlist.txt").write_text(
            "+Mod A\n-DLCs and CC_separator\n+Mod B\n", encoding="utf-8",
        )
        selection = {key: False for key in DEFAULT_SELECTION}
        selection.update({"mod_name": True, "profile_membership": True, "mod_rules": True})
        output = self.root / "mixed-profile.mvtb"
        with self.assertLogs("test.collection.profile-id-provenance", level="WARNING") as captured:
            export_mo2(
                mods, profile, "skyrimse", "MixedProfile", None, None, output,
                logging.getLogger("test.collection.profile-id-provenance"), selection=selection,
            )
        manifest, _ = read_bundle_contents(output)
        vortex_profile = manifest["profiles"][0]["extensions"]["vortex"]
        self.assertIsNone(vortex_profile["profileId"])
        profile_ids_by_mod = {
            item["name"]: item["extensions"]["vortex"]["provenance"]["sourceProfileId"]
            for item in manifest["mods"]
        }
        self.assertEqual(profile_ids_by_mod, {
            "Mod A": "vortex-profile-a", "Mod B": "vortex-profile-b",
        })
        warning_text = "\n".join(captured.output)
        self.assertIn("omitting the profile-wide ID", warning_text)
        self.assertNotIn("missing mod folder: DLCs and CC_separator", warning_text)
        self.assertEqual(len(manifest["profiles"][0]["mods"]), 2)

    def test_mo2_separator_name_detection_is_case_and_whitespace_insensitive(self):
        from mo2_vortex_bridge.companion import _is_mo2_separator_name
        self.assertTrue(_is_mo2_separator_name("DLCs and CC_separator"))
        self.assertTrue(_is_mo2_separator_name("DLCs and CC_SEPARATOR  "))
        self.assertFalse(_is_mo2_separator_name("DLCs and CC"))



if __name__ == "__main__":
    unittest.main()
