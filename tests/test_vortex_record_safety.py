# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import logging
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mo2_vortex_bridge.companion import EXPORT_FORMAT, vortex_export_to_manifest
from mo2_vortex_bridge.vortex_direct import (
    DirectVortexMigrationError,
    _build_new_vortex_mod_record,
    _merge_selected_vortex_metadata,
    _validate_staging_folder_outside_vortex_installation,
    discover_vortex_executable,
)


LOGGER = logging.getLogger("test.vortex-record-safety")
LOGGER.addHandler(logging.NullHandler())


class VortexRecordSafetyTests(unittest.TestCase):
    def test_normal_mod_uses_empty_string_default_type_not_null(self):
        record = {
            "id": "normal-mod",
            "name": "Normal Mod",
            "modType": None,
            "extensions": {"vortex": {"modTypeId": None, "modTypeName": None}},
        }

        result = _build_new_vortex_mod_record(record, "normal-mod-key", "skyrimse", 1_700_000_000_000, 123)

        self.assertEqual(result["type"], "")
        self.assertNotIn(None, result.values())
        self.assertEqual(result["fileOverrides"], [])

    def test_explicit_vortex_custom_mod_type_id_is_preserved(self):
        record = {
            "id": "custom-mod",
            "name": "Custom Type Mod",
            "modType": "A user-facing label that is not an ID",
            "extensions": {"vortex": {
                "modTypeId": "game-specific-custom-type",
                "modTypeName": "Custom Type",
            }},
        }

        result = _build_new_vortex_mod_record(record, "custom-mod-key", "skyrimse", 1_700_000_000_000, 0)

        self.assertEqual(result["type"], "game-specific-custom-type")

    def test_new_mod_respects_mod_type_transfer_selection(self):
        record = {
            "id": "selected-off", "name": "Selected Off",
            "extensions": {"vortex": {"modTypeId": "custom-type-id"}},
        }

        result = _build_new_vortex_mod_record(
            record, "selected-off-key", "skyrimse", 1_700_000_000_000, 0,
            transfer_selection={"mod_type": False},
        )

        self.assertEqual(result["type"], "")

    def test_legacy_mod_type_string_does_not_replace_current_root_injector_marker(self):
        record = {"id": "root-mod", "name": "Root Mod", "modType": "dinput"}

        result = _build_new_vortex_mod_record(record, "root-mod-key", "skyrimse", 1_700_000_000_000, 0)

        self.assertEqual(result["type"], "")

    def test_current_explicit_root_injector_marker_sets_dinput_type(self):
        record = {
            "id": "root-mod", "name": "Root Mod",
            "extensions": {"rootInjector": {"isRootMod": True}},
        }

        result = _build_new_vortex_mod_record(record, "root-mod-key", "skyrimse", 1_700_000_000_000, 0)

        self.assertEqual(result["type"], "dinput")

    def test_display_name_is_never_written_as_mod_type_id(self):
        record = {
            "id": "label-only-mod",
            "name": "Label Only Mod",
            "modType": "Engine Injector",
            "extensions": {"vortex": {
                "modTypeId": None,
                "modTypeName": "Engine Injector",
            }},
        }

        result = _build_new_vortex_mod_record(record, "label-only-key", "skyrimse", 1_700_000_000_000, 0)

        self.assertEqual(result["type"], "")

    def test_matched_existing_record_repairs_null_type_to_valid_default(self):
        existing = {
            "id": "existing-key", "type": None, "state": "installed",
            "installationPath": "existing-key", "attributes": {"name": "existing-key"},
            "rules": [], "fileOverrides": [],
        }
        source = {"id": "normal", "name": "Normal Mod", "extensions": {"vortex": {"modTypeId": None}}}

        result = _merge_selected_vortex_metadata(
            existing, source, "skyrimse", 1_700_000_000_000, "existing-key", {"mod_type": True},
        )

        self.assertEqual(result["type"], "")

    def test_matched_existing_record_default_type_replaces_stale_custom_type(self):
        existing = {
            "id": "existing-key", "type": "stale-custom-type", "state": "installed",
            "installationPath": "existing-key", "attributes": {"name": "existing-key"},
            "rules": [], "fileOverrides": [],
        }
        source = {
            "id": "source", "name": "Normal Mod",
            "extensions": {"vortex": {"modTypeId": "", "modTypeName": "Default"}},
        }

        result = _merge_selected_vortex_metadata(
            existing, source, "skyrimse", 1_700_000_000_000, "existing-key", {"mod_type": True},
        )

        self.assertEqual(result["type"], "")

    def test_matched_existing_record_receives_explicit_custom_type_id(self):
        existing = {
            "id": "existing-key", "type": "", "state": "installed",
            "installationPath": "existing-key", "attributes": {"name": "existing-key"},
            "rules": [], "fileOverrides": [],
        }
        source = {
            "id": "source", "name": "Custom Mod",
            "extensions": {"vortex": {"modTypeId": "custom-type-id", "modTypeName": "Custom Type"}},
        }

        result = _merge_selected_vortex_metadata(
            existing, source, "skyrimse", 1_700_000_000_000, "existing-key", {"mod_type": True},
        )

        self.assertEqual(result["type"], "custom-type-id")

    def test_mod_type_selection_off_preserves_valid_target_type_but_repairs_null(self):
        valid_existing = {
            "id": "existing-key", "type": "custom-target-type", "state": "installed",
            "installationPath": "existing-key", "attributes": {"name": "existing-key"},
            "rules": [], "fileOverrides": [],
        }
        null_existing = {**valid_existing, "type": None}
        source = {
            "id": "source", "name": "Source Mod",
            "extensions": {"vortex": {"modTypeId": "custom-source-type"}},
        }

        kept = _merge_selected_vortex_metadata(
            valid_existing, source, "skyrimse", 1_700_000_000_000, "existing-key", {"mod_type": False},
        )
        repaired = _merge_selected_vortex_metadata(
            null_existing, source, "skyrimse", 1_700_000_000_000, "existing-key", {"mod_type": False},
        )

        self.assertEqual(kept["type"], "custom-target-type")
        self.assertEqual(repaired["type"], "")

    def test_matched_existing_record_normalizes_invalid_type_rules_and_overrides(self):
        existing = {
            "id": "existing-key", "type": 123, "state": "installed",
            "installationPath": "existing-key", "attributes": {"name": "existing-key"},
            "rules": None, "fileOverrides": None,
        }
        source = {
            "id": "source", "name": "Normal Mod",
            "fileOverrides": {"not": "an array"},
            "extensions": {"vortex": {"modTypeId": None, "fileOverrides": None}},
        }

        result = _merge_selected_vortex_metadata(
            existing, source, "skyrimse", 1_700_000_000_000, "existing-key", {"mod_type": True},
        )

        self.assertEqual(result["type"], "")
        self.assertEqual(result["rules"], [])
        self.assertEqual(result["fileOverrides"], [])

    def test_file_overrides_are_always_a_bounded_list(self):
        record = {
            "id": "override-mod",
            "name": "Override Mod",
            "fileOverrides": [{"fileName": "meshes/example.nif", "winner": True}],
            "extensions": {"vortex": {"fileOverrides": None}},
        }

        result = _build_new_vortex_mod_record(record, "override-key", "skyrimse", 1_700_000_000_000, 0)

        self.assertEqual(result["fileOverrides"], [{"fileName": "meshes/example.nif", "winner": True}])

        malformed = _build_new_vortex_mod_record(
            {"id": "bad-overrides", "name": "Bad Overrides", "fileOverrides": {"not": "an array"}},
            "bad-overrides-key", "skyrimse", 1_700_000_000_000, 0,
        )
        self.assertEqual(malformed["fileOverrides"], [])

    def test_staging_folder_inside_vortex_install_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app_dir = root / "Vortex" / "Vortex"
            exe = app_dir / "Vortex.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"test")
            staging = app_dir / "Instance2" / "skyrimse" / "mods"

            with self.assertRaisesRegex(DirectVortexMigrationError, "inside the Vortex application directory"):
                _validate_staging_folder_outside_vortex_installation(staging, exe, LOGGER)

    def test_staging_folder_inside_managed_game_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app_dir = root / "Vortex" / "Vortex"
            exe = app_dir / "Vortex.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"test")
            game_dir = root / "Games" / "Skyrim"
            game_dir.mkdir(parents=True)
            staging = game_dir / "mods"

            with self.assertRaisesRegex(DirectVortexMigrationError, "managed game"):
                _validate_staging_folder_outside_vortex_installation(
                    staging, exe, LOGGER, game_directory=game_dir,
                )

    def test_staging_folder_that_contains_managed_game_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app_dir = root / "Vortex" / "Vortex"
            exe = app_dir / "Vortex.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"test")
            game_dir = root / "Games" / "Skyrim"
            game_dir.mkdir(parents=True)
            staging = root / "Games"

            with self.assertRaisesRegex(DirectVortexMigrationError, "ancestor containing the managed game"):
                _validate_staging_folder_outside_vortex_installation(
                    staging, exe, LOGGER, game_directory=game_dir,
                )

    def test_staging_folder_that_contains_vortex_installation_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app_dir = root / "Vortex" / "Vortex"
            exe = app_dir / "Vortex.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"test")
            staging = root / "Vortex"

            with self.assertRaisesRegex(DirectVortexMigrationError, "ancestor containing the Vortex application directory"):
                _validate_staging_folder_outside_vortex_installation(staging, exe, LOGGER)

    def test_sibling_vortex_data_staging_folder_is_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app_dir = root / "Vortex" / "Vortex"
            exe = app_dir / "Vortex.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"test")
            staging = root / "Vortex" / "Vortex_Data" / "Instance2" / "skyrimse" / "mods"
            game_dir = root / "Games" / "Skyrim"
            game_dir.mkdir(parents=True)

            self.assertEqual(
                _validate_staging_folder_outside_vortex_installation(
                    staging, exe, LOGGER, game_directory=game_dir,
                ),
                staging.resolve(),
            )


    def test_explicit_renamed_vortex_executable_is_accepted_when_resources_identify_install(self):
        with tempfile.TemporaryDirectory() as temp:
            app_dir = Path(temp) / "VortexSE2"
            resources = app_dir / "resources"
            resources.mkdir(parents=True)
            (resources / "app.asar").write_bytes(b"vortex app")
            renamed_exe = app_dir / "Vortex2 OG.exe"
            renamed_exe.write_bytes(b"electron executable")

            self.assertEqual(discover_vortex_executable(renamed_exe), renamed_exe.resolve())

    def test_explicit_arbitrary_executable_without_vortex_resources_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            arbitrary_exe = Path(temp) / "OtherManager.exe"
            arbitrary_exe.write_bytes(b"not vortex")

            with self.assertRaisesRegex(FileNotFoundError, "does not look like a Vortex executable"):
                discover_vortex_executable(arbitrary_exe)

    def test_staging_inside_other_recent_vortex_install_used_with_same_user_data_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old_app = root / "VortexSE2"
            current_app = root / "Vortex" / "Vortex"
            user_data = old_app / "profile"
            staging = user_data / "skyrimse" / "mods"
            old_app.mkdir(parents=True)
            current_app.mkdir(parents=True)
            exe = current_app / "Vortex.exe"
            exe.write_bytes(b"vortex")
            staging.mkdir(parents=True)
            log_time = datetime.now(tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            payload = {"stagingPath": str(staging), "vortexPath": str(old_app), "gamePath": str(root / "Games" / "Skyrim")}
            (user_data / "vortex2.log").write_text(
                f'{log_time} [DEBG] [RENDERER] [checking staging folder] ' + json.dumps(payload) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(DirectVortexMigrationError, "another Vortex application recently used"):
                _validate_staging_folder_outside_vortex_installation(
                    staging, exe, LOGGER, vortex_user_data=user_data,
                )

    def test_sibling_vortex_data_staging_is_allowed_when_log_shows_only_selected_app_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app_dir = root / "Vortex" / "Vortex"
            app_dir.mkdir(parents=True)
            exe = app_dir / "Vortex.exe"
            exe.write_bytes(b"vortex")
            user_data = root / "Vortex" / "Vortex_Data" / "Instance2"
            staging = user_data / "skyrimse" / "mods"
            staging.mkdir(parents=True)
            log_time = datetime.now(tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            payload = {"stagingPath": str(staging), "vortexPath": str(app_dir)}
            (user_data / "vortex.log").write_text(
                f'{log_time} [DEBG] [RENDERER] [checking staging folder] ' + json.dumps(payload) + "\n",
                encoding="utf-8",
            )

            self.assertEqual(
                _validate_staging_folder_outside_vortex_installation(
                    staging, exe, LOGGER, vortex_user_data=user_data,
                ),
                staging.resolve(),
            )

    def test_stale_other_vortex_root_does_not_block_safe_staging_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old_app = root / "OldVortex"
            current_app = root / "Vortex" / "Vortex"
            user_data = root / "UserData"
            staging = old_app / "profile" / "skyrimse" / "mods"
            old_app.mkdir(parents=True)
            current_app.mkdir(parents=True)
            staging.mkdir(parents=True)
            exe = current_app / "Vortex.exe"
            exe.write_bytes(b"vortex")
            stale_time = (datetime.now(tz=timezone.utc) - timedelta(days=45))
            timestamp = stale_time.isoformat(timespec="milliseconds").replace("+00:00", "Z")
            payload = {"stagingPath": str(staging), "vortexPath": str(old_app)}
            user_data.mkdir(parents=True)
            (user_data / "vortex.log").write_text(
                f'{timestamp} [DEBG] [RENDERER] [checking staging folder] ' + json.dumps(payload) + "\n",
                encoding="utf-8",
            )

            self.assertEqual(
                _validate_staging_folder_outside_vortex_installation(
                    staging, exe, LOGGER, vortex_user_data=user_data,
                ),
                staging.resolve(),
            )

    def test_companion_does_not_substitute_mod_type_name_for_id(self):
        export = {
            "format": EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim Special Edition"},
            "profile": {"id": "profile-id", "name": "Test Profile"},
            "mods": [{
                "id": "mod-key",
                "name": "A Mod",
                "enabled": True,
                "modTypeId": None,
                "modTypeName": "Engine Injector",
            }],
        }

        manifest, _members = vortex_export_to_manifest(export, LOGGER)
        mod = manifest["mods"][0]

        self.assertIsNone(mod["modType"])
        self.assertIsNone(mod["extensions"]["vortex"]["modTypeId"])
        self.assertEqual(mod["extensions"]["vortex"]["modTypeName"], "Engine Injector")

    def test_companion_preserves_explicit_mod_type_id(self):
        export = {
            "format": EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim Special Edition"},
            "profile": {"id": "profile-id", "name": "Test Profile"},
            "mods": [{
                "id": "mod-key",
                "name": "A Mod",
                "enabled": True,
                "modTypeId": "dinput",
                "modTypeName": "Engine Injector",
            }],
        }

        manifest, _members = vortex_export_to_manifest(export, LOGGER)
        mod = manifest["mods"][0]

        self.assertEqual(mod["modType"], "dinput")
        self.assertEqual(mod["extensions"]["vortex"]["modTypeId"], "dinput")
        self.assertEqual(mod["extensions"]["vortex"]["modTypeName"], "Engine Injector")


if __name__ == "__main__":
    unittest.main()
