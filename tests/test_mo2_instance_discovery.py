# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge import mo2_instance
from mo2_vortex_bridge.transfer import inspect_mo2_instance, resolve_mo2_instance
from mo2_vortex_bridge.transfer_gui import _build_target_manager_launch_spec


class MO2InstanceDiscoveryTests(unittest.TestCase):
    def setUp(self):
        # An open or remembered MO2 of this computer is not part of these tests.
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        appdata = patch.dict(os.environ, {"APPDATA": temporary.name})
        appdata.start()
        self.addCleanup(appdata.stop)
        running = patch.object(mo2_instance, "_running_mo2_executables", return_value=[])
        running.start()
        self.addCleanup(running.stop)

    def _write_instance(self, root: Path, *, base: Path | None = None, executable: bool = True) -> tuple[Path, Path, Path, Path]:
        root.mkdir(parents=True, exist_ok=True)
        base = base or root
        mods = base / "mods"
        profiles = base / "profiles"
        downloads = base / "downloads"
        for folder in (mods, profiles, downloads):
            folder.mkdir(parents=True, exist_ok=True)
        (mods / "Example Mod").mkdir()
        profile = profiles / "Default"
        profile.mkdir()
        (profile / "modlist.txt").write_text("+Example Mod\n", encoding="utf-8")
        (root / "ModOrganizer.ini").write_text(
            "[Settings]\n"
            "gameName=Skyrim Special Edition\n"
            f"base_directory={base}\n"
            "mod_directory=%BASE_DIR%/mods\n"
            "profiles_directory=%BASE_DIR%/profiles\n"
            "download_directory=%BASE_DIR%/downloads\n",
            encoding="utf-8",
        )
        if executable:
            (root / "ModOrganizer.exe").write_bytes(b"mock executable")
        return mods, profiles, downloads, profile

    def test_portable_app_folder_is_valid_even_when_data_folders_are_configured_elsewhere(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "MO2 App"
            data = Path(temp) / "MO2 Data"
            mods, profiles, downloads, _profile = self._write_instance(root, base=data)

            resolved = resolve_mo2_instance(root)
            self.assertEqual(resolved, root.resolve())
            info = inspect_mo2_instance(root)
            self.assertEqual(Path(info["modsDir"]), mods)
            self.assertEqual(Path(info["profilesDir"]), profiles)
            self.assertEqual(Path(info["downloadsDir"]), downloads)
            self.assertEqual(info["modCount"], 1)
            self.assertEqual(len(info["profiles"]), 1)
            self.assertEqual(info["gameDomain"], "Skyrim Special Edition")

    def test_selected_modorganizer_exe_folder_resolves_to_single_global_instance(self):
        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            app = temp_path / "MO2 Install"
            app.mkdir()
            (app / "ModOrganizer.exe").write_bytes(b"mock executable")
            local_app_data = temp_path / "LocalAppData"
            global_instance = local_app_data / "ModOrganizer" / "Skyrim Special Edition"
            data = temp_path / "MO2 Data"
            self._write_instance(global_instance, base=data, executable=False)

            with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_data)}, clear=False):
                resolved = resolve_mo2_instance(app)
                self.assertEqual(resolved, global_instance.resolve())
                executable = mo2_instance.discover_mo2_executable(resolved)
                self.assertEqual(executable, (app / "ModOrganizer.exe").resolve())

    def test_registry_active_instance_wins_when_multiple_global_instances_exist(self):
        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            local_app_data = temp_path / "LocalAppData"
            first = local_app_data / "ModOrganizer" / "InstanceA"
            second = local_app_data / "ModOrganizer" / "InstanceB"
            self._write_instance(first, base=temp_path / "DataA", executable=False)
            self._write_instance(second, base=temp_path / "DataB", executable=False)
            with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_data)}, clear=False), \
                    patch.object(mo2_instance, "_registry_strings", return_value=["LastInstance", "InstanceB"]):
                self.assertEqual(mo2_instance.detect_mo2_instance(), second.resolve())

    def test_instance_discovery_uses_direct_global_instance_children_not_instances_subfolder(self):
        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            local_app_data = temp_path / "LocalAppData"
            valid = local_app_data / "ModOrganizer" / "DirectChild"
            nested_wrong = local_app_data / "ModOrganizer" / "instances" / "NotMO2"
            self._write_instance(valid, base=temp_path / "Data", executable=False)
            nested_wrong.mkdir(parents=True)
            (nested_wrong / "ModOrganizer.ini").write_text("[Settings]\n", encoding="utf-8")
            with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_data)}, clear=False):
                found = mo2_instance.discover_mo2_instances()
            self.assertEqual(found, [valid.resolve()])

    def test_modorganizer_ini_only_needs_configured_paths_not_root_mods_profiles(self):
        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            root = temp_path / "GlobalInstance"
            data = temp_path / "CustomBase"
            mods, profiles, downloads, _profile = self._write_instance(root, base=data, executable=False)
            self.assertFalse((root / "mods").exists())
            self.assertFalse((root / "profiles").exists())
            self.assertEqual(resolve_mo2_instance(root), root.resolve())
            report = inspect_mo2_instance(root)
            self.assertEqual(Path(report["modsDir"]), mods)
            self.assertEqual(Path(report["profilesDir"]), profiles)
            self.assertEqual(Path(report["downloadsDir"]), downloads)

    def test_launch_spec_uses_executable_folder_remembered_from_selected_app_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            app = temp_path / "MO2 Install"
            app.mkdir()
            (app / "ModOrganizer.exe").write_bytes(b"mock executable")
            local_app_data = temp_path / "LocalAppData"
            global_instance = local_app_data / "ModOrganizer" / "TestInstance"
            self._write_instance(global_instance, base=temp_path / "Data", executable=False)
            with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_data)}, clear=False):
                instance_root = resolve_mo2_instance(app)
                command, working_dir = _build_target_manager_launch_spec("MO2", instance_root, "Default")
            self.assertEqual(command[0], str((app / "ModOrganizer.exe").resolve()))
            self.assertEqual(command[1:], ["--profile", "Default"])
            self.assertEqual(working_dir, app.resolve())

    def test_instance_ini_is_recognized_even_if_configured_data_folders_are_temporarily_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Portable MO2"
            root.mkdir()
            (root / "ModOrganizer.exe").write_bytes(b"mock executable")
            (root / "ModOrganizer.ini").write_text(
                "[Settings]\n"
                "gameName=Skyrim Special Edition\n"
                f"base_directory={root / 'Data'}\n"
                "mod_directory=%BASE_DIR%/mods\n"
                "profiles_directory=%BASE_DIR%/profiles\n",
                encoding="utf-8",
            )
            # The instance marker is enough for path resolution. The later
            # inspection step will provide a precise error if the data drive
            # or one of its configured folders is actually unavailable.
            self.assertEqual(resolve_mo2_instance(root), root.resolve())

    def test_automatic_detection_finds_portable_instance_from_running_process_anywhere(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Nonstandard Drive" / "Test Data" / "Skyrim SE" / "MO2"
            mods, profiles, downloads, _profile = self._write_instance(root, base=root, executable=True)
            process_exe = root / "ModOrganizer.exe"
            with patch.object(mo2_instance, "_running_mo2_executables", return_value=[process_exe]), \
                    patch.object(mo2_instance, "_global_instance_roots", return_value=[]), \
                    patch.object(mo2_instance, "_app_path_executables", return_value=[]), \
                    patch.object(mo2_instance, "_uninstall_registry_executables", return_value=[]), \
                    patch.object(mo2_instance, "_portable_install_candidates", return_value=[]):
                detected = mo2_instance.detect_mo2_instance()
            self.assertEqual(detected, root.resolve())
            self.assertEqual(Path(mo2_instance.mo2_instance_paths(detected)["mods"]), mods)
            self.assertEqual(Path(mo2_instance.mo2_instance_paths(detected)["profiles"]), profiles)

    def test_explicitly_selected_portable_instance_is_remembered_for_future_auto_detection(self):
        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            appdata = temp_path / "Roaming"
            root = temp_path / "Unusual Install Location" / "MO2"
            self._write_instance(root, base=root, executable=True)
            with patch.dict(os.environ, {"APPDATA": str(appdata)}, clear=False):
                remembered = mo2_instance.remember_mo2_instance(root)
                self.assertEqual(remembered, root.resolve())
                with patch.object(mo2_instance, "_running_mo2_executables", return_value=[]), \
                        patch.object(mo2_instance, "_global_instance_roots", return_value=[]), \
                        patch.object(mo2_instance, "_app_path_executables", return_value=[]), \
                        patch.object(mo2_instance, "_uninstall_registry_executables", return_value=[]), \
                        patch.object(mo2_instance, "_portable_install_candidates", return_value=[]):
                    self.assertEqual(mo2_instance.detect_mo2_instance(), root.resolve())
            hint_file = appdata / "MO2VortexTransferBridge" / "mo2_instance_hints.json"
            self.assertTrue(hint_file.is_file())
            hints = json.loads(hint_file.read_text(encoding="utf-8"))
            self.assertEqual([item["root"] for item in hints["instances"]], [str(root.resolve())])

    def test_selected_executable_folder_is_recognized_even_before_instance_data_is_resolved(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp) / "MO2 Application"
            app.mkdir()
            (app / "ModOrganizer.exe").write_bytes(b"mock executable")
            with patch.object(mo2_instance, "_global_instance_roots", return_value=[]):
                self.assertEqual(resolve_mo2_instance(app), app.resolve())
                self.assertEqual(mo2_instance.discover_mo2_executable(app), (app / "ModOrganizer.exe").resolve())

    def test_selected_modorganizer_executable_file_is_resolved(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Portable MO2"
            self._write_instance(root, base=root, executable=True)
            self.assertEqual(resolve_mo2_instance(root / "ModOrganizer.exe"), root.resolve())

    def test_automatic_detection_has_no_machine_specific_path_constants(self):
        source = Path(mo2_instance.__file__).read_text(encoding="utf-8")
        self.assertNotIn(r"D:\Test Data\Skyrim SE\MO2", source)
        self.assertIn("LOCALAPPDATA", source)
        self.assertIn("ModOrganizer.ini", source)


if __name__ == "__main__":
    unittest.main()
    def test_fomod_plus_detector_checks_only_selected_executable_plugins_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "MO2 Instance"
            data = Path(temp) / "MO2 Data"
            self._write_instance(root, base=data, executable=False)
            app = Path(temp) / "MO2 App"
            app.mkdir()
            executable = app / "ModOrganizer.exe"
            executable.write_bytes(b"mock executable")
            selected_plugins = app / "plugins"
            selected_plugins.mkdir()
            (selected_plugins / "fomod_plus_installer.dll").write_bytes(b"dll")
            (selected_plugins / "fomod_plus_scanner.dll").write_bytes(b"dll")
            # A matching DLL in the data directory must not count.
            (data / "plugins").mkdir()
            (data / "plugins" / "fomod_plus_patch_finder.dll").write_bytes(b"dll")
            key = os.path.normcase(str(root.resolve()))
            with patch.dict(mo2_instance._EXECUTABLE_HINTS, {key: executable}):
                result = mo2_instance.detect_mo2_fomod_plus_plugins(root)
            self.assertTrue(result["detected"])
            self.assertEqual(result["files"], ["fomod_plus_installer.dll", "fomod_plus_scanner.dll"])

    def test_fomod_plus_detector_does_not_search_recursively(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "MO2"
            self._write_instance(root)
            nested = root / "plugins" / "nested"
            nested.mkdir(parents=True)
            (nested / "fomod_plus_installer.dll").write_bytes(b"dll")
            result = mo2_instance.detect_mo2_fomod_plus_plugins(root)
            self.assertFalse(result["detected"])
            self.assertEqual(result["state"], "not_found")

    def test_fomod_plus_detector_ignores_unrelated_and_symlink_dlls(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "MO2"
            self._write_instance(root)
            plugins = root / "plugins"
            plugins.mkdir()
            (plugins / "other_plugin.dll").write_bytes(b"dll")
            external = Path(temp) / "fomod_plus_scanner.dll"
            external.write_bytes(b"dll")
            try:
                (plugins / "fomod_plus_scanner.dll").symlink_to(external)
            except (OSError, NotImplementedError):
                self.skipTest("Symlinks are not available in this test environment")
            result = mo2_instance.detect_mo2_fomod_plus_plugins(root)
            self.assertFalse(result["detected"])
            self.assertEqual(result["files"], [])

