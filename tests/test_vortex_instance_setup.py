# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge import vortex_instance
from mo2_vortex_bridge.vortex_instance import (
    MANIFEST_NAME,
    SHORTCUT_NAME,
    find_profile2_shortcut,
    prepare_vortex_profile2_instance,
    vortex_profile2_requires_first_launch,
)


class VortexProfile2InstanceTests(unittest.TestCase):
    def _fake_shortcut(self, shortcut_path, executable, user_data_root, **_kwargs):
        shortcut_path.parent.mkdir(parents=True, exist_ok=True)
        shortcut_path.write_text(
            f"TARGET={executable}\nARGS=--user-data \\\"{user_data_root}\\\"\n",
            encoding="utf-8",
        )

    def test_nested_vortex_installation_creates_sibling_data_folder_and_link(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")

            with patch.object(vortex_instance, "_create_windows_shortcut", side_effect=self._fake_shortcut):
                setup = prepare_vortex_profile2_instance(outer, game_id="skyrimse")

            self.assertIsNotNone(setup)
            self.assertEqual(setup.executable, executable.resolve())
            self.assertEqual(setup.data_container, (outer / "Vortex Data").resolve())
            self.assertEqual(setup.user_data_root, (outer / "Vortex Data" / "Instance2").resolve())
            self.assertEqual(
                setup.staging_root,
                (outer / "Vortex Data" / "Instance2" / "skyrimse" / "mods").resolve(),
            )
            self.assertEqual(setup.shortcut_path, outer / "Vortex Data" / SHORTCUT_NAME)
            self.assertTrue(setup.shortcut_path.is_file())
            self.assertTrue((outer / "Vortex Data" / MANIFEST_NAME).is_file())
            self.assertFalse(setup.initialized)
            self.assertTrue(vortex_profile2_requires_first_launch(setup.user_data_root))

    def test_direct_vortex_executable_layout_places_data_folder_next_to_install_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            install_root = Path(temporary) / "Vortex"
            executable = install_root / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")

            with patch.object(vortex_instance, "_create_windows_shortcut", side_effect=self._fake_shortcut):
                setup = prepare_vortex_profile2_instance(install_root, game_id="skyrimse")

            self.assertEqual(setup.data_container, Path(temporary) / "Vortex Data")
            self.assertEqual(setup.user_data_root, Path(temporary) / "Vortex Data" / "Instance2")

    def test_reopening_profile2_uses_manifest_and_same_executable(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")

            with patch.object(vortex_instance, "_create_windows_shortcut", side_effect=self._fake_shortcut):
                first = prepare_vortex_profile2_instance(outer, game_id="skyrimse")
                reopened = prepare_vortex_profile2_instance(first.user_data_root, game_id="skyrimse")

            self.assertEqual(reopened.executable, executable.resolve())
            self.assertEqual(reopened.user_data_root, first.user_data_root)
            self.assertEqual(reopened.shortcut_path, first.shortcut_path)
            self.assertFalse(reopened.created_user_data_root)

    def test_unrelated_existing_profile2_contents_are_not_adopted_or_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")
            data_container = outer / "Vortex Data"
            target = data_container / "Instance2"
            target.mkdir(parents=True)
            sentinel = target / "keep-me.txt"
            sentinel.write_text("user data", encoding="utf-8")

            with patch.object(vortex_instance, "_create_windows_shortcut", side_effect=self._fake_shortcut):
                with self.assertRaises(FileExistsError):
                    prepare_vortex_profile2_instance(outer, game_id="skyrimse")

            self.assertEqual(sentinel.read_text(encoding="utf-8"), "user data")
            self.assertFalse((data_container / MANIFEST_NAME).exists())

    def test_orphaned_nonempty_staging_folder_without_state_is_not_adopted(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")
            staging = outer / "Vortex Data" / "Instance2" / "skyrimse" / "mods"
            staging.mkdir(parents=True)
            sentinel = staging / "unregistered-mod-file.txt"
            sentinel.write_text("leave untouched", encoding="utf-8")

            with patch.object(vortex_instance, "_create_windows_shortcut", side_effect=self._fake_shortcut):
                with self.assertRaises(FileExistsError):
                    prepare_vortex_profile2_instance(outer, game_id="skyrimse")

            self.assertEqual(sentinel.read_text(encoding="utf-8"), "leave untouched")
            self.assertFalse((outer / "Vortex Data" / MANIFEST_NAME).exists())

    def test_first_launch_gate_clears_after_vortex_creates_state_database(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")
            with patch.object(vortex_instance, "_create_windows_shortcut", side_effect=self._fake_shortcut):
                setup = prepare_vortex_profile2_instance(outer, game_id="skyrimse")
            self.assertTrue(vortex_profile2_requires_first_launch(setup.user_data_root))
            (setup.user_data_root / "state.v2").write_bytes(b"created-by-vortex")
            self.assertFalse(vortex_profile2_requires_first_launch(setup.user_data_root))

    def test_instance3_uses_independent_folder_manifest_and_shortcut(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")
            with patch.object(vortex_instance, "_create_windows_shortcut", side_effect=self._fake_shortcut):
                setup = vortex_instance.prepare_vortex_instance(
                    executable, instance_number=3, game_id="skyrimse",
                )
            self.assertEqual(setup.instance_name, "Instance3")
            self.assertEqual(setup.user_data_root, outer / "Vortex Data" / "Instance3")
            self.assertEqual(setup.shortcut_path.name, "Vortex Instance3.lnk")
            manifest = json.loads(setup.manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["instanceNumber"], 3)
            self.assertEqual(manifest["instanceName"], "Instance3")

    def test_legacy_profile2_is_safely_renamed_to_instance2(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")
            data_container = outer / "Vortex Data"
            old_root = data_container / "profile2"
            (old_root / "skyrimse" / "mods").mkdir(parents=True)
            (old_root / "state.v2").write_bytes(b"vortex-state")
            old_marker = data_container / ".mvtb-vortex-profile2.json"
            old_marker.write_text(json.dumps({
                "schemaVersion": 1,
                "instanceName": "profile2",
                "executable": str(executable),
                "userData": str(old_root),
                "shortcut": str(data_container / "Vortex Profile2.lnk"),
            }), encoding="utf-8")

            with patch.object(vortex_instance, "_create_windows_shortcut", side_effect=self._fake_shortcut):
                setup = prepare_vortex_profile2_instance(outer, game_id="skyrimse")

            new_root = data_container / "Instance2"
            self.assertEqual(setup.user_data_root, new_root)
            self.assertTrue(new_root.is_dir())
            self.assertFalse(old_root.exists())
            self.assertFalse(old_marker.exists())
            self.assertTrue((new_root / "state.v2").is_file())
            new_manifest = json.loads((data_container / ".mvtb-vortex-instance2.json").read_text(encoding="utf-8"))
            self.assertEqual(new_manifest["userData"], str(new_root))
            self.assertEqual(new_manifest["migratedFrom"], str(old_root))

    def test_legacy_profile2_migration_refuses_to_run_while_vortex_is_open(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")
            data_container = outer / "Vortex Data"
            old_root = data_container / "profile2"
            old_root.mkdir(parents=True)
            (old_root / "sentinel.txt").write_text("preserve", encoding="utf-8")
            marker = data_container / ".mvtb-vortex-profile2.json"
            marker.write_text(json.dumps({
                "schemaVersion": 1,
                "instanceName": "profile2",
                "executable": str(executable),
                "userData": str(old_root),
            }), encoding="utf-8")

            with patch("mo2_vortex_bridge.vortex_direct.find_running_mod_managers", return_value=["Vortex.exe"]):
                with self.assertRaisesRegex(RuntimeError, "currently running"):
                    vortex_instance._migrate_legacy_profile2_to_instance2(data_container)

            self.assertTrue(old_root.is_dir())
            self.assertFalse((data_container / "Instance2").exists())
            self.assertTrue(marker.is_file())
            self.assertEqual((old_root / "sentinel.txt").read_text(encoding="utf-8"), "preserve")

    def test_legacy_profile2_migration_refuses_leveldb_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")
            data_container = outer / "Vortex Data"
            old_root = data_container / "profile2"
            state_db = old_root / "state.v2"
            state_db.mkdir(parents=True)
            (state_db / "LOCK").write_text("locked", encoding="utf-8")
            marker = data_container / ".mvtb-vortex-profile2.json"
            marker.write_text(json.dumps({
                "schemaVersion": 1,
                "instanceName": "profile2",
                "executable": str(executable),
                "userData": str(old_root),
            }), encoding="utf-8")

            with self.assertRaisesRegex(RuntimeError, "still locked"):
                vortex_instance._migrate_legacy_profile2_to_instance2(data_container)

            self.assertTrue(old_root.is_dir())
            self.assertFalse((data_container / "Instance2").exists())
            self.assertTrue(marker.is_file())

    def test_legacy_profile2_migration_refuses_to_merge_when_instance2_already_exists(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")
            data_container = outer / "Vortex Data"
            old_root = data_container / "profile2"
            old_root.mkdir(parents=True)
            (old_root / "old.txt").write_text("old", encoding="utf-8")
            new_root = data_container / "Instance2"
            new_root.mkdir(parents=True)
            (new_root / "new.txt").write_text("new", encoding="utf-8")
            (data_container / ".mvtb-vortex-profile2.json").write_text(json.dumps({
                "schemaVersion": 1, "instanceName": "profile2",
                "executable": str(executable), "userData": str(old_root),
            }), encoding="utf-8")
            with self.assertRaises(FileExistsError):
                prepare_vortex_profile2_instance(outer, game_id="skyrimse")
            self.assertEqual((old_root / "old.txt").read_text(encoding="utf-8"), "old")
            self.assertEqual((new_root / "new.txt").read_text(encoding="utf-8"), "new")

    def test_non_vortex_folder_is_not_reinterpreted_as_installation(self):
        with tempfile.TemporaryDirectory() as temporary:
            unrelated = Path(temporary) / "Mods"
            unrelated.mkdir()
            self.assertIsNone(prepare_vortex_profile2_instance(unrelated, game_id="skyrimse"))

    def test_shortcut_script_uses_selected_executable_and_user_data_argument(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            executable = root / "Vortex.exe"
            executable.write_bytes(b"fake exe")
            user_data = root / "Vortex Data" / "Instance2"
            shortcut = root / "Vortex Data" / SHORTCUT_NAME

            class Result:
                returncode = 0
                stdout = ""
                stderr = ""

            captured = {}

            def fake_runner(command, **_kwargs):
                captured["command"] = command
                # The real script saves the shortcut through the Windows Shell COM API.
                shortcut.parent.mkdir(parents=True, exist_ok=True)
                shortcut.write_bytes(b"fake lnk")
                return Result()

            with patch.object(vortex_instance.os, "name", "nt"):
                vortex_instance._create_windows_shortcut(
                    shortcut, executable, user_data, runner=fake_runner, platform_name="nt",
                )

            encoded = captured["command"][captured["command"].index("-EncodedCommand") + 1]
            script = base64.b64decode(encoded).decode("utf-16le")
            self.assertIn(str(executable), script)
            self.assertIn(f'--user-data "{user_data}"', script)
            self.assertIn(str(shortcut), script)
            self.assertTrue(shortcut.is_file())

    def test_find_profile2_shortcut_checks_selected_and_data_folders_and_exact_user_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selected = root / "Vortex"
            data = root / "Vortex Data"
            selected.mkdir(); data.mkdir()
            link = data / "Profile2.lnk"
            link.write_bytes(b"fake shortcut")
            executable = selected / "Vortex.exe"
            executable.write_bytes(b"fake exe")
            user_data = data / "profile2"

            class Result:
                returncode = 0
                stdout = f'{executable}\n--user-data "{user_data}"\n'
                stderr = ""

            found = find_profile2_shortcut(
                [selected, data], user_data,
                runner=lambda *_args, **_kwargs: Result(), platform_name="nt",
            )
            self.assertEqual(found, link.resolve())

    def test_find_profile2_shortcut_rejects_link_for_another_user_data_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); root.mkdir(exist_ok=True)
            link = root / "Profile2.lnk"; link.write_bytes(b"fake")
            executable = root / "Vortex.exe"; executable.write_bytes(b"fake")
            expected = root / "profile2"
            other = root / "profile1"

            class Result:
                returncode = 0
                stdout = f'{executable}\n--user-data "{other}"\n'
                stderr = ""

            self.assertIsNone(find_profile2_shortcut(
                [root], expected, runner=lambda *_args, **_kwargs: Result(), platform_name="nt",
            ))


if __name__ == "__main__":
    unittest.main()
