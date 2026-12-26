# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mo2_vortex_bridge import vortex_cli, vortex_direct


class _ReachedProfilePreparation(Exception):
    pass


class VortexCliOverwriteConfirmationTests(unittest.TestCase):
    def test_confirmed_overwrite_is_forwarded_to_profile_preparation(self):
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
                "persistent": {
                    "mods": {"skyrimse": {}},
                    "profiles": {
                        "existing01": {
                            "id": "existing01",
                            "name": "TP_1",
                            "gameId": "skyrimse",
                        },
                    },
                },
                "settings": {"gameMode": {"current": "skyrimse"}, "interface": {"profilesVisible": True}},
            }
            preflight = SimpleNamespace(
                target_root=target,
                state=state,
                snapshot=SimpleNamespace(path=snapshot_path),
                backup_mtime_ns=snapshot_path.stat().st_mtime_ns,
            )
            manifest = {
                "source": {"manager": "mo2"},
                "game": {"domain": "skyrimse"},
                "profiles": [{"name": "MO2 Profile", "mods": []}],
                "mods": [],
            }
            help_result = SimpleNamespace(
                returncode=0,
                stdout="Vortex CLI options: --merge --user-data --get --del",
                stderr="",
            )

            def fake_runner(*_args, **_kwargs):
                return help_result

            with patch.object(vortex_direct, "find_running_mod_managers", return_value=[]), \
                 patch.object(vortex_direct, "discover_vortex_executable", return_value=root / "Vortex" / "Vortex.exe"), \
                 patch.object(vortex_direct, "_prepare_mod_entries", side_effect=_ReachedProfilePreparation) as prepare:
                with self.assertRaises(_ReachedProfilePreparation):
                    vortex_cli.migrate_mo2_profile_to_vortex(
                        bundle_path=root / "unused.mvtb",
                        source_instance=source,
                        target_user_data=target,
                        target_profile_name="TP_1",
                        game_id="skyrimse",
                        logger=logging.getLogger("test.vortex-cli-overwrite"),
                        runner=fake_runner,
                        platform_name="nt",
                        preflight=preflight,
                        overwrite_existing_profile=True,
                        source_mods_root=source_mods,
                        bundle_data=(manifest, {}),
                        fomod_version_matching=False,
                    )

            self.assertIs(prepare.call_args.kwargs["overwrite_existing_profile"], True)
            self.assertIs(prepare.call_args.kwargs["fomod_version_matching"], False)

    def test_profile_transfer_forwards_the_fomod_matching_option_to_cli_merge(self):
        import ast
        import inspect
        import textwrap

        from mo2_vortex_bridge.transfer_gui import ProfileTransferDialog

        tree = ast.parse(textwrap.dedent(inspect.getsource(ProfileTransferDialog._transfer_worker)))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == "migrate_mo2_profile_to_vortex"]
        self.assertEqual(len(calls), 1)
        option = next(item.value for item in calls[0].keywords if item.arg == "fomod_version_matching")
        self.assertIn("'fomod_version_matching'", ast.unparse(option))


    def test_cli_overwrite_backs_up_existing_profile_directory_before_recreating_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile_dir = root / "Vortex" / "skyrimse" / "profiles" / "hSB49iVee"
            profile_dir.mkdir(parents=True)
            old_plugins = profile_dir / "plugins.txt"
            old_plugins.write_text("old profile data\n", encoding="utf-8")
            backup_root = root / "backup"
            backup_root.mkdir()

            backup = vortex_direct._backup_existing_vortex_profile_directory(
                profile_dir, backup_root, True, logging.getLogger("test.vortex-profile-overwrite"),
            )

            self.assertEqual(backup, backup_root / "replaced_profile_files")
            self.assertEqual((backup / "plugins.txt").read_text(encoding="utf-8"), "old profile data\n")
            # This mirrors the CLI merge path after a successful backup.
            import shutil
            shutil.rmtree(profile_dir)
            profile_dir.mkdir(parents=False)
            (profile_dir / "plugins.txt").write_text("new profile data\n", encoding="utf-8")
            self.assertEqual((backup / "plugins.txt").read_text(encoding="utf-8"), "old profile data\n")
            self.assertEqual((profile_dir / "plugins.txt").read_text(encoding="utf-8"), "new profile data\n")

    def test_cli_overwrite_does_not_remove_existing_profile_directory_without_confirmation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile_dir = root / "Vortex" / "skyrimse" / "profiles" / "hSB49iVee"
            profile_dir.mkdir(parents=True)
            original = profile_dir / "plugins.txt"
            original.write_text("keep me\n", encoding="utf-8")
            backup_root = root / "backup"
            backup_root.mkdir()

            with self.assertRaisesRegex(FileExistsError, "refusing to overwrite"):
                vortex_direct._backup_existing_vortex_profile_directory(
                    profile_dir, backup_root, False, logging.getLogger("test.vortex-profile-overwrite-guard"),
                )

            self.assertTrue(original.is_file())
            self.assertEqual(original.read_text(encoding="utf-8"), "keep me\n")
            self.assertFalse((backup_root / "replaced_profile_files").exists())

    def test_unconfirmed_existing_profile_is_still_rejected_by_entry_preparation(self):
        state = {
            "persistent": {
                "mods": {"skyrimse": {}},
                "profiles": {
                    "existing01": {
                        "id": "existing01",
                        "name": "TP_1",
                        "gameId": "skyrimse",
                    },
                },
            },
            "settings": {},
        }
        manifest = {
            "source": {"manager": "mo2"},
            "profiles": [{"name": "MO2 Profile", "mods": []}],
            "mods": [],
            "extensions": {"transferSelection": {}},
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaisesRegex(FileExistsError, "Confirm overwrite first"):
                vortex_direct._prepare_mod_entries(
                    manifest=manifest,
                    source_root=root,
                    target_state=state,
                    game_id="skyrimse",
                    staging_root=root / "staging",
                    target_profile_name="TP_1",
                    use_hardlinks=False,
                    logger=logging.getLogger("test.vortex-cli-overwrite-guard"),
                    overwrite_existing_profile=False,
                )


if __name__ == "__main__":
    unittest.main()
