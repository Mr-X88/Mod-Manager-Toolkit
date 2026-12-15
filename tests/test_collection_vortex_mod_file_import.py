# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from copy import deepcopy
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge import vortex_direct


LOGGER = logging.getLogger("test.collection-vortex-mod-file-import")


class CollectionVortexModFileImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="mvtb-collection-vortex-sidecar-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.user_data = self.root / "Vortex Data" / "Instance2"
        (self.user_data / "state.v2").mkdir(parents=True)
        self.staging = self.root / "Vortex Staging" / "skyrimse"
        self.staging.mkdir(parents=True)
        self.sidecar_root = self.root / "extract" / "mods"
        for name in ("folder-a", "folder-b"):
            folder = self.sidecar_root / name
            folder.mkdir(parents=True)
            (folder / f"{name}.txt").write_text(name, encoding="utf-8")
        self.backup = self.root / "backups" / "Backup_Vortex.mvtbackup"
        self.backup.parent.mkdir(parents=True)
        self.backup.write_bytes(b"backup marker")
        self.manifest = {
            "source": {"manager": "mo2"},
            "game": {"domain": "skyrimse"},
            "profiles": [{"name": "Source", "mods": [
                {"modRef": "mod-a", "enabled": False, "priority": 0, "collectionRuleType": "requires"},
                {"modRef": "mod-b", "enabled": False, "priority": 10, "collectionRuleType": "recommends"},
            ]}],
            "mods": [
                {"id": "mod-a", "name": "Mod A"},
                {"id": "mod-b", "name": "Mod B"},
            ],
            "extensions": {},
        }
        self.entries = deepcopy(self.manifest["profiles"][0]["mods"])
        self.state = {
            "persistent": {"mods": {"skyrimse": {}}, "profiles": {}, "downloads": {"files": {}}},
            "settings": {"gameMode": {"discovered": {"skyrimse": {"path": str(self.root / "Game")}}}},
        }
        self.write_patches: list[dict] = []
        self.prepare_args: tuple = ()
        self.prepare_kwargs: dict = {}
        self.prepare_manifest: dict = {}
        self.commit_calls = []

    def _run(self, *, mapping=None, fail_after_database_write=False, corrupt_download_readback=False):
        target_mods = {
            "vortex-a": {"id": "vortex-a", "type": "mod", "installationPath": "vortex-a", "attributes": {"modName": "Mod A"}, "rules": []},
            "vortex-b": {"id": "vortex-b", "type": "mod", "installationPath": "vortex-b", "attributes": {"modName": "Mod B"}, "rules": []},
        }
        for folder_name in ("vortex-a", "vortex-b"):
            (self.staging / folder_name).mkdir(parents=True, exist_ok=True)
        patch_data = {"persistent": {
            "mods": {"skyrimse": target_mods}, "profiles": {"fake-profile": {}},
            "downloads": {"files": {"queued-row": {"state": "queued", "received": 0, "size": 0, "urls": []}}},
        }}
        source_map = mapping if mapping is not None else {"mod-a": "vortex-a", "mod-b": "vortex-b"}
        report = {
            "modIdBySourceRef": source_map,
            "modMappingTable": [
                {"sourceRef": key, "status": "mapped"} for key in source_map
            ],
            "targetFileMaterializationBySourceRef": {},
            "modsCreated": 2, "modsReused": 0, "modsUpdated": 0,
            "filesCopied": 2, "filesLinked": 0, "bytesStaged": 10,
            "modMappingTableSummary": {"matchingRows": [["name", "version"]]},
            "archiveDownloadRowsCreated": 2,
            "archiveDownloadRowsQueued": 1,
            "archiveDownloadRowsInvalid": 1,
            "archiveDownloadRowsUpdated": 1,
            "archiveLinksCreated": 2,
            "archiveLinksReused": 1,
            "archiveFilesCopied": 1,
            "archiveFilesReused": 1,
            "archiveFilesMissingOrUnverified": 1,
            "archiveFileMappings": {"mod-a": {"status": "queued_placeholder_created_archive_missing"}},
            "downloadRowsToVerify": {"queued-row": {"state": "queued", "received": 0, "size": 0, "urls": []}},
            "modMappingTable": [{"sourceRef": "mod-a", "archiveMapping": {"status": "queued_placeholder_created_archive_missing"}}],
            "modMappingTableFiles": {"csv": "logs/Mod Mapping.csv"},
        }

        def prepare(manifest, *args, **kwargs):
            self.prepare_manifest = deepcopy(manifest)
            self.prepare_args = args
            self.prepare_kwargs = dict(kwargs)
            return deepcopy(patch_data), deepcopy(report), [], deepcopy(target_mods)

        current_state = deepcopy(self.state)

        load_state_calls = 0

        def load_state(*_args, **_kwargs):
            nonlocal load_state_calls
            load_state_calls += 1
            result = deepcopy(current_state)
            if corrupt_download_readback and load_state_calls > 1:
                result["persistent"].setdefault("downloads", {})["files"] = {}
            return result

        def write_patch(_root, patch, *_args, **_kwargs):
            self.write_patches.append(deepcopy(patch))
            persistent = patch.get("persistent", {})
            mods = persistent.get("mods", {}).get("skyrimse", {})
            current_state["persistent"]["mods"]["skyrimse"].update(deepcopy(mods))
            if "downloads" in persistent:
                current_state["persistent"].setdefault("downloads", {}).setdefault("files", {}).update(
                    deepcopy(persistent["downloads"].get("files", {}))
                )
            if "categories" in persistent:
                current_state["persistent"].setdefault("categories", {}).update(deepcopy(persistent["categories"]))
            if fail_after_database_write:
                raise RuntimeError("simulated partial LevelDB write failure")
            return len(mods)

        def commit(temporary_folders, report_value, staging_root, backup_root, logger):
            self.commit_calls.append((list(temporary_folders), Path(staging_root), Path(backup_root)))
            return [], []

        with (
            patch.object(vortex_direct, "resolve_vortex_user_data_folder", lambda _path: self.user_data),
            patch.object(vortex_direct, "ensure_mod_managers_closed", lambda **_kwargs: None),
            patch.object(vortex_direct, "clear_stale_vortex_leveldb_lock", lambda *_args, **_kwargs: None),
            patch.object(vortex_direct, "load_vortex_leveldb_state", load_state),
            patch.object(vortex_direct, "_resolve_vortex_game_id", lambda _state, game, _domain: game),
            patch.object(vortex_direct, "_resolve_staging_folder", lambda *_args: self.staging),
            patch.object(vortex_direct, "discover_vortex_executable", lambda: self.root / "Vortex.exe"),
            patch.object(vortex_direct, "_validate_staging_folder_outside_vortex_installation", lambda root, *_args, **_kwargs: Path(root)),
            patch.object(vortex_direct, "_prepare_mod_entries", side_effect=prepare),
            patch.object(vortex_direct, "_commit_staged_mod_folders", side_effect=commit),
            patch.object(vortex_direct, "write_vortex_leveldb_patch", side_effect=write_patch),
        ):
            return vortex_direct.import_collection_mod_files_to_vortex(
                self.manifest, self.entries, self.user_data, "skyrimse",
                self.sidecar_root,
                [
                    {"id": "mod-a", "folder": "folder-a"},
                    {"id": "mod-b", "folder": "folder-b"},
                ],
                LOGGER, matching_rows=[["name", "version"]],
                selection={"mod_rules": False}, rollback_backup_path=self.backup,
                cancel_check=lambda: None, platform_name="nt",
            )

    def test_installs_all_collection_members_with_profile_transfer_and_does_not_create_profile(self):
        result = self._run()
        self.assertEqual(result["modIdBySourceRef"], {"mod-a": "vortex-a", "mod-b": "vortex-b"})
        self.assertEqual(result["selectedMembers"], 2)
        self.assertEqual(result["modsCreated"], 2)
        self.assertEqual(self.prepare_kwargs["include_mod_files"], True)
        self.assertTrue(self.prepare_kwargs["source_archives_omitted_from_package"])
        # Positional argument 6 is Profile Transfer's use_hardlinks flag.
        # The extracted sidecar and staging folder share this test filesystem.
        self.assertTrue(self.prepare_args[5])
        self.assertEqual(self.prepare_kwargs["source_folder_overrides_by_ref"]["mod-a"], self.sidecar_root / "folder-a")
        self.assertEqual(result["archiveDownloadRowsQueued"], 1)
        self.assertEqual(result["archiveDownloadRowsInvalid"], 1)
        self.assertEqual(result["archiveFilesMissingOrUnverified"], 1)
        self.assertIn("modMappingTable", result)
        self.assertEqual(result["modMappingTableFiles"]["csv"], "logs/Mod Mapping.csv")
        self.assertTrue(all(entry["enabled"] is True for entry in self.prepare_manifest["profiles"][0]["mods"]))
        self.assertFalse(self.prepare_manifest["extensions"]["transferSelection"]["mod_rules"])
        self.assertTrue(self.prepare_manifest["extensions"]["transferSelection"]["profile_membership"])
        self.assertEqual(len(self.write_patches), 1)
        written = self.write_patches[0]["persistent"]
        self.assertIn("mods", written)
        self.assertNotIn("profiles", written)
        self.assertEqual(set(written["mods"]["skyrimse"]), {"vortex-a", "vortex-b"})
        self.assertTrue((self.staging / "vortex-a").is_dir())
        self.assertTrue((self.staging / "vortex-b").is_dir())
        self.assertEqual(self.commit_calls[0][1], self.staging)
        self.assertIsNone(result["stagingBackupRoot"])

    def test_collection_payload_and_staging_use_same_filesystem_for_hardlinks(self):
        self.assertTrue(vortex_direct._paths_share_filesystem(
            self.sidecar_root, self.staging / "not-created-yet" / "mods",
        ))

    def test_collection_import_falls_back_to_copy_on_a_different_volume(self):
        with patch.object(vortex_direct, "_paths_share_filesystem", return_value=False):
            self._run()
        self.assertFalse(self.prepare_args[5])

    def test_hardlinked_staging_file_survives_temporary_source_cleanup(self):
        source_folder = self.sidecar_root / "folder-a"
        destination_folder = self.root / "prepared" / "mod-a"
        destination_folder.mkdir(parents=True)
        result = vortex_direct._copy_or_link_mod(
            source_folder, destination_folder, True, LOGGER,
        )
        source_file = source_folder / "folder-a.txt"
        destination_file = destination_folder / "folder-a.txt"
        self.assertEqual(result["filesLinked"], 1)
        self.assertEqual(result["filesCopied"], 0)
        source_file.unlink()
        self.assertEqual(destination_file.read_text(encoding="utf-8"), "folder-a")

    def test_collection_import_aborts_and_restores_database_when_download_rows_fail_readback(self):
        with patch("mo2_vortex_bridge.backup_manager.restore_manager_backup") as restore_backup:
            with self.assertRaisesRegex(
                vortex_direct.DirectVortexMigrationError,
                "could not verify the imported Collection download metadata",
            ):
                self._run(corrupt_download_readback=True)
        restore_backup.assert_called_once_with(
            self.backup, LOGGER, create_safety_backup=False,
        )
        self.assertEqual(len(self.commit_calls), 1)

    def test_partial_leveldb_write_failure_restores_pre_import_snapshot(self):
        with patch("mo2_vortex_bridge.backup_manager.restore_manager_backup") as restore_backup:
            with self.assertRaisesRegex(RuntimeError, "simulated partial LevelDB write failure"):
                self._run(fail_after_database_write=True)
        restore_backup.assert_called_once_with(
            self.backup, LOGGER, create_safety_backup=False,
        )

    def test_incomplete_profile_transfer_mapping_aborts_before_staging_or_database_write(self):
        with self.assertRaisesRegex(vortex_direct.DirectVortexMigrationError, "could not resolve every selected Collection member"):
            self._run(mapping={"mod-a": "vortex-a"})
        self.assertEqual(self.commit_calls, [])
        self.assertEqual(self.write_patches, [])


if __name__ == "__main__":
    unittest.main()
