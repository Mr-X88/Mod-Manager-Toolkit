# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge import transfer_gui, vortex_cli, vortex_direct


class VortexManualProfileActivationTests(unittest.TestCase):
    def test_profile_preparation_does_not_change_active_profile_or_game_settings(self):
        previous_settings = {
            "profiles": {
                "activeProfileId": "existing-active-profile",
                "lastActiveProfile": {"skyrimse": "existing-skyrim-profile"},
            },
            "gameMode": {"current": "fallout4"},
        }
        state = {
            "persistent": {"mods": {"skyrimse": {}}, "profiles": {}},
            "settings": previous_settings,
        }
        manifest = {
            "source": {"manager": "mo2"},
            "game": {"domain": "skyrimse"},
            "profiles": [{"name": "MO2 Profile", "mods": []}],
            "mods": [],
            "extensions": {"transferSelection": {}},
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            patch_data, report, _temporary_folders, _new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest,
                source_root=root,
                target_state=state,
                game_id="skyrimse",
                staging_root=root / "staging",
                target_profile_name="Imported MO2 Profile",
                use_hardlinks=False,
                logger=logging.getLogger("test.vortex-manual-profile-selection"),
                defer_profile_activation=True,
            )

        self.assertIn("persistent", patch_data)
        self.assertNotIn("settings", patch_data)
        self.assertEqual(state["settings"], previous_settings)
        self.assertTrue(report.get("profileId"))

    def test_cli_migration_forwards_manual_activation_policy_to_profile_preparation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "MO2"
            source.mkdir()
            source_mods = source / "mods"
            source_mods.mkdir()
            target = root / "Vortex_Data" / "profile"
            (target / "state.v2").mkdir(parents=True)
            snapshot_path = root / "vortex-full-state.json"
            snapshot_path.write_text("{}", encoding="utf-8")
            state = {
                "persistent": {"mods": {"skyrimse": {}}, "profiles": {}},
                "settings": {
                    "profiles": {
                        "activeProfileId": "old-profile",
                        "lastActiveProfile": {"skyrimse": "old-profile"},
                    },
                    "gameMode": {"current": "skyrimse"}, "interface": {"profilesVisible": True},
                },
            }
            preflight = type("Preflight", (), {
                "target_root": target,
                "state": state,
                "snapshot": type("Snapshot", (), {"path": snapshot_path})(),
                "backup_mtime_ns": snapshot_path.stat().st_mtime_ns,
            })()
            manifest = {
                "source": {"manager": "mo2"},
                "game": {"domain": "skyrimse"},
                "profiles": [{"name": "MO2 Profile", "mods": []}],
                "mods": [],
                "extensions": {"transferSelection": {}},
            }
            help_result = type("Result", (), {
                "returncode": 0,
                "stdout": "Vortex CLI options: --merge --user-data --get --del",
                "stderr": "",
            })()

            class ReachedPreparation(Exception):
                pass

            with patch.object(vortex_direct, "find_running_mod_managers", return_value=[]), \
                 patch.object(vortex_direct, "discover_vortex_executable", return_value=root / "Vortex" / "Vortex.exe"), \
                 patch.object(vortex_direct, "_prepare_mod_entries", side_effect=ReachedPreparation) as prepare:
                with self.assertRaises(ReachedPreparation):
                    vortex_cli.migrate_mo2_profile_to_vortex(
                        bundle_path=root / "unused.mvtb",
                        source_instance=source,
                        target_user_data=target,
                        target_profile_name="Imported MO2 Profile",
                        game_id="skyrimse",
                        logger=logging.getLogger("test.vortex-cli-manual-profile-selection"),
                        runner=lambda *_args, **_kwargs: help_result,
                        platform_name="nt",
                        preflight=preflight,
                        source_mods_root=source_mods,
                        bundle_data=(manifest, {}),
                    )

            self.assertIs(prepare.call_args.kwargs["defer_profile_activation"], True)

    def test_start_question_follows_every_successful_transfer(self):
        self.assertTrue(transfer_gui._should_offer_target_manager_launch("MO2", "Vortex"))
        self.assertTrue(transfer_gui._should_offer_target_manager_launch("Vortex", "MO2"))
        self.assertTrue(transfer_gui._should_offer_target_manager_launch("Vortex", "Vortex"))
        self.assertTrue(transfer_gui._should_offer_target_manager_launch("MO2", "MO2"))
        self.assertTrue(transfer_gui._should_offer_target_manager_launch(
            "MO2", "MO2", {"status": "created_with_missing_mods"}))
        self.assertFalse(transfer_gui._should_offer_target_manager_launch(
            "MO2", "Vortex", {"status": "handoff_prepared_with_missing_archives"}))

        self.assertTrue(transfer_gui._should_offer_target_manager_launch(
            "MO2", "Vortex", {"operation": "direct_mo2_to_vortex", "status": "created"},
        ))
        self.assertTrue(transfer_gui._should_offer_target_manager_launch(
            "MO2", "Vortex", {
                "operation": "direct_mo2_to_vortex", "status": "created_with_warnings",
                "transferStatus": "completed_with_warnings",
            },
        ))
        self.assertFalse(transfer_gui._should_offer_target_manager_launch(
            "MO2", "Vortex", {"operation": "direct_mo2_to_vortex", "status": "failed"},
        ))
        self.assertFalse(transfer_gui._should_offer_target_manager_launch(
            "MO2", "Vortex", {"operation": "handoff_prepared", "status": "handoff_prepared"},
        ))
        self.assertEqual(transfer_gui._target_manager_launch_label("Vortex"), "Vortex")
        self.assertEqual(transfer_gui._target_manager_launch_label("MO2"), "Mod Organizer 2 (MO2)")

    def test_confirmed_vortex_launch_is_skipped_when_vortex_is_already_running(self):
        appended = []
        dummy = type("DummyDialog", (), {
            "_append_log": lambda self, message, *_args, **_kwargs: appended.append(str(message)),
        })()
        options = {
            "target_manager": "Vortex",
            "target_path": "C:/VortexData",
            "target_profile": "Imported MO2 Profile",
        }
        with patch.object(transfer_gui, "find_running_mod_managers", return_value=["Vortex"]), \
             patch.object(transfer_gui.subprocess, "Popen") as popen:
            transfer_gui.launch_target_manager(dummy, options, {})
        popen.assert_not_called()
        self.assertTrue(any("already running" in item for item in appended))

    def _ask_after_import(self, result):
        from mo2_vortex_bridge.collection_gui import CollectionTransferPanel
        asked, started = [], []
        panel = type("Panel", (), {
            "_t": lambda self, key: "{manager}" if key == "launch_manager_import_prompt" else key,
            "_append_log": lambda self, *_args: None,
            "_collection_vortex_executable": lambda self: "C:/Vortex.exe",
            "_show_centered_confirmation": lambda self, _title, prompt, *_labels: asked.append(prompt) or True,
        })()
        with patch.object(transfer_gui, "launch_target_manager", lambda _panel, options, _result: started.append(options)):
            CollectionTransferPanel._offer_manager_launch(panel, result)
        return asked, started

    def test_start_question_follows_collection_and_wabbajack_imports(self):
        from mo2_vortex_bridge.collection_gui import CollectionTransferPanel
        for target, args, imported, label in (
            ("mo2", ("C:/MO2", "Old name"), {"mo2Result": {"status": "created", "targetProfile": "C:/MO2/profiles/New"}},
             "Mod Organizer 2 (MO2)"),
            ("vortex_profile", ("C:/Data", "skyrimse"), {"status": "created"}, "Vortex"),
            ("vortex_collection", ("C:/Data", "skyrimse"), {"status": "created_with_warnings"}, "Vortex"),
        ):
            panel = type("Panel", (), {"_import_bundle_worker": lambda self, *_args, _result=imported: dict(_result)})()
            result = CollectionTransferPanel._import_worker(panel, None, "bundle", target, *args)
            for finished in (result, {"operation": "wabbajack_install_import", "transfer": result}):
                asked, started = self._ask_after_import(finished)
                self.assertEqual(asked, [label])
                self.assertEqual(started[0]["target_path"], args[0])
                if target == "mo2":
                    self.assertEqual(started[0]["target_profile"], "New")
        self.assertEqual(self._ask_after_import({"destination": "Profile Data JSON"}), ([], []))

    def test_opening_vortex_never_selects_the_imported_profile_or_forces_game_switch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            executable = root / "Vortex.exe"
            target_user_data = root / "VortexData"
            with patch.object(transfer_gui, "discover_vortex_executable", return_value=executable):
                command, working_directory = transfer_gui._build_target_manager_launch_spec(
                    "Vortex",
                    target_user_data,
                    "Imported MO2 Profile",
                    game_id="skyrimse",
                    result={"targetProfileId": "new-imported-profile"},
                )

        self.assertEqual(command, [str(executable), "--user-data", str(target_user_data.resolve())])
        self.assertNotIn("--profile", command)
        self.assertNotIn("--game", command)
        self.assertEqual(working_directory, executable.parent)


if __name__ == "__main__":
    unittest.main()
