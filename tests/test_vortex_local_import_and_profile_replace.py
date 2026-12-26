# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge import vortex_direct


LOGGER = logging.getLogger("test.vortex-local-import-profile-replace")


class VortexLocalImportAndProfileReplaceTests(unittest.TestCase):
    def test_existing_mod_version_mismatch_stages_mo2_files_under_same_vortex_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_mods = root / "MO2" / "mods"
            source_folder = source_mods / "Mod Alpha"
            source_folder.mkdir(parents=True)
            (source_folder / "new-from-mo2.txt").write_text("MO2 payload", encoding="utf-8")

            staging_root = root / "Vortex" / "mods" / "skyrimse"
            existing_key = "existing-vortex-mod-id"
            existing_folder = staging_root / existing_key
            existing_folder.mkdir(parents=True)
            (existing_folder / "old-vortex-file.txt").write_text("old Vortex payload", encoding="utf-8")

            source_record = {
                "id": "mo2-mod-alpha",
                "name": "Mod Alpha",
                "version": "2.0",
                "archive": {"fileName": "mod-alpha-archive.7z", "fileMD5": "new-md5", "sizeBytes": 12},
                "extensions": {"mo2": {"sourceFolderName": "Mod Alpha"}},
            }
            target_record = {
                "id": existing_key,
                "state": "installed",
                "type": "",
                "installationPath": existing_key,
                "attributes": {
                    "name": existing_key,
                    "modName": "Mod Alpha",
                    "customFileName": "Mod Alpha",
                    "fileName": "mod-alpha-archive.7z",
                    "version": "1.0",
                    "modSize": 17,
                },
                "rules": [{"type": "before", "reference": {"id": "other-mod"}}],
                "fileOverrides": [{"file": "keep.txt", "winner": True}],
            }
            manifest = {
                "source": {"manager": "mo2"},
                "game": {"domain": "skyrimse"},
                "profiles": [{"name": "MO2 Profile", "mods": [
                    {"modRef": "mo2-mod-alpha", "enabled": True, "priority": 0},
                ]}],
                "mods": [source_record],
                "extensions": {"transferSelection": {
                    "profile_membership": True,
                    "version": True,
                    "mod_name": True,
                    "archive": True,
                    "mod_type": True,
                }},
            }
            target_state = {
                "persistent": {
                    "mods": {"skyrimse": {existing_key: target_record}},
                    "profiles": {},
                    "downloads": {"files": {}},
                },
                "settings": {},
            }

            patch, report, temporary_folders, new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest,
                source_root=root / "MO2",
                target_state=target_state,
                game_id="skyrimse",
                staging_root=staging_root,
                target_profile_name="Imported profile",
                use_hardlinks=False,
                logger=LOGGER,
                include_mod_rules=False,
                include_mod_files=True,
                defer_profile_activation=True,
                source_mods_root_override=source_mods,
                matching_rows=[["name"]],
            )

            self.assertEqual(len(temporary_folders), 1)
            self.assertEqual(report["modsCreated"], 0)
            self.assertEqual(report["modsReused"], 1)
            self.assertEqual(report["modsUpdated"], 1)
            self.assertIn(existing_key, new_mods)
            self.assertEqual(new_mods[existing_key]["id"], existing_key)
            self.assertEqual(new_mods[existing_key]["attributes"]["version"], "2.0")
            self.assertEqual(new_mods[existing_key]["rules"], target_record["rules"])
            self.assertEqual(new_mods[existing_key]["fileOverrides"], target_record["fileOverrides"])
            self.assertEqual(
                report["targetFileMaterializationBySourceRef"]["mo2-mod-alpha"]["mode"],
                "replaced_existing_vortex_folder_from_mo2",
            )
            self.assertTrue(report["stageReplaceExistingByTemporary"][str(temporary_folders[0])])
            # Preparation is non-destructive; the old live folder remains until the commit phase.
            self.assertTrue((existing_folder / "old-vortex-file.txt").is_file())
            staged = temporary_folders[0]
            self.assertEqual((staged / "new-from-mo2.txt").read_text(encoding="utf-8"), "MO2 payload")

            backup_root = root / "backup"
            created, replaced = vortex_direct._commit_staged_mod_folders(
                temporary_folders, report, staging_root, backup_root, LOGGER,
            )
            self.assertEqual(created, [existing_folder])
            self.assertEqual(len(replaced), 1)
            self.assertFalse((existing_folder / "old-vortex-file.txt").exists())
            self.assertEqual((existing_folder / "new-from-mo2.txt").read_text(encoding="utf-8"), "MO2 payload")
            self.assertTrue((replaced[0][0] / "old-vortex-file.txt").is_file())

            vortex_direct._rollback_staged_mod_folders(created, replaced, LOGGER)
            self.assertTrue((existing_folder / "old-vortex-file.txt").is_file())
            self.assertFalse((existing_folder / "new-from-mo2.txt").exists())

    def test_verified_collection_sidecar_folder_override_is_used_by_profile_transfer_stager(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sidecar_root = root / "verified-sidecar" / "mods"
            source_folder = sidecar_root / "manifest-folder-name"
            source_folder.mkdir(parents=True)
            (source_folder / "meshes" / "payload.nif").parent.mkdir(parents=True)
            (source_folder / "meshes" / "payload.nif").write_bytes(b"verified collection payload")
            target_staging = root / "Vortex" / "mods"
            manifest = {
                "source": {"manager": "mo2"},
                "game": {"domain": "skyrimse"},
                "profiles": [{"name": "Collection internal", "mods": [
                    {"modRef": "source-mod", "enabled": True, "priority": 0},
                ]}],
                "mods": [{
                    "id": "source-mod", "name": "Sidecar Mod", "version": "1.0",
                    "archive": None,
                    "identifiers": {"nexusModId": None, "nexusFileId": None, "other": {}},
                    # Intentionally unusable MO2 source name: the sidecar index
                    # must override this guessed path exactly as exported.
                    "extensions": {"mo2": {"sourceFolderName": "not-the-sidecar-folder"}},
                }],
                "extensions": {"transferSelection": {"profile_membership": True}},
            }
            state = {
                "persistent": {"mods": {"skyrimse": {}}, "profiles": {}, "downloads": {"files": {}}},
                "settings": {},
            }
            _patch_data, report, temporary_folders, _new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest,
                source_root=sidecar_root.parent,
                target_state=state,
                game_id="skyrimse",
                staging_root=target_staging,
                target_profile_name="Collection internal only",
                use_hardlinks=False,
                logger=LOGGER,
                include_mod_rules=False,
                include_mod_files=True,
                defer_profile_activation=True,
                source_mods_root_override=sidecar_root,
                source_folder_overrides_by_ref={"source-mod": source_folder},
            )
            self.assertIn("source-mod", report["modIdBySourceRef"])
            self.assertEqual(len(temporary_folders), 1)
            staged_payload = temporary_folders[0] / "meshes" / "payload.nif"
            self.assertEqual(staged_payload.read_bytes(), b"verified collection payload")
            for folder in temporary_folders:
                import shutil
                shutil.rmtree(folder, ignore_errors=True)

    def test_metadata_free_mo2_mod_can_be_created_in_new_vortex_profile_when_files_exist(self):
        """Optional Nexus IDs/archive metadata must not block profile creation when the MO2 files exist."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_mods = root / "MO2" / "mods"
            source_folder = source_mods / "Manual Mod"
            source_folder.mkdir(parents=True)
            (source_folder / "meshes.txt").write_text("payload", encoding="utf-8")
            target_state = {
                "persistent": {
                    "mods": {"skyrimse": {}},
                    "profiles": {},
                    "downloads": {"files": {}},
                },
                "settings": {},
            }
            manifest = {
                "source": {"manager": "mo2"},
                "game": {"domain": "skyrimse"},
                "profiles": [{"id": "mo2-profile", "name": "MO2 Profile", "mods": [
                    {"modRef": "manual-mod", "enabled": True, "priority": 0},
                ]}],
                "mods": [{
                    "id": "manual-mod", "name": "Manual Mod", "version": None,
                    "archive": None,
                    "identifiers": {"nexusModId": None, "nexusFileId": None, "other": {}},
                    "extensions": {"mo2": {"sourceFolderName": "Manual Mod"}},
                }],
                "extensions": {"transferSelection": {
                    "profile_membership": True, "version": True, "mod_name": True,
                    "archive": True, "mod_type": True,
                }},
            }

            patch_data, report, temporary_folders, new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest,
                source_root=root / "MO2",
                target_state=target_state,
                game_id="skyrimse",
                staging_root=root / "Vortex" / "mods" / "skyrimse",
                target_profile_name="Imported MO2 Profile",
                use_hardlinks=False,
                logger=LOGGER,
                include_mod_rules=False,
                include_mod_files=True,
                defer_profile_activation=True,
                source_mods_root_override=source_mods,
            )

            self.assertEqual(report["modsCreated"], 1)
            self.assertEqual(len(new_mods), 1)
            target_key = next(iter(new_mods))
            target_record = new_mods[target_key]
            self.assertEqual(target_record["state"], "installed")
            self.assertEqual(target_record["attributes"]["modName"], "Manual Mod")
            self.assertNotIn("modId", target_record["attributes"])
            self.assertNotIn("fileId", target_record["attributes"])
            self.assertIn(target_key, patch_data["persistent"]["profiles"][report["profileId"]]["modState"])
            self.assertTrue(temporary_folders)
            staged = temporary_folders[0]
            self.assertEqual((staged / "meshes.txt").read_text(encoding="utf-8"), "payload")

    def test_metadata_free_collection_can_create_vortex_profile_without_mod_file_sidecar(self):
        """Missing optional IDs without local mod payload should be a reported skip, not a fatal import error."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target_state = {
                "persistent": {
                    "mods": {"skyrimse": {}},
                    "profiles": {},
                    "downloads": {"files": {}},
                },
                "settings": {},
            }
            manifest = {
                "source": {"manager": "mo2"},
                "game": {"domain": "skyrimse"},
                "profiles": [{"id": "mo2-profile", "name": "MO2 Profile", "mods": [
                    {"modRef": "manual-mod", "enabled": True, "priority": 0},
                ]}],
                "mods": [{
                    "id": "manual-mod", "name": "Manual Mod", "version": None,
                    "archive": None,
                    "identifiers": {"nexusModId": None, "nexusFileId": None, "other": {}},
                    "extensions": {"mo2": {"sourceFolderName": "Manual Mod"}},
                }],
                "extensions": {"transferSelection": {"profile_membership": True}},
            }

            patch_data, report, temporary_folders, new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest,
                source_root=root / "MO2",
                target_state=target_state,
                game_id="skyrimse",
                staging_root=root / "Vortex" / "mods" / "skyrimse",
                target_profile_name="Imported MO2 Profile",
                use_hardlinks=False,
                logger=LOGGER,
                include_mod_rules=False,
                include_mod_files=False,
                defer_profile_activation=True,
            )

            self.assertEqual(report["modsSkippedNoFileTransfer"], 1)
            self.assertEqual(new_mods, {})
            self.assertEqual(temporary_folders, [])
            self.assertEqual(
                patch_data["persistent"]["profiles"][report["profileId"]]["modState"], {},
            )

    def test_equal_or_unknown_versions_do_not_trigger_local_replacement(self):
        self.assertFalse(vortex_direct._versions_differ_for_local_import(
            {"version": "v1.2.0"}, {"attributes": {"version": "1.2"}},
        ))
        for mo2, vortex in (("0.5.25.0", "0.5.25"), ("0.5.0.0b", "0.5b"), ("0.0.1.43.0.0", "1.43")):
            self.assertFalse(vortex_direct._versions_differ_for_local_import(
                {"version": mo2}, {"attributes": {"version": vortex}}), mo2)
        self.assertFalse(vortex_direct._versions_differ_for_local_import(
            {"version": "2.0"}, {"attributes": {}},
        ))
        self.assertTrue(vortex_direct._versions_differ_for_local_import(
            {"version": "2.0", "identifiers": {"nexusFileId": 5}}, {"attributes": {"version": "1.0", "fileId": 6}},
        ))
        self.assertFalse(vortex_direct._versions_differ_for_local_import(
            {"version": "2.0", "identifiers": {"nexusFileId": 5}}, {"attributes": {"version": "1.0", "fileId": 5}},
        ))
        self.assertTrue(vortex_direct._versions_differ_for_local_import(
            {"version": "2.0"}, {"attributes": {"version": "1.0"}},
        ))

    def test_confirmed_profile_overwrite_replaces_mod_state_and_preserves_other_profiles(self):
        existing_state = {"persistent": {"profiles": {
            "target-profile": {
                "id": "target-profile", "gameId": "skyrimse", "name": "Imported",
                "modState": {"stale-a": {"enabled": True}, "stale-b": {"enabled": False}},
                "features": {"extension.feature": True, "local_saves": True},
                "customNativeField": "keep",
                "rules": ["obsolete-invalid-profile-field"],
            },
            "unrelated-profile": {
                "id": "unrelated-profile", "gameId": "skyrimse", "name": "Other",
                "modState": {"other-mod": {"enabled": True}},
            },
        }}}
        incoming = {"persistent": {"profiles": {
            "target-profile": {
                "id": "target-profile", "gameId": "skyrimse", "name": "Imported",
                "modState": {"fresh-mo2-mod": {"enabled": True, "enabledTime": 123}},
                "features": {"local_saves": False, "local_game_settings": True},
                "lastActivated": 456,
            },
        }}}

        patch = vortex_direct._profile_overwrite_patch(existing_state, incoming, "target-profile")
        profiles = patch["persistent"]["profiles"]
        target = profiles["target-profile"]
        self.assertEqual(set(profiles), {"target-profile", "unrelated-profile"})
        self.assertEqual(set(target["modState"]), {"fresh-mo2-mod"})
        self.assertEqual(target["customNativeField"], "keep")
        self.assertEqual(target["features"], {
            "local_saves": False, "local_game_settings": True,
        })
        self.assertNotIn("rules", target)
        self.assertNotIn("game_id", target)
        self.assertNotIn("values", target)
        self.assertEqual(profiles["unrelated-profile"]["modState"], {"other-mod": {"enabled": True}})

    def test_profile_hive_merge_replaces_complete_profiles_map_only_when_requested(self):
        target = {"persistent": {"profiles": {
            "profile-a": {"id": "profile-a", "modState": {"old": {"enabled": True}}},
            "profile-b": {"id": "profile-b"},
        }, "mods": {"skyrimse": {"keep": {"id": "keep"}}}}}
        incoming = {"persistent": {"profiles": {
            "profile-a": {"id": "profile-a", "modState": {"new": {"enabled": True}}},
            "profile-b": {"id": "profile-b"},
        }}}
        result = vortex_direct._merge_vortex_transfer_state(target, incoming, replace_profiles=True)
        self.assertEqual(set(result["persistent"]["profiles"]["profile-a"]["modState"]), {"new"})
        self.assertIn("keep", result["persistent"]["mods"]["skyrimse"])

    def test_profile_features_use_only_current_vortex_root_field(self):
        profile = {"values": {"features": {"legacy": True}}}
        vortex_direct._set_profile_feature(profile, "local_saves", True)
        self.assertEqual(profile["features"], {"local_saves": True})
        self.assertEqual(profile["values"], {"features": {"legacy": True}})
        self.assertEqual(vortex_direct._profile_feature_values(profile), {"local_saves": True})


if __name__ == "__main__":
    unittest.main()
