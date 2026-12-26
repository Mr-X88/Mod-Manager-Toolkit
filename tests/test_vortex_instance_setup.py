# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge import vortex_instance
from mo2_vortex_bridge.vortex_instance import (
    MANIFEST_NAME,
    SHORTCUT_NAME,
    find_vortex_instance_shortcut,
    prepare_vortex_instance,
    vortex_instance_requires_first_launch,
)


class VortexInstanceSetupTests(unittest.TestCase):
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
                setup = prepare_vortex_instance(outer, instance_number=2, game_id="skyrimse")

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
            self.assertTrue(vortex_instance_requires_first_launch(setup.user_data_root))

    def test_direct_vortex_executable_layout_places_data_folder_next_to_install_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            install_root = Path(temporary) / "Vortex"
            executable = install_root / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")

            with patch.object(vortex_instance, "_create_windows_shortcut", side_effect=self._fake_shortcut):
                setup = prepare_vortex_instance(install_root, instance_number=2, game_id="skyrimse")

            self.assertEqual(setup.data_container, Path(temporary) / "Vortex Data")
            self.assertEqual(setup.user_data_root, Path(temporary) / "Vortex Data" / "Instance2")

    def test_reopening_instance2_uses_manifest_and_same_executable(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")

            with patch.object(vortex_instance, "_create_windows_shortcut", side_effect=self._fake_shortcut):
                first = prepare_vortex_instance(outer, instance_number=2, game_id="skyrimse")
                reopened = prepare_vortex_instance(first.user_data_root, instance_number=2, game_id="skyrimse")

            self.assertEqual(reopened.executable, executable.resolve())
            self.assertEqual(reopened.user_data_root, first.user_data_root)
            self.assertEqual(reopened.shortcut_path, first.shortcut_path)
            self.assertFalse(reopened.created_user_data_root)

    def test_unrelated_existing_instance2_contents_are_not_adopted_or_overwritten(self):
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
                    prepare_vortex_instance(outer, instance_number=2, game_id="skyrimse")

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
                    prepare_vortex_instance(outer, instance_number=2, game_id="skyrimse")

            self.assertEqual(sentinel.read_text(encoding="utf-8"), "leave untouched")
            self.assertFalse((outer / "Vortex Data" / MANIFEST_NAME).exists())

    def test_first_launch_gate_clears_after_vortex_creates_state_database(self):
        with tempfile.TemporaryDirectory() as temporary:
            outer = Path(temporary) / "Vortex"
            executable = outer / "Vortex" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fake exe")
            with patch.object(vortex_instance, "_create_windows_shortcut", side_effect=self._fake_shortcut):
                setup = prepare_vortex_instance(outer, instance_number=2, game_id="skyrimse")
            self.assertTrue(vortex_instance_requires_first_launch(setup.user_data_root))
            (setup.user_data_root / "state.v2").write_bytes(b"created-by-vortex")
            self.assertFalse(vortex_instance_requires_first_launch(setup.user_data_root))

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

    def test_non_vortex_folder_is_not_reinterpreted_as_installation(self):
        with tempfile.TemporaryDirectory() as temporary:
            unrelated = Path(temporary) / "Mods"
            unrelated.mkdir()
            self.assertIsNone(prepare_vortex_instance(unrelated, game_id="skyrimse"))

    def test_shortcut_receives_target_user_data_and_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            executable = root / "Vortex.exe"
            user_data = root / "Vortex Data" / "Instance2"
            shortcut = root / "Vortex Data" / SHORTCUT_NAME
            with patch.object(vortex_instance.windows_native, "create_shortcut",
                              side_effect=lambda path, *_a, **_k: path.write_bytes(b"lnk")) as create:
                vortex_instance._create_windows_shortcut(shortcut, executable, user_data, platform_name="nt")
            create.assert_called_once_with(
                shortcut, executable, arguments=f'--user-data "{user_data}"',
                working_directory=root, description="Vortex isolated user-data instance: Instance2",
            )

    def test_failed_shortcut_names_the_file_and_the_windows_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for side_effect in (OSError("denied"), None):  # error, or nothing written
                with self.subTest(side_effect=side_effect), \
                        patch.object(vortex_instance.windows_native, "create_shortcut", side_effect=side_effect), \
                        self.assertRaisesRegex(OSError, "could not create the shortcut.*a\\.lnk"):
                    vortex_instance._create_windows_shortcut(
                        root / "a.lnk", root / "Vortex.exe", root / "Instance2", platform_name="nt",
                    )

    def _find(self, root, links, expected):
        """``links`` maps a file name to (target, arguments) or to an exception."""
        for name in links:
            (root / name).write_bytes(b"lnk")

        def read(path):
            if isinstance(links[path.name], Exception):
                raise links[path.name]
            return links[path.name]

        with patch.object(vortex_instance.windows_native, "read_shortcut", side_effect=read):
            return find_vortex_instance_shortcut([root / "missing", root], expected, platform_name="nt")

    def test_find_vortex_instance_shortcut_skips_unreadable_and_foreign_links(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            executable, expected = str(root / "Vortex.exe"), root / "Instance2"
            matching = (executable, f'--user-data "{expected}"')
            links = {
                "a broken.lnk": OSError("damaged"),
                "b empty.lnk": ("", ""),
                "c other instance.lnk": (executable, f'--user-data "{root / "Instance1"}"'),
                "d other program.lnk": (str(root / "Other.exe"), matching[1]),
            }
            self.assertIsNone(self._find(root, links, expected))
            found = self._find(root, {**links, "e right.lnk": matching}, expected)
            self.assertEqual(found, (root / "e right.lnk").resolve())


if __name__ == "__main__":
    unittest.main()
