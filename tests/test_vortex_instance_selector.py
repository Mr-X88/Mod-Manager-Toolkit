# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge import vortex_instance
from mo2_vortex_bridge.transfer_gui import (
    default_vortex_user_data_root,
    infer_vortex_instance_number,
    vortex_instance_data_container,
    vortex_instance_user_data_path,
)
from mo2_vortex_bridge.vortex_files import (
    discover_vortex_state_file,
    is_vortex_user_data_folder,
    resolve_vortex_user_data_folder,
)


class VortexInstanceSelectorTests(unittest.TestCase):
    def test_instance_one_uses_windows_roaming_vortex_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            appdata = Path(temporary) / "Users" / "ExampleUser" / "AppData" / "Roaming"
            with patch.dict(os.environ, {"APPDATA": str(appdata)}):
                self.assertEqual(
                    default_vortex_user_data_root(),
                    (appdata / "Vortex").resolve(),
                )
                self.assertEqual(vortex_instance_user_data_path(1), (appdata / "Vortex").resolve())

    def test_instances_two_through_ten_use_instance_numbered_sibling_folders(self):
        with tempfile.TemporaryDirectory() as temporary:
            install_root = Path(temporary) / "Vortex" / "Vortex"
            executable = install_root / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")

            container = (Path(temporary) / "Vortex" / "Vortex Data").resolve()
            self.assertEqual(vortex_instance_data_container(executable), container)
            for number in range(2, 11):
                self.assertEqual(
                    vortex_instance_user_data_path(number, executable),
                    container / f"Instance{number}",
                )

    def test_selector_value_is_inferred_from_default_instance_and_instance_number(self):
        with tempfile.TemporaryDirectory() as temporary:
            appdata = Path(temporary) / "Roaming"
            with patch.dict(os.environ, {"APPDATA": str(appdata)}):
                self.assertEqual(infer_vortex_instance_number(appdata / "Vortex"), 1)
                self.assertEqual(infer_vortex_instance_number(Path(temporary) / "Vortex Data" / "Instance2"), 2)
                self.assertEqual(infer_vortex_instance_number(Path(temporary) / "Vortex Data" / "Instance3"), 3)
                self.assertEqual(infer_vortex_instance_number(Path(temporary) / "Vortex Data" / "Instance10"), 10)

    def test_instance_three_resolves_from_data_container_and_state_database(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")
            with patch.object(vortex_instance, "_create_windows_shortcut"):
                setup = vortex_instance.prepare_vortex_instance(executable, instance_number=3, game_id="skyrimse")
            state_file = setup.user_data_root / "state.v2"
            state_file.write_bytes(b"vortex-state")

            self.assertEqual(resolve_vortex_user_data_folder(setup.data_container), setup.user_data_root)
            self.assertEqual(resolve_vortex_user_data_folder(state_file), setup.user_data_root)

    def test_obsolete_root_level_json_state_is_not_auto_discovered(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "Vortex"
            root.mkdir()
            (root / "state.json").write_text(
                json.dumps({"persistent": {"mods": {"skyrimse": {}}}}),
                encoding="utf-8",
            )
            self.assertFalse(is_vortex_user_data_folder(root))
            with self.assertRaises(FileNotFoundError):
                discover_vortex_state_file(vortex_dir=root)

    def test_data_container_with_multiple_instances_requires_explicit_selection(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")
            with patch.object(vortex_instance, "_create_windows_shortcut"):
                vortex_instance.prepare_vortex_instance(executable, instance_number=2, game_id="skyrimse")
                vortex_instance.prepare_vortex_instance(executable, instance_number=3, game_id="skyrimse")

            with self.assertRaisesRegex(ValueError, "multiple managed instances"):
                resolve_vortex_user_data_folder(outer / "Vortex Data")
            self.assertEqual(
                resolve_vortex_user_data_folder(outer / "Vortex Data" / "Instance3"),
                (outer / "Vortex Data" / "Instance3").resolve(),
            )


if __name__ == "__main__":
    unittest.main()
