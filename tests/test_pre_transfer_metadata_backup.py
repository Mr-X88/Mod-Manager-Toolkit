# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import json
import logging
import os
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mo2_vortex_bridge import backup_manager, vortex_cli
from mo2_vortex_bridge.vortex_files import resolve_vortex_live_user_data_folder


class PreTransferBackupPathTests(unittest.TestCase):
    def test_backup_name_uses_requested_manager_date_and_time_format(self):
        fixed = datetime(2026, 12, 10, 15, 40, 0)
        with tempfile.TemporaryDirectory() as temporary, patch.object(
            backup_manager, "default_backup_directory", return_value=Path(temporary),
        ):
            first = backup_manager.new_pre_transfer_backup_path("MO2", now=fixed)
            first.touch()
            second = backup_manager.new_pre_transfer_backup_path("MO2", now=fixed)
            vortex = backup_manager.new_pre_transfer_backup_path("Vortex", now=fixed)

        self.assertEqual(first.name, "Backup_MO2_2026_12_10_15-40.mvtbackup")
        self.assertEqual(second.name, "Backup_MO2_2026_12_10_15-40_02.mvtbackup")
        self.assertEqual(vortex.name, "Backup_Vortex_2026_12_10_15-40.mvtbackup")

    def test_backup_path_can_use_the_category_selected_output_directory(self):
        fixed = datetime(2026, 12, 11, 9, 5, 0)
        with tempfile.TemporaryDirectory() as temporary:
            selected = Path(temporary) / "user-selected-backups"
            path = backup_manager.new_pre_transfer_backup_path(
                "Vortex", now=fixed, directory=selected,
            )
            self.assertEqual(path.parent, selected.resolve())
            self.assertTrue(selected.is_dir())
            self.assertEqual(path.name, "Backup_Vortex_2026_12_11_09-05.mvtbackup")


