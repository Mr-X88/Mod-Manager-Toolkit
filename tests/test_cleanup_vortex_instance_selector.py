# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge.gui import (
    cleanup_vortex_instance_user_data_path,
    infer_cleanup_vortex_instance_number,
)


class CleanupVortexInstanceSelectorTests(unittest.TestCase):
    def test_instance_one_uses_current_users_roaming_vortex_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            appdata = Path(temporary) / "Users" / "Tester" / "AppData" / "Roaming"
            with patch.dict(os.environ, {"APPDATA": str(appdata)}):
                self.assertEqual(
                    cleanup_vortex_instance_user_data_path(1),
                    (appdata / "Vortex").resolve(),
                )
                self.assertEqual(
                    infer_cleanup_vortex_instance_number(appdata / "Vortex"),
                    1,
                )

    def test_instance_selection_uses_sibling_data_container_of_current_instance(self):
        with tempfile.TemporaryDirectory() as temporary:
            container = Path(temporary) / "Vortex" / "Vortex Data"
            selected_anchor = container / "Instance4"
            for number in range(2, 11):
                selected = cleanup_vortex_instance_user_data_path(
                    number, anchor_paths=[selected_anchor],
                )
                self.assertEqual(selected, (container / f"Instance{number}").resolve())
                self.assertFalse(selected.exists(), "Selecting an instance must not create it")

    def test_instance2_anchor_resolves_only_canonical_instance_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            instance = Path(temporary) / "Vortex Data" / "Instance2"
            self.assertEqual(
                cleanup_vortex_instance_user_data_path(2, anchor_paths=[instance]),
                instance.resolve(),
            )
            self.assertEqual(
                cleanup_vortex_instance_user_data_path(3, anchor_paths=[instance]),
                (instance.parent / "Instance3").resolve(),
            )

    def test_instance_selection_uses_selected_vortex_executable_location(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Custom Vortex Install"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"test executable")
            selected = cleanup_vortex_instance_user_data_path(7, vortex_executable=executable)
            self.assertEqual(selected, (outer / "Vortex Data" / "Instance7").resolve())
            self.assertFalse((outer / "Vortex Data").exists())

    def test_instance_selection_preserves_container_when_anchor_is_data_folder_or_app_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            app_root = outer / "Vortex"
            data_container = outer / "Vortex Data"
            data_container.mkdir(parents=True)
            self.assertEqual(
                cleanup_vortex_instance_user_data_path(5, anchor_paths=[data_container]),
                (data_container / "Instance5").resolve(),
            )
            self.assertEqual(
                cleanup_vortex_instance_user_data_path(6, anchor_paths=[app_root]),
                (data_container / "Instance6").resolve(),
            )

    def test_arbitrary_paths_are_not_misidentified_as_instance_one(self):
        with tempfile.TemporaryDirectory() as temporary:
            self.assertIsNone(infer_cleanup_vortex_instance_number(Path(temporary) / "Some Vortex Folder"))
            self.assertIsNone(infer_cleanup_vortex_instance_number(None))

    def test_instance_numbers_outside_one_to_ten_are_rejected(self):
        for number in (0, 11, -1):
            with self.subTest(number=number):
                with self.assertRaises(ValueError):
                    cleanup_vortex_instance_user_data_path(number)


if __name__ == "__main__":
    unittest.main()
