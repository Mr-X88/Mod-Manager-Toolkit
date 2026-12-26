# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import logging
import tempfile
import unittest
import zipfile
from pathlib import Path

from mo2_vortex_bridge.bundle import BundleError, create_bundle, inspect_bundle, is_mvtb_json_container, read_bundle_contents
from mo2_vortex_bridge.companion import _manifest_base
from mo2_vortex_bridge.collection_transfer import (
    convert_vortex_collection_json_to_bundle, collection_mod_archive_for_bundle,
)
from mo2_vortex_bridge.collection_gui import (
    _default_collection_export_path, _target_vortex_game_options,
    _target_vortex_profile_options,
)

LOGGER = logging.getLogger("test.collection.text-format")
LOGGER.addHandler(logging.NullHandler())


class CollectionTextFormatTests(unittest.TestCase):
    def _manifest(self):
        manifest = _manifest_base(
            "skyrimspecialedition", "Skyrim Special Edition", "vortex",
            "Readable Collection", "Text container test",
        )
        manifest["mods"] = [{
            "id": "mod-1", "name": "Example Mod", "archive": None,
            "identifiers": {"nexusModId": 123, "nexusFileId": 456, "other": {}},
            "source": {"kind": "nexus"}, "dependencies": [],
        }]
        manifest["profiles"] = [{
            "id": "profile-1", "name": "Readable Collection", "manager": "vortex",
            "gameDomain": "skyrimspecialedition",
            "mods": [{"modRef": "mod-1", "enabled": True, "priority": 0}],
            "settings": {},
        }]
        return manifest

    def test_text_mvtb_is_plain_utf8_json_and_round_trips_text_and_binary_members(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "Collection_20261210_202530.mvtb"
            readme = "Vortex Collection\nÜberblick\n".encode("utf-8")
            binary = bytes((0, 1, 255))
            create_bundle(path, self._manifest(), {
                "notes/readme.txt": readme,
                "payload/binary.bin": binary,
            }, LOGGER, text_format=True)
            raw = path.read_text(encoding="utf-8")
            self.assertIn('"containerFormat": "mvtb-json"', raw)
            self.assertIn('"name": "Readable Collection"', raw)
            self.assertIn('"encoding": "utf-8"', raw)
            self.assertEqual(inspect_bundle(path, LOGGER)["container"], "json")
            manifest, members = read_bundle_contents(path)
            self.assertEqual(manifest["mods"][0]["name"], "Example Mod")
            self.assertEqual(members["notes/readme.txt"], readme)
            self.assertEqual(members["payload/binary.bin"], binary)


    def test_profile_data_json_uses_readable_mvtb_envelope_and_is_detected_by_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "Profile_Data.json"
            create_bundle(path, self._manifest(), logger=LOGGER)
            self.assertTrue(is_mvtb_json_container(path))
            self.assertEqual(inspect_bundle(path, LOGGER)["container"], "json")
            decoded = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(decoded["containerFormat"], "mvtb-json")
            self.assertEqual(decoded["manifest"]["interchangeSchema"]["profiles"][0]["name"], "Readable Collection")
            manifest, _members = read_bundle_contents(path)
            self.assertEqual(manifest["mods"][0]["identifiers"]["nexusFileId"], 456)

    def test_native_vortex_collection_json_is_not_mistaken_for_profile_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "collection.json"
            path.write_text(json.dumps({"info": {"name": "Native"}, "mods": []}), encoding="utf-8")
            self.assertFalse(is_mvtb_json_container(path))

    def test_profile_data_json_refuses_zip_container_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "Profile_Data.json"
            with self.assertRaises(BundleError):
                create_bundle(path, self._manifest(), logger=LOGGER, text_format=False)

    def test_profile_transfer_zip_mvtb_container_remains_readable(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "legacy.mvtb"
            create_bundle(path, self._manifest(), logger=LOGGER)
            self.assertEqual(inspect_bundle(path, LOGGER)["container"], "zip")
            manifest, members = read_bundle_contents(path)
            self.assertEqual(manifest["mods"][0]["id"], "mod-1")
            self.assertEqual(members, {})


    def test_missing_default_export_path_does_not_try_to_parse_nonexistent_bundle(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "Collections"
            directory.mkdir()
            path = _default_collection_export_path(directory)
            self.assertEqual(path.suffix, ".json")
            self.assertFalse(path.exists())
            self.assertEqual(
                collection_mod_archive_for_bundle(path),
                path.with_name(f"{path.stem}.mods.zip"),
            )

    def test_native_vortex_collection_json_converts_to_profile_data_json(self):
        native = {
            "info": {"name": "Native Test", "domainName": "skyrimspecialedition", "author": "Curator"},
            "mods": [
                {"name": "Required Mod", "version": "1.2", "optional": False,
                 "domainName": "skyrimspecialedition",
                 "source": {"type": "nexus", "modId": 12, "fileId": 34,
                            "logicalFilename": "required-mod-12-34.7z"}, "phase": 1},
                {"name": "Optional Mod", "version": "2.0", "optional": True,
                 "domainName": "skyrimspecialedition",
                 "source": {"type": "nexus", "modId": 56, "fileId": 78,
                            "logicalFilename": "optional-mod-56-78.7z"}, "phase": 3},
            ],
            "modRules": [{"type": "before", "source": {"modId": 12}, "reference": {"modId": 56}}],
            "plugins": ["Example.esp"],
        }
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "collection.json"
            output = Path(temporary) / "native.mvtb"
            source.write_text(json.dumps(native), encoding="utf-8")
            convert_vortex_collection_json_to_bundle(source, output, LOGGER)
            manifest, _members = read_bundle_contents(output)
            self.assertEqual(len(manifest["mods"]), 2)
            self.assertEqual(manifest["mods"][0]["identifiers"]["nexusModId"], 12)
            ext = manifest["extensions"]["vortexCollection"]
            self.assertEqual(ext["nativeModRules"], native["modRules"])
            self.assertEqual(ext["nativeCollection"]["plugins"], ["Example.esp"])
            entries = manifest["profiles"][0]["mods"]
            self.assertTrue(entries[0]["enabled"])
            self.assertFalse(entries[1]["enabled"])

    def test_target_vortex_game_choices_include_mods_profiles_and_collections(self):
        state = {
            "persistent": {
                "mods": {
                    "skyrimse": {},
                    "fallout4": {},
                    "oblivion": {"vortex_collection_test": {
                        "id": "vortex_collection_test", "type": "collection",
                        "attributes": {"name": "Oblivion Collection"},
                    }},
                },
                "profiles": {
                    "profile-1": {"name": "Main", "gameId": "skyrimspecialedition"},
                },
            },
            "settings": {"gameMode": {"discovered": {
                "skyrimse": {"name": "Skyrim Special Edition"},
            }}},
        }
        choices = _target_vortex_game_options(state)
        self.assertEqual(
            set(choices.values()),
            {"skyrimse", "fallout4", "oblivion", "skyrimspecialedition"},
        )
        self.assertIn("Skyrim Special Edition [skyrimse]", choices)

    def test_target_vortex_game_choices_preserve_preferred_game_for_empty_database(self):
        choices = _target_vortex_game_options({"persistent": {"mods": {}, "profiles": {}}}, "skyrimse")
        self.assertEqual(list(choices.values()), ["skyrimse"])

    def test_target_vortex_game_choices_do_not_duplicate_formatted_preferred_game(self):
        state = {
            "persistent": {"mods": {"skyrimse": {}}, "profiles": {}},
            "settings": {"gameMode": {"discovered": {
                "skyrimse": {"name": "skyrimse [skyrimse]"},
            }}},
        }
        choices = _target_vortex_game_options(state, "skyrimse [skyrimse]")
        self.assertEqual(choices, {"skyrimse [skyrimse]": "skyrimse"})

    def test_target_vortex_game_choices_unwrap_nested_formatted_game_id(self):
        state = {"persistent": {"mods": {"skyrimse": {}}, "profiles": {}}}
        preferred = "skyrimse [skyrimse] [skyrimse [skyrimse]]"
        choices = _target_vortex_game_options(state, preferred)
        self.assertEqual(choices, {"skyrimse [skyrimse]": "skyrimse"})

    def test_target_vortex_profile_options_follow_selected_game(self):
        state = {"persistent": {"profiles": {
            "profile-a": {"name": "Skyrim Profile", "gameId": "skyrimse"},
            "profile-b": {"name": "Fallout Profile", "gameId": "fallout4"},
        }}}
        options, selected = _target_vortex_profile_options(state, "fallout4")
        self.assertEqual(list(options.values()), ["profile-b"])
        self.assertEqual(options[selected], "profile-b")

    def test_profile_data_json_file_is_recognized_as_an_importable_mvtb_container(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "Profile_Data.json"
            create_bundle(path, self._manifest(), {
                "notes/readme.txt": "Readable Profile Data JSON\n".encode("utf-8"),
            }, LOGGER)
            self.assertTrue(is_mvtb_json_container(path))
            self.assertEqual(inspect_bundle(path, LOGGER)["modCount"], 1)
            manifest, members = read_bundle_contents(path)
            self.assertIn("Readable Collection", manifest["package"]["name"])
            self.assertIn("notes/readme.txt", members)
            self.assertEqual(collection_mod_archive_for_bundle(path).name, "Profile_Data.mods.zip")

    def test_native_vortex_collection_zip_archive_is_supported(self):
        native = {
            "info": {"name": "ZIP Test", "domainName": "skyrimspecialedition"},
            "mods": [{"name": "Only Mod", "version": "1", "optional": False,
                      "source": {"type": "nexus", "modId": 1, "fileId": 2}}],
        }
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "native.zip"
            output = Path(temporary) / "native.mvtb"
            with zipfile.ZipFile(source, "w") as archive:
                archive.writestr("nested/collection.json", json.dumps(native))
            convert_vortex_collection_json_to_bundle(source, output, LOGGER)
            self.assertEqual(inspect_bundle(output, LOGGER)["modCount"], 1)


if __name__ == "__main__":
    unittest.main()
