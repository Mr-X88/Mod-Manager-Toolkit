# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mo2_vortex_bridge.profile_data as profile_data
from mo2_vortex_bridge.profile_data import (
    capture_mo2_profile_payload,
    resolve_vortex_profile_save_dir,
    write_profile_payload_to_vortex,
)


LOGGER = logging.getLogger("test.vortex-profile-save-destination")


class VortexProfileSaveDestinationTests(unittest.TestCase):
    def _documents_game_dir(self, root: Path) -> tuple[Path, Path]:
        documents = root / "Documents"
        game_dir = documents / "My Games" / "Skyrim Special Edition"
        game_dir.mkdir(parents=True)
        return documents, game_dir

    def test_resolver_never_uses_shared_global_saves_or_global_ini(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            documents, game_dir = self._documents_game_dir(root)
            shared_saves = game_dir / "Saves"
            shared_saves.mkdir()
            (shared_saves / "ExistingGlobalSave.ess").write_bytes(b"keep")
            (game_dir / "Skyrim.ini").write_text(
                "[General]\nSLocalSavePath=Saves\\\n", encoding="utf-8"
            )
            profile_dir = root / "Vortex" / "skyrimse" / "profiles" / "profile-abc"
            profile_dir.mkdir(parents=True)

            with patch.object(profile_data, "_documents_candidates", return_value=[documents]):
                resolved = resolve_vortex_profile_save_dir(
                    "skyrimse", "Skyrim Special Edition", "profile-abc",
                    profile_dir=profile_dir, logger=LOGGER,
                )

            self.assertEqual(resolved, shared_saves / "profile-abc")
            self.assertNotEqual(resolved, shared_saves)
            self.assertTrue((shared_saves / "ExistingGlobalSave.ess").is_file())

    def test_profile_ini_generic_saves_path_is_not_accepted_as_profile_scoped(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            documents, game_dir = self._documents_game_dir(root)
            shared_saves = game_dir / "Saves"
            shared_saves.mkdir()
            (shared_saves / "ExistingGlobalSave.ess").write_bytes(b"keep")
            profile_dir = root / "Vortex" / "skyrimse" / "profiles" / "profile-abc"
            profile_dir.mkdir(parents=True)
            (profile_dir / "Skyrim.ini").write_text(
                "[General]\nSLocalSavePath=Saves\\\n", encoding="utf-8"
            )

            with patch.object(profile_data, "_documents_candidates", return_value=[documents]):
                resolved = resolve_vortex_profile_save_dir(
                    "skyrimse", "Skyrim Special Edition", "profile-abc",
                    profile_dir=profile_dir, logger=LOGGER,
                )

            self.assertEqual(resolved, shared_saves / "profile-abc")
            self.assertNotEqual(resolved, shared_saves)

    def test_profile_ini_can_select_a_profile_id_scoped_custom_save_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            documents, game_dir = self._documents_game_dir(root)
            custom = game_dir / "ProfileSaves" / "profile-abc"
            custom.mkdir(parents=True)
            profile_dir = root / "Vortex" / "skyrimse" / "profiles" / "profile-abc"
            profile_dir.mkdir(parents=True)
            (profile_dir / "Skyrim.ini").write_text(
                "[General]\nSLocalSavePath=ProfileSaves\\profile-abc\\\n", encoding="utf-8"
            )

            with patch.object(profile_data, "_documents_candidates", return_value=[documents]):
                resolved = resolve_vortex_profile_save_dir(
                    "skyrimse", "Skyrim Special Edition", "profile-abc",
                    profile_dir=profile_dir, logger=LOGGER,
                )

            self.assertEqual(resolved, custom)

    def test_writer_imports_mo2_saves_into_profile_folder_without_touching_global_saves(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source_profile = root / "MO2" / "profiles" / "Source"
            (source_profile / "saves").mkdir(parents=True)
            (source_profile / "settings.ini").write_text(
                "[General]\nLocalSaves=true\nLocalSettings=false\n", encoding="utf-8"
            )
            (source_profile / "saves" / "MO2Save.ess").write_bytes(b"mo2-save-data")
            selection = {
                "profile_membership": False,
                "plugin_order": False,
                "save_games": True,
                "game_settings": False,
            }
            metadata, members = capture_mo2_profile_payload(
                source_profile, "skyrimse", selection, LOGGER,
            )
            profile_record = {
                "extensions": {"transferBridge": {"profileData": metadata}},
            }

            user_data = root / "Vortex"
            profile_id = "profile-abc"
            target_profile = user_data / "skyrimse" / "profiles" / profile_id
            target_profile.mkdir(parents=True)
            documents, game_dir = self._documents_game_dir(root)
            shared_saves = game_dir / "Saves"
            shared_saves.mkdir()
            original_global_save = shared_saves / "ExistingGlobalSave.ess"
            original_global_save.write_bytes(b"global-save-must-survive")
            (game_dir / "Skyrim.ini").write_text(
                "[General]\nSLocalSavePath=Saves\\\n", encoding="utf-8"
            )

            with patch.object(profile_data, "_documents_candidates", return_value=[documents]):
                stats = write_profile_payload_to_vortex(
                    user_data, "skyrimse", "Skyrim Special Edition", profile_id,
                    target_profile, profile_record, members, selection, LOGGER,
                )

            profile_save = shared_saves / profile_id / "MO2Save.ess"
            self.assertTrue(profile_save.is_file())
            self.assertEqual(profile_save.read_bytes(), b"mo2-save-data")
            self.assertEqual(original_global_save.read_bytes(), b"global-save-must-survive")
            self.assertEqual(stats["saveFilesWritten"], 1)

    def test_writer_skips_save_directory_resolution_when_bundle_has_no_save_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            user_data = root / "Vortex"
            profile_id = "profile-abc"
            target_profile = user_data / "skyrimse" / "profiles" / profile_id
            target_profile.mkdir(parents=True)
            profile_record = {
                "extensions": {"transferBridge": {"profileData": {
                    "localSaves": True,
                    "saveFiles": [],
                    "localSettings": False,
                    "gameSettingsFiles": [],
                    "pluginOrderFiles": [],
                    "mo2PriorityFiles": [],
                }}},
            }
            with patch.object(
                profile_data, "resolve_vortex_profile_save_dir",
                side_effect=AssertionError("save resolver must not run without save files"),
            ):
                stats = write_profile_payload_to_vortex(
                    user_data, "skyrimse", "Skyrim Special Edition", profile_id,
                    target_profile, profile_record, {},
                    {"profile_membership": False, "plugin_order": False,
                     "save_games": True, "game_settings": False}, LOGGER,
                )
            self.assertEqual(stats["saveFilesWritten"], 0)


if __name__ == "__main__":
    unittest.main()