class Mo2QuickBackupMetadataTests(unittest.TestCase):
    def _make_instance(self, root: Path) -> Path:
        (root / "mods" / "Example Mod" / "textures").mkdir(parents=True)
        (root / "profiles" / "Default").mkdir(parents=True)
        (root / "mods" / "Example Mod" / "meta.ini").write_text(
            "[General]\nname=Example Mod\nversion=1.0\n", encoding="utf-8",
        )
        (root / "mods" / "Example Mod" / "textures" / "body.dds").write_bytes(b"mod-payload" * 1024)
        (root / "profiles" / "Default" / "modlist.txt").write_text("+Example Mod\n", encoding="utf-8")
        (root / "profiles" / "Default" / "plugins.txt").write_text("*Example.esp\n", encoding="utf-8")
        (root / "ModOrganizer.ini").write_text("[General]\ngameName=Skyrim Special Edition\n", encoding="utf-8")
        return root

    def test_quick_backup_contains_meta_ini_but_not_installed_mod_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            instance = self._make_instance(base / "MO2")
            output = base / "backups" / "Backup_MO2_test.mvtbackup"
            result = backup_manager.create_manager_backup(
                "MO2", instance, output_path=output,
                selection={"mod_files": False, "profile_membership": True, "plugin_order": True},
                include_mod_files=False,
                logger=logging.getLogger("test.mo2.quick-backup"),
                         include_downloads=False,
            )
            self.assertTrue(Path(result["path"]).is_file())
            with zipfile.ZipFile(result["path"], "r") as archive:
                names = set(archive.namelist())
            self.assertIn("payload/mo2_instance/mods/Example Mod/meta.ini", names)
            self.assertIn("payload/mo2_instance/profiles/Default/modlist.txt", names)
            self.assertNotIn("payload/mo2_instance/mods/Example Mod/textures/body.dds", names)
            self.assertFalse(any("textures/" in name for name in names))


    def test_quick_backup_of_external_mods_directory_keeps_only_meta_ini(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            instance = base / "MO2"
            external_mods = base / "MO2 Mods"
            (instance / "profiles" / "Default").mkdir(parents=True)
            (instance / "mods").mkdir(parents=True)
            (instance / "ModOrganizer.ini").write_text(
                f"[General]\nmods_directory={external_mods}\n", encoding="utf-8",
            )
            (external_mods / "External Mod" / "meshes").mkdir(parents=True)
            (external_mods / "External Mod" / "meta.ini").write_text(
                "[General]\nname=External Mod\nversion=2.0\n", encoding="utf-8",
            )
            (external_mods / "External Mod" / "meshes" / "body.nif").write_bytes(b"mod-payload")
            backup = base / "Backup_MO2_external.mvtbackup"
            backup_manager.create_manager_backup(
                "MO2", instance, output_path=backup, include_mod_files=False,
                selection={"mod_files": False}, logger=logging.getLogger("test.mo2.external-mods-backup"),
                include_downloads=False,
            )
            with zipfile.ZipFile(backup, "r") as archive:
                names = set(archive.namelist())
            external_root = next(name for name in names if name.endswith("/External Mod/meta.ini"))
            self.assertTrue(external_root.startswith("payload/mo2_external_mods_"))
            self.assertFalse(any(name.endswith("body.nif") for name in names))

    def test_restore_reverts_meta_ini_and_preserves_existing_mod_payload(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            instance = self._make_instance(base / "MO2")
            meta_ini = instance / "mods" / "Example Mod" / "meta.ini"
            payload = instance / "mods" / "Example Mod" / "textures" / "body.dds"
            original_payload = payload.read_bytes()
            backup = base / "Backup_MO2_test.mvtbackup"
            backup_manager.create_manager_backup(
                "MO2", instance, output_path=backup, include_mod_files=False,
                selection={"mod_files": False}, logger=logging.getLogger("test.mo2.quick-backup-restore"),
                include_downloads=False,
            )

            meta_ini.write_text("[General]\nname=Example Mod\nversion=2.0\n", encoding="utf-8")
            restored = backup_manager.restore_manager_backup(
                backup, logging.getLogger("test.mo2.quick-backup-restore"), create_safety_backup=False,
            )

            self.assertEqual(restored["status"], "restored")
            self.assertIn("version=1.0", meta_ini.read_text(encoding="utf-8"))
            self.assertEqual(payload.read_bytes(), original_payload)
            self.assertTrue((instance / "profiles" / "Default" / "modlist.txt").is_file())

    def test_backup_creation_reports_chunked_progress(self):
        from mo2_vortex_bridge.worker_runtime import OperationCancelled
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            instance = self._make_instance(base / "MO2")
            events = []
            output = base / "backups" / "progress.mvtbackup"
            result = backup_manager.create_manager_backup(
                "MO2", instance, output_path=output, include_mod_files=True,
                selection={"mod_files": True}, logger=logging.getLogger("test.mo2.backup-progress"),
                progress_callback=lambda current, total, label, unit: events.append((current, total, label, unit)),
                cancel_check=lambda: None,
                         include_downloads=False,
            )
            self.assertTrue(Path(result["path"]).is_file())
            self.assertTrue(events)
            self.assertTrue(all(event[3] == "backup" for event in events))
            self.assertTrue(any("Rollback backup completed" in event[2] for event in events))

    def test_backup_creation_cancellation_removes_partial_archive(self):
        from mo2_vortex_bridge.worker_runtime import OperationCancelled
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            instance = self._make_instance(base / "MO2")
            output = base / "backups" / "cancelled.mvtbackup"
            calls = {"count": 0}

            def cancel_after_preflight():
                calls["count"] += 1
                if calls["count"] >= 3:
                    raise OperationCancelled("test cancellation")

            with self.assertRaises(OperationCancelled):
                backup_manager.create_manager_backup(
                    "MO2", instance, output_path=output, include_mod_files=True,
                    selection={"mod_files": True}, logger=logging.getLogger("test.mo2.backup-cancel"),
                    cancel_check=cancel_after_preflight,
                    include_downloads=False,
                )
            self.assertFalse(output.exists())
            self.assertFalse(output.with_name(output.name + ".tmp").exists())


    def test_restore_reports_rollback_progress_until_all_roots_are_restored(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            instance = self._make_instance(base / "MO2")
            backup = base / "Backup_MO2_rollback-progress.mvtbackup"
            backup_manager.create_manager_backup(
                "MO2", instance, output_path=backup, include_mod_files=False,
                selection={"mod_files": False}, logger=logging.getLogger("test.mo2.rollback-progress"),
                include_downloads=False,
            )
            events = []
            backup_manager.restore_manager_backup(
                backup, logging.getLogger("test.mo2.rollback-progress"),
                create_safety_backup=False,
                progress_callback=lambda current, total, label, unit: events.append((current, total, label, unit)),
            )
            self.assertTrue(events)
            self.assertTrue(all(event[3] == "rollback" for event in events))
            self.assertEqual(events[-1][0], events[-1][1])



class VortexLiveStateBackupTests(unittest.TestCase):
    def test_backup_reader_uses_live_file_database_cli_not_json_snapshot_discovery(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            user_data = root / "VortexUserData"
            user_data.mkdir()
            (user_data / "state.v2").write_bytes(b"current-db")
            executable = root / "Vortex.exe"
            executable.write_bytes(b"test executable")
            expected = {
                "persistent": {"mods": {"skyrimse": {"fresh-mod": {"name": "Fresh"}}}, "profiles": {}},
                "settings": {"mods": {"installPath": {}}},
            }
            with patch(
                "mo2_vortex_bridge.vortex_cli.read_vortex_state_via_cli",
                return_value=expected,
            ) as reader, patch(
                "mo2_vortex_bridge.vortex_files.discover_vortex_state_file",
                side_effect=AssertionError("Historical JSON snapshot discovery must not run"),
            ):
                state = backup_manager._read_live_vortex_state(
                    user_data, logging.getLogger("test.vortex.live-backup"), vortex_executable=executable,
                )
            self.assertEqual(state, expected)
            reader.assert_called_once_with(
                user_data, unittest.mock.ANY, executable=executable,
            )


    def test_backup_reader_asks_vortex_when_the_database_package_is_missing(self):
        from mo2_vortex_bridge.vortex_leveldb import VortexLevelDBError
        with tempfile.TemporaryDirectory() as temporary:
            user_data = Path(temporary)
            (user_data / "state.v2").mkdir()
            (user_data / "state.v2" / "CURRENT").write_text("MANIFEST-1\n", encoding="utf-8")
            (user_data / "state.v2" / "MANIFEST-1").write_text("x", encoding="utf-8")
            with patch("mo2_vortex_bridge.vortex_leveldb._default_db_factory",
                       side_effect=VortexLevelDBError("no database package")), \
                 patch("mo2_vortex_bridge.vortex_cli.read_vortex_state_via_cli", return_value={"app": 1}) as reader:
                state = backup_manager._read_live_vortex_state(user_data, None, vortex_executable="V.exe")
            self.assertEqual(state, {"app": 1})
            self.assertEqual(reader.call_args.kwargs, {"executable": "V.exe"})

    def test_quick_vortex_backup_reads_live_state_and_excludes_mod_staging_and_downloads(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            user_data = base / "VortexUserData"
            profile_dir = user_data / "skyrimse" / "profiles" / "profile-123"
            profile_dir.mkdir(parents=True)
            (profile_dir / "settings.ini").write_text("[General]\n", encoding="utf-8")
            (user_data / "skyrimse" / "userlist.yaml").write_text("plugins: []\n", encoding="utf-8")
            stale_snapshot = user_data / "temp" / "state_backups_full" / "hourly.json"
            stale_snapshot.parent.mkdir(parents=True)
            stale_snapshot.write_text(
                json.dumps({"persistent": {"mods": {"stale": {}}}}), encoding="utf-8",
            )
            state_db = user_data / "state.v2"
            state_db.write_bytes(b"live-vortex-database")
            staging = base / "Vortex Data" / "Instance2" / "skyrimse" / "mods"
            (staging / "Example Mod" / "meshes").mkdir(parents=True)
            (staging / "Example Mod" / "meshes" / "body.nif").write_bytes(b"staged-mod-payload")
            downloads = base / "Vortex Downloads"
            downloads.mkdir()
            (downloads / "Example Mod-123-1-0.7z").write_bytes(b"download-archive")
            live_state = {
                "persistent": {
                    "mods": {"skyrimse": {}},
                    "profiles": {
                        "profile-123": {
                            "gameId": "skyrimse", "gameName": "Skyrim Special Edition", "name": "Default",
                        },
                    },
                },
                "settings": {
                    "mods": {"installPath": {"skyrimse": str(staging)}},
                    "downloads": {"path": str(downloads)},
                },
            }
            backup = base / "Backup_Vortex_live.mvtbackup"
            with patch.object(backup_manager, "_read_live_vortex_state", return_value=live_state), patch(
                "mo2_vortex_bridge.profile_data.resolve_vortex_profile_save_dir", return_value=None,
            ), patch.dict(os.environ, {"LOCALAPPDATA": str(base / "LocalAppData")}):
                backup_manager.create_manager_backup(
                    "Vortex", user_data, output_path=backup, include_mod_files=False,
                    require_live_vortex_state=True,
                    # Vortex state.v2 is always backed up as a whole; a UI
                    # checkbox cannot safely remove profile membership from it.
                    selection={"mod_files": False, "profile_membership": False, "game_settings": True,
                               "plugin_order": True},
                    logger=logging.getLogger("test.vortex.quick-live-backup"),
                    include_downloads=False,
                )
            with zipfile.ZipFile(backup, "r") as archive:
                names = set(archive.namelist())
                manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            self.assertTrue(manifest["backup_selection"]["profile_membership"])
            self.assertIn("payload/vortex_user_data/state.v2", names)
            self.assertIn("payload/vortex_user_data/skyrimse/profiles/profile-123/settings.ini", names)
            self.assertNotIn("payload/vortex_user_data/skyrimse/userlist.yaml", names)
            self.assertIn("skyrimse/userlist.yaml", manifest["roots"][0]["preserve_existing"])
            self.assertNotIn("loot_userlist", manifest["backup_selection"])
            self.assertFalse(any("Example Mod" in name for name in names))
            self.assertFalse(any(".7z" in name for name in names))
            self.assertFalse(any("hourly.json" in name for name in names))

            # Simulate an older MMT backup that archived a LOOT userlist. The
            # compatibility reader accepts its legacy selection key, but the
            # restore must ignore the archived file and preserve the current
            # userlist already on disk.
            legacy_backup = base / "Backup_Vortex_legacy.mvtbackup"
            with zipfile.ZipFile(backup, "r") as current_archive:
                legacy_manifest = json.loads(current_archive.read("manifest.json").decode("utf-8"))
                payload_entries = {
                    info.filename: current_archive.read(info.filename)
                    for info in current_archive.infolist() if info.filename != "manifest.json"
                }
            legacy_manifest["backup_selection"]["loot_userlist"] = True
            legacy_manifest["roots"][0]["preserve_existing"] = []
            legacy_payload = b"plugins:\n  - name: stale-from-legacy-backup\n"
            payload_entries["payload/vortex_user_data/skyrimse/userlist.yaml"] = legacy_payload
            legacy_manifest["file_count"] = len(payload_entries)
            legacy_manifest["total_bytes"] = sum(len(value) for value in payload_entries.values())
            with zipfile.ZipFile(legacy_backup, "w", compression=zipfile.ZIP_STORED) as legacy_archive:
                for name, payload in payload_entries.items():
                    legacy_archive.writestr(name, payload)
                legacy_archive.writestr(
                    "manifest.json", json.dumps(legacy_manifest, ensure_ascii=False, indent=2) + "\n",
                )
            current_userlist = b"plugins:\n  - name: current-live-userlist\n"
            (user_data / "skyrimse" / "userlist.yaml").write_bytes(current_userlist)
            backup_manager.restore_manager_backup(
                legacy_backup, logging.getLogger("test.vortex.legacy-userlist-restore"),
                create_safety_backup=False,
            )
            self.assertEqual(
                (user_data / "skyrimse" / "userlist.yaml").read_bytes(), current_userlist,
            )

    def test_leveldb_backup_reader_uses_private_live_copy_and_not_json_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            user_data = root / "VortexUserData"
            database = user_data / "state.v2"
            database.mkdir(parents=True)
            (database / "CURRENT").write_text("MANIFEST-000001\n", encoding="ascii")
            expected = {"persistent": {"mods": {}, "profiles": {}}, "settings": {}}
            class FakeDb:
                def __init__(self, path, logger=None, read_only=False):
                    self.path = path
                    self.read_only = read_only
                def __enter__(self):
                    return self
                def __exit__(self, *exc):
                    return False
                def read_state(self):
                    return expected
            with patch("mo2_vortex_bridge.vortex_leveldb.copy_leveldb_snapshot", return_value={"copied_files": 2}) as copier, \
                 patch("mo2_vortex_bridge.vortex_leveldb.VortexLevelDB", FakeDb), \
                 patch("mo2_vortex_bridge.vortex_files.discover_vortex_state_file",
                       side_effect=AssertionError("Historical JSON snapshots must not be read")):
                state = backup_manager._read_live_vortex_state(user_data, logging.getLogger("test.vortex.live-leveldb"))
            self.assertEqual(state, expected)
            self.assertTrue(copier.called)
            self.assertTrue(copier.call_args.args[1].parent.name.startswith("mvtb-vortex-backup-read-"))

    def test_shared_mode_resolves_programdata_database_when_default_appdata_has_only_old_snapshots(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            appdata = root / "AppData" / "Roaming"
            programdata = root / "ProgramData"
            per_user = appdata / "Vortex"
            shared = programdata / "Vortex"
            (per_user / "temp" / "state_backups_full").mkdir(parents=True)
            (per_user / "temp" / "state_backups_full" / "hourly.json").write_text(
                json.dumps({"persistent": {"mods": {"stale": {}}}}), encoding="utf-8",
            )
            (shared / "state.v2").mkdir(parents=True)
            (shared / "state.v2" / "CURRENT").write_text("MANIFEST-000001\n", encoding="ascii")
            with patch.dict(os.environ, {"APPDATA": str(appdata), "PROGRAMDATA": str(programdata)}):
                resolved = resolve_vortex_live_user_data_folder(per_user)
            self.assertEqual(resolved, shared.resolve())

    def test_custom_isolated_vortex_root_is_not_redirected_to_programdata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            appdata = root / "AppData"
            programdata = root / "ProgramData"
            custom = root / "Vortex Data" / "Instance2"
            custom.mkdir(parents=True)
            (programdata / "Vortex" / "state.v2").mkdir(parents=True)
            with patch.dict(os.environ, {"APPDATA": str(appdata), "PROGRAMDATA": str(programdata)}):
                resolved = resolve_vortex_live_user_data_folder(custom)
            self.assertEqual(resolved, custom.resolve())

    def test_vortex_cli_get_uses_shared_switch_for_programdata_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            programdata = root / "ProgramData"
            shared = programdata / "Vortex"
            shared.mkdir(parents=True)
            appdata = root / "AppData"
            with patch.dict(os.environ, {"APPDATA": str(appdata), "PROGRAMDATA": str(programdata)}):
                command = vortex_cli.vortex_command(root / "Vortex.exe", shared, "--get", "persistent")
            self.assertEqual(command, [str(root / "Vortex.exe"), "--shared", "--get", "persistent"])


if __name__ == "__main__":
    unittest.main()


class SeparatePayloadBackupTests(unittest.TestCase):
    def _instance(self, root: Path) -> Path:
        mods = root / "mods" / "Example Mod"
        (mods / "textures").mkdir(parents=True)
        (root / "profiles" / "Default").mkdir(parents=True)
        (mods / "meta.ini").write_text("[General]\nname=Example Mod\nversion=1.0\n", encoding="utf-8")
        (mods / "textures" / "body.dds").write_bytes(b"original-mod-payload")
        (root / "profiles" / "Default" / "modlist.txt").write_text("+Example Mod\n", encoding="utf-8")
        (root / "ModOrganizer.ini").write_text("[General]\ngameName=Skyrim Special Edition\n", encoding="utf-8")
        return root

    def test_mod_files_are_separate_sidecar_and_optional_on_restore(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            instance = self._instance(base / "MO2")
            backup = base / "Backup_MO2_sidecar.mvtbackup"
            result = backup_manager.create_manager_backup(
                "MO2", instance, output_path=backup, include_mod_files=True,
                include_downloads=False, selection={"mod_files": True},
                logger=logging.getLogger("test.mo2.sidecar"),
            )
            sidecar = backup.with_name("Backup_MO2_sidecar_mod-files.zip")
            self.assertTrue(backup.is_file())
            self.assertTrue(sidecar.is_file())
            with zipfile.ZipFile(backup, "r") as main_archive:
                main_names = set(main_archive.namelist())
                manifest = json.loads(main_archive.read("manifest.json").decode("utf-8"))
            with zipfile.ZipFile(sidecar, "r") as payload_archive:
                payload_names = set(payload_archive.namelist())
            self.assertEqual(manifest["backup_mode"], "manager_state")
            self.assertTrue(manifest["additional_payloads"]["includes_mod_files"])
            self.assertFalse(manifest["additional_payloads"]["includes_downloads"])
            self.assertNotIn("payload/mo2_instance/mods/Example Mod/textures/body.dds", main_names)
            self.assertIn("payload/mo2_mod_files/Example Mod/textures/body.dds", payload_names)

            payload = instance / "mods" / "Example Mod" / "textures" / "body.dds"
            payload.write_bytes(b"changed-after-backup")
            backup_manager.restore_manager_backup(
                backup, logging.getLogger("test.mo2.sidecar.restore-metadata"),
                create_safety_backup=False,
            )
            self.assertEqual(payload.read_bytes(), b"changed-after-backup")
            restored = backup_manager.restore_manager_backup(
                backup, logging.getLogger("test.mo2.sidecar.restore-payload"),
                create_safety_backup=False, restore_mod_files=True,
            )
            self.assertEqual(payload.read_bytes(), b"original-mod-payload")
            self.assertTrue(restored["restored_payload_roots"])

    def test_download_archives_are_separate_and_restored_independently_from_mod_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            instance = self._instance(base / "MO2")
            downloads = instance / "downloads"
            downloads.mkdir()
            archive_file = downloads / "Example Mod.7z"
            archive_file.write_bytes(b"original-download-archive")
            backup = base / "Backup_MO2_downloads.mvtbackup"
            result = backup_manager.create_manager_backup(
                "MO2", instance, output_path=backup, include_mod_files=False,
                include_downloads=True, selection={"mod_files": False},
                logger=logging.getLogger("test.mo2.downloads-sidecar"),
            )
            sidecar = backup.with_name("Backup_MO2_downloads_mod-files.zip")
            self.assertTrue(sidecar.is_file())
            with zipfile.ZipFile(backup, "r") as main_archive:
                main_names = set(main_archive.namelist())
                manifest = json.loads(main_archive.read("manifest.json").decode("utf-8"))
            with zipfile.ZipFile(sidecar, "r") as payload_archive:
                payload_names = set(payload_archive.namelist())
            self.assertEqual(manifest["backup_mode"], "manager_state")
            descriptor = manifest["additional_payloads"]
            self.assertFalse(descriptor["includes_mod_files"])
            self.assertTrue(descriptor["includes_downloads"])
            self.assertNotIn("payload/mo2_instance/downloads/Example Mod.7z", main_names)
            self.assertTrue(any(name.endswith("/Example Mod.7z") for name in payload_names))

            archive_file.write_bytes(b"changed-download-archive")
            restored = backup_manager.restore_manager_backup(
                backup, logging.getLogger("test.mo2.downloads-sidecar.restore"),
                create_safety_backup=False, restore_downloads=True,
            )
            self.assertEqual(archive_file.read_bytes(), b"original-download-archive")
            self.assertFalse(restored["restored_payload_roots"] == [])

    def test_missing_sidecar_does_not_block_metadata_only_restore(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            instance = self._instance(base / "MO2")
            backup = base / "Backup_MO2_missing-sidecar.mvtbackup"
            backup_manager.create_manager_backup(
                "MO2", instance, output_path=backup, include_mod_files=True,
                include_downloads=False, selection={"mod_files": True},
                logger=logging.getLogger("test.mo2.sidecar.missing"),
            )
            backup.with_name("Backup_MO2_missing-sidecar_mod-files.zip").unlink()
            manifest = backup_manager.inspect_manager_backup(backup)
            self.assertTrue(manifest["additional_payloads"]["includes_mod_files"])
            restored = backup_manager.restore_manager_backup(
                backup, logging.getLogger("test.mo2.sidecar.missing.restore"),
                create_safety_backup=False,
            )
            self.assertEqual(restored["status"], "restored")
            with self.assertRaises(FileNotFoundError):
                backup_manager.restore_manager_backup(
                    backup, logging.getLogger("test.mo2.sidecar.missing.payload"),
                    create_safety_backup=False, restore_mod_files=True,
                )

    def test_payload_zip_can_be_selected_from_a_different_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            instance = self._instance(base / "MO2")
            backup = base / "Backup_MO2_external-sidecar.mvtbackup"
            backup_manager.create_manager_backup(
                "MO2", instance, output_path=backup, include_mod_files=True,
                include_downloads=False, selection={"mod_files": True},
                logger=logging.getLogger("test.mo2.sidecar.external"),
            )
            original_sidecar = backup.with_name("Backup_MO2_external-sidecar_mod-files.zip")
            external_dir = base / "external-payload-storage"
            external_dir.mkdir()
            external_sidecar = external_dir / "payload-from-another-drive.zip"
            original_sidecar.rename(external_sidecar)

            payload = instance / "mods" / "Example Mod" / "textures" / "body.dds"
            payload.write_bytes(b"changed-before-external-restore")
            restored = backup_manager.restore_manager_backup(
                backup, logging.getLogger("test.mo2.sidecar.external.restore"),
                create_safety_backup=False, restore_mod_files=True,
                payload_archive_path=external_sidecar,
            )
            self.assertEqual(payload.read_bytes(), b"original-mod-payload")
            self.assertTrue(restored["restored_payload_roots"])

    def test_invalid_sidecar_is_rejected_before_main_backup_changes_manager_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            instance = self._instance(base / "MO2")
            backup = base / "Backup_MO2_bad-sidecar.mvtbackup"
            backup_manager.create_manager_backup(
                "MO2", instance, output_path=backup, include_mod_files=True,
                include_downloads=False, selection={"mod_files": True},
                logger=logging.getLogger("test.mo2.sidecar.preflight"),
            )
            current_modlist = instance / "profiles" / "Default" / "modlist.txt"
            current_modlist.write_text("+Changed After Backup\n", encoding="utf-8")
            sidecar = backup.with_name("Backup_MO2_bad-sidecar_mod-files.zip")
            with sidecar.open("ab") as stream:
                stream.write(b"tampered")

            with self.assertRaises((ValueError, OSError)):
                backup_manager.restore_manager_backup(
                    backup, logging.getLogger("test.mo2.sidecar.preflight.restore"),
                    create_safety_backup=False, restore_mod_files=True,
                )
            self.assertEqual(current_modlist.read_text(encoding="utf-8"), "+Changed After Backup\n")
