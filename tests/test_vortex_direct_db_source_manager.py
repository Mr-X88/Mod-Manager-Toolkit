# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Regression tests for direct Vortex LevelDB migration setup variables."""

import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mo2_vortex_bridge import vortex_database, vortex_direct


class VortexDirectDbSetupTests(unittest.TestCase):
    def test_direct_db_planning_pass_initializes_source_and_staging_context(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source_instance = root / "mo2-instance"
            source_instance.mkdir()
            source_mods = root / "mo2-mods"
            source_mods.mkdir()
            target_root = root / "vortex-user-data"
            target_root.mkdir()
            (target_root / "state.v2").mkdir()
            game_root = root / "game"
            game_root.mkdir()
            staging_root = root / "vortex-staging"
            staging_root.mkdir()
            executable = root / "Vortex.exe"

            state = {
                "persistent": {"profiles": {}},
                "settings": {
                    "profiles": {},
                    "gameMode": {
                        "discovered": {"skyrimse": {"path": str(game_root)}},
                    },
                },
            }
            manifest = {
                "source": {"manager": "mo2"},
                "game": {"domain": "skyrimse"},
                "extensions": {"transferSelection": {}},
                "profiles": [{}],
            }
            prepared_report = {"archiveInstallQueueJobs": [], "profileId": "profile-id"}

            with (
                patch.object(vortex_direct, "resolve_vortex_user_data_folder", return_value=target_root),
                patch.object(vortex_direct, "ensure_mod_managers_closed"),
                patch.object(vortex_direct, "load_vortex_leveldb_state", return_value=state),
                patch.object(vortex_direct, "ensure_vortex_profile_management_enabled"),
                patch.object(vortex_direct, "_resolve_vortex_game_id", return_value="skyrimse"),
                patch.object(vortex_direct, "_prefilter_source_profile_entries_for_direct_transfer"),
                patch.object(vortex_direct, "_resolve_staging_folder", return_value=staging_root),
                patch.object(vortex_direct, "discover_vortex_executable", return_value=executable),
                patch.object(vortex_direct, "_validate_staging_folder_outside_vortex_installation", return_value=staging_root) as validate,
                patch.object(vortex_direct, "_prepare_mod_entries", return_value=({}, prepared_report, [], {})) as prepare,
            ):
                result = vortex_database.migrate_mo2_profile_to_vortex_direct_db(
                    bundle_path=root / "unused.mvtb",
                    source_instance=source_instance,
                    target_user_data=target_root,
                    target_profile_name="Imported Profile",
                    game_id="skyrimse",
                    logger=logging.getLogger("test.direct_db.source_manager"),
                    platform_name="nt",
                    runner=lambda *_args, **_kwargs: None,
                    source_mods_root=source_mods,
                    bundle_data=(manifest, {}),
                    planning_only=True,
                )

            self.assertEqual(result["operation"], "vortex_profile_import_planned")
            self.assertEqual(prepare.call_args.kwargs["source_mods_root_override"], source_mods)
            self.assertEqual(prepare.call_args.args[5], "Imported Profile")
            self.assertEqual(prepare.call_args.args[4], staging_root)
            self.assertEqual(validate.call_args.args[:2], (staging_root, executable))
            self.assertEqual(validate.call_args.kwargs["game_directory"], str(game_root))


if __name__ == "__main__":
    unittest.main()
