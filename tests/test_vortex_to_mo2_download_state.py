# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import configparser
import hashlib
import logging
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.bundle import create_bundle
from mo2_vortex_bridge.transfer import (
    _archives_of_other_games,
    _repair_vortex_to_mo2_archive_state, import_bundle_to_mo2_profile,
)
from mo2_vortex_bridge.companion import _manifest_base, _read_ini


LOGGER = logging.getLogger("test.vortex-to-mo2-download-state")
LOGGER.addHandler(logging.NullHandler())


class VortexToMo2DownloadStateTests(unittest.TestCase):
    def _fixture(self, root: Path, *, archive_name: str = "ExampleMod-123-1.0.7z"):
        instance = root / "MO2"
        downloads = instance / "downloads"
        mod_dir = instance / "mods" / "Example Mod"
        downloads.mkdir(parents=True)
        mod_dir.mkdir(parents=True)
        (instance / "profiles").mkdir()
        (instance / "ModOrganizer.ini").write_text(
            "[Settings]\ndownload_directory=downloads\n", encoding="utf-8"
        )
        (mod_dir / "meta.ini").write_text(
            "[General]\nmodid=123\ninstallationFile=OldName.7z\n"
            "[Bridge Metadata]\narchiveName=ExampleMod-123-1.0.7z\n",
            encoding="utf-8",
        )
        matched = [{
            "modRef": "vortex-mod-1",
            "targetName": "Example Mod",
            "sourceName": "Example Mod",
        }]
        mods_by_id = {
            "vortex-mod-1": {
                "id": "vortex-mod-1",
                "name": "Example Mod",
                "archive": {"fileName": archive_name, "format": "7z"},
            }
        }
        return instance, downloads, mod_dir, matched, mods_by_id

    def test_vortex_to_mo2_importer_runs_archive_status_and_link_readback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            instance = root / "MO2"
            downloads = instance / "downloads"
            mod_dir = instance / "mods" / "Example Mod"
            downloads.mkdir(parents=True)
            mod_dir.mkdir(parents=True)
            (instance / "profiles").mkdir()
            (instance / "ModOrganizer.ini").write_text(
                "[Settings]\ndownload_directory=downloads\n", encoding="utf-8"
            )
            (mod_dir / "meta.ini").write_text("[General]\nversion=1.0\n", encoding="utf-8")

            manifest = _manifest_base(
                "skyrimspecialedition", "Skyrim Special Edition", "vortex",
                "Vortex Source", "archive state integration test",
            )
            manifest["mods"] = [{
                "id": "vortex-ref",
                "name": "Example Mod",
                "version": "1.0",
                "archive": {"fileName": "ExampleMod-123-1.0.7z", "format": "7z"},
                "identifiers": {"nexusModId": 123, "nexusFileId": 456, "other": {}},
                "source": {"kind": "nexus", "name": "Nexus"},
                "extensions": {"vortex": {"modAttributes": {"customFileName": "Example Mod"}}},
            }]
            manifest["profiles"] = [{
                "id": "vortex-profile",
                "name": "Vortex Source",
                "manager": "vortex",
                "mods": [{"modRef": "vortex-ref", "enabled": True, "priority": 0}],
                "settings": {"pluginsTxt": "*Example.esp\n", "pluginOrder": ["Example.esp"]},
            }]
            bundle = root / "vortex-source.mvtb"
            create_bundle(bundle, manifest, logger=LOGGER)

            source_dir = root / "Vortex Downloads"
            source_dir.mkdir()
            source_archive = source_dir / "ExampleMod-123-1.0.7z"
            source_archive.write_bytes(b"complete archive from Vortex")

            result = import_bundle_to_mo2_profile(
                bundle, instance, "Imported Vortex Profile", LOGGER,
                matching_rows=[["name", "version"]],
                include_mod_files=False,
                auto_root_injector=False,
                source_archive_paths={source_archive.name: source_archive},
            )

            imported_meta = _read_ini(mod_dir / "meta.ini")
            linked_name = imported_meta.get("General", "installationfile")
            self.assertEqual(linked_name, source_archive.name)
            self.assertEqual((downloads / linked_name).read_bytes(), source_archive.read_bytes())
            sidecar = _read_ini(downloads / f"{linked_name}.meta")
            self.assertTrue(sidecar.getboolean("General", "installed"))
            self.assertFalse(sidecar.getboolean("General", "uninstalled"))
            self.assertEqual(result["mo2DownloadArchiveVerification"]["linkedModsVerified"], 1)
            self.assertEqual(result["mo2DownloadArchiveVerification"]["archiveContentVerifiedCount"], 1)
            self.assertEqual(result["status"], "created")

    def test_repairs_existing_download_sidecar_and_corrects_installation_file_link(self):
        with tempfile.TemporaryDirectory() as temp:
            instance, downloads, mod_dir, matched, mods_by_id = self._fixture(Path(temp))
            archive = downloads / "ExampleMod-123-1.0.7z"
            archive.write_bytes(b"complete archive")
            sidecar = archive.with_name(archive.name + ".meta")
            sidecar.write_text(
                "[General]\ninstalled=false\nuninstalled=true\npaused=true\ncustomField=keep\n",
                encoding="utf-8",
            )

            result = _repair_vortex_to_mo2_archive_state(
                matched, mods_by_id, instance, None, archive_selected=True, logger=LOGGER,
            )

            mod_ini = _read_ini(mod_dir / "meta.ini")
            sidecar_ini = _read_ini(sidecar)
            self.assertEqual(mod_ini.get("General", "installationfile"), archive.name)
            self.assertTrue(sidecar_ini.getboolean("General", "installed"))
            self.assertFalse(sidecar_ini.getboolean("General", "uninstalled"))
            self.assertFalse(sidecar_ini.getboolean("General", "paused"))
            self.assertEqual(sidecar_ini.get("General", "customfield"), "keep")
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["linkedModsVerified"], 1)
            self.assertEqual(result["linksRepaired"], 1)
            self.assertEqual(result["downloadSidecarsRepaired"], 1)

    def test_repairs_malformed_download_boolean_values(self):
        with tempfile.TemporaryDirectory() as temp:
            instance, downloads, mod_dir, matched, mods_by_id = self._fixture(Path(temp))
            archive = downloads / "ExampleMod-123-1.0.7z"
            archive.write_bytes(b"complete archive")
            sidecar = archive.with_name(archive.name + ".meta")
            sidecar.write_text(
                "[General]\ninstalled=maybe\nuninstalled=unknown\npaused=broken\n",
                encoding="utf-8",
            )

            result = _repair_vortex_to_mo2_archive_state(
                matched, mods_by_id, instance, None, archive_selected=True, logger=LOGGER,
            )

            repaired = _read_ini(sidecar)
            self.assertTrue(repaired.getboolean("General", "installed"))
            self.assertFalse(repaired.getboolean("General", "uninstalled"))
            self.assertFalse(repaired.getboolean("General", "paused"))
            self.assertEqual(result["linkedModsVerified"], 1)
            self.assertEqual(result["status"], "completed")

    def test_copies_available_vortex_archive_and_creates_installed_sidecar(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            instance, downloads, mod_dir, matched, mods_by_id = self._fixture(root)
            source_dir = root / "Vortex Downloads"
            source_dir.mkdir()
            source_archive = source_dir / "ExampleMod-123-1.0.7z"
            source_archive.write_bytes(b"archive bytes from Vortex")

            result = _repair_vortex_to_mo2_archive_state(
                matched, mods_by_id, instance,
                {source_archive.name: source_archive},
                archive_selected=True, logger=LOGGER,
            )

            target_archive = downloads / source_archive.name
            self.assertTrue(target_archive.is_file())
            self.assertEqual(target_archive.read_bytes(), source_archive.read_bytes())
            sidecar = _read_ini(target_archive.with_name(target_archive.name + ".meta"))
            self.assertTrue(sidecar.getboolean("General", "installed"))
            self.assertFalse(sidecar.getboolean("General", "uninstalled"))
            self.assertEqual(result["archivesCopied"], 1)
            self.assertEqual(result["downloadSidecarsCreated"], 1)
            self.assertEqual(result["linkedModsVerified"], 1)
            self.assertEqual(result["status"], "completed")

    def test_preserves_same_named_but_different_mo2_archive_and_links_verified_vortex_copy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            instance, downloads, mod_dir, matched, mods_by_id = self._fixture(root)
            original_archive = downloads / "ExampleMod-123-1.0.7z"
            original_archive.write_bytes(b"different existing MO2 archive")
            source_dir = root / "Vortex Downloads"
            source_dir.mkdir()
            source_archive = source_dir / original_archive.name
            source_archive.write_bytes(b"the exact Vortex archive bytes")

            result = _repair_vortex_to_mo2_archive_state(
                matched, mods_by_id, instance, {source_archive.name: source_archive},
                archive_selected=True, logger=LOGGER,
            )

            self.assertEqual(original_archive.read_bytes(), b"different existing MO2 archive")
            item = result["items"][0]
            linked_name = _read_ini(mod_dir / "meta.ini").get("General", "installationfile")
            self.assertIn(".mvtb-", linked_name)
            linked_archive = downloads / linked_name
            self.assertEqual(linked_archive.read_bytes(), source_archive.read_bytes())
            linked_meta = _read_ini(linked_archive.with_name(linked_archive.name + ".meta"))
            self.assertTrue(linked_meta.getboolean("General", "installed"))
            self.assertTrue(item["filenameCollisionAvoided"])
            self.assertTrue(item["archiveContentVerified"])
            self.assertEqual(result["linkedModsVerified"], 1)
            self.assertEqual(result["status"], "completed")

    def test_does_not_leave_dangling_installation_file_when_archive_is_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            instance, downloads, mod_dir, matched, mods_by_id = self._fixture(Path(temp))

            result = _repair_vortex_to_mo2_archive_state(
                matched, mods_by_id, instance, None,
                archive_selected=True, logger=LOGGER,
            )

            mod_ini = _read_ini(mod_dir / "meta.ini")
            self.assertEqual(mod_ini.get("General", "installationfile", fallback=""), "")
            self.assertEqual(
                mod_ini.get("Bridge Metadata", "archivename"),
                "ExampleMod-123-1.0.7z",
            )
            self.assertEqual(result["status"], "completed_with_warnings")
            self.assertEqual(result["unresolved"][0]["status"], "archive_not_found")
            self.assertFalse((downloads / "ExampleMod-123-1.0.7z.meta").exists())

    def test_ambiguous_vortex_source_archive_filename_is_not_guessed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            instance, downloads, mod_dir, matched, mods_by_id = self._fixture(root)
            archive = downloads / "ExampleMod-123-1.0.7z"
            archive.write_bytes(b"existing MO2 archive")
            source_dir = root / "Vortex Downloads"
            source_dir.mkdir()
            source_archive = source_dir / archive.name
            source_archive.write_bytes(b"one of multiple Vortex archives")
            original_meta = (mod_dir / "meta.ini").read_bytes()

            result = _repair_vortex_to_mo2_archive_state(
                matched, mods_by_id, instance, {source_archive.name: source_archive},
                archive_selected=True, logger=LOGGER,
                source_archive_conflicts={source_archive.name.casefold()},
            )

            self.assertEqual((mod_dir / "meta.ini").read_bytes(), original_meta)
            self.assertFalse(archive.with_name(archive.name + ".meta").exists())
            self.assertEqual(result["unresolved"][0]["status"], "ambiguous_source_archive")
            self.assertEqual(result["linkedModsVerified"], 0)
            self.assertEqual(result["status"], "completed_with_warnings")

    def test_missing_archive_of_an_installed_mod_is_a_note_and_no_warning(self):
        with tempfile.TemporaryDirectory() as temp:
            instance, _downloads, _mod_dir, matched, mods_by_id = self._fixture(Path(temp))
            with self.assertLogs(LOGGER, logging.INFO) as logs:
                result = _repair_vortex_to_mo2_archive_state(
                    matched, mods_by_id, instance, None, archive_selected=True, logger=LOGGER)
            self.assertEqual(result["unresolved"][0]["status"], "archive_not_found")
            self.assertFalse([record for record in logs.records if record.levelno >= logging.WARNING])
            self.assertEqual([record.mvtb_user_note[1:] for record in logs.records if hasattr(record, "mvtb_user_note")],
                             [({"manager": "MO2"}, ["Example Mod"])])

    def test_archive_in_the_download_folder_of_another_game_is_used(self):
        with tempfile.TemporaryDirectory() as temp:
            downloads, other = Path(temp) / "skyrimse", Path(temp) / "skyrim"
            downloads.mkdir()
            other.mkdir()
            archive = other / "Old-5-1.rar"
            archive.write_bytes(b"old game archive")
            source = {"modId": 5, "fileId": 7, "md5": hashlib.md5(b"old game archive").hexdigest().upper()}
            manifest = {
                "mods": [{"id": "a", "archive": {"fileName": archive.name},
                          "identifiers": {"nexusModId": 5, "nexusFileId": 7}}],
                "extensions": {"vortexCollection": {"nativeCollection": {"mods": [
                    {"domainName": "skyrim", "source": source}]}}},
            }
            self.assertEqual(_archives_of_other_games(manifest, downloads, LOGGER), {archive.name: archive})
            source["md5"] = "0" * 32  # another file with the same name
            self.assertEqual(_archives_of_other_games(manifest, downloads, LOGGER), {})

    def test_vortex_finds_the_archive_in_the_folder_of_the_game_of_its_row(self):
        from mo2_vortex_bridge.vortex_direct import _find_vortex_download_archive, _resolve_existing_vortex_download_file
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            archive = root / "skyrim" / "Old-5-1.rar"
            archive.parent.mkdir()
            (root / "skyrimse").mkdir()
            archive.write_bytes(b"old game archive")
            row = {"localPath": archive.name, "game": ["skyrim", "skyrimse"]}
            self.assertEqual(_resolve_existing_vortex_download_file(row, root, "skyrimse"), archive)
            for folder in (root, root / "skyrimse"):
                self.assertEqual(_find_vortex_download_archive(folder, {}, row, "skyrimse")[0], archive)

    def test_archive_is_found_after_mmt_marked_it_as_installed(self):
        from mo2_vortex_bridge.mo2_archive_installer import find_mo2_download_archive
        with tempfile.TemporaryDirectory() as temp:
            instance, downloads, _mod_dir, matched, mods_by_id = self._fixture(Path(temp))
            archive = downloads / "ExampleMod-123-1.0.7z"
            archive.write_bytes(b"archive")
            _repair_vortex_to_mo2_archive_state(
                matched, mods_by_id, instance, None, archive_selected=True, logger=LOGGER)
            sidecar = archive.with_name(archive.name + ".meta")
            self.assertTrue(sidecar.is_file())
            record = {"archive": {"fileName": archive.name}, "identifiers": {"nexusModId": 123, "nexusFileId": 7}}
            self.assertEqual(find_mo2_download_archive(downloads, record), archive.resolve())
            for ids, found in (("modID=123\nfileID=7", True), ("modID=0\nfileID=0", True), ("modID=123", True),
                               ("modID=999\nfileID=7", False), ("modID=123\nfileID=8", False)):
                sidecar.write_text(f"[General]\n{ids}\ninstalled=true\n", encoding="utf-8")
                self.assertEqual(find_mo2_download_archive(downloads, record) is not None, found, ids)

    def test_archive_selection_off_does_not_touch_mod_or_download_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            instance, downloads, mod_dir, matched, mods_by_id = self._fixture(Path(temp))
            archive = downloads / "ExampleMod-123-1.0.7z"
            archive.write_bytes(b"existing archive")
            original_meta = (mod_dir / "meta.ini").read_bytes()

            result = _repair_vortex_to_mo2_archive_state(
                matched, mods_by_id, instance, None,
                archive_selected=False, logger=LOGGER,
            )

            self.assertEqual((mod_dir / "meta.ini").read_bytes(), original_meta)
            self.assertFalse(archive.with_name(archive.name + ".meta").exists())
            self.assertEqual(result["status"], "skipped")

    def test_unfinished_marker_prevents_false_installed_verification(self):
        with tempfile.TemporaryDirectory() as temp:
            instance, downloads, mod_dir, matched, mods_by_id = self._fixture(Path(temp))
            archive = downloads / "ExampleMod-123-1.0.7z"
            archive.write_bytes(b"archive")
            unfinished = archive.with_name(archive.name + ".unfinished")
            unfinished.write_text("partial-download-marker", encoding="utf-8")
            sidecar = archive.with_name(archive.name + ".meta")
            sidecar.write_text("[General]\ninstalled=false\nuninstalled=true\n", encoding="utf-8")

            result = _repair_vortex_to_mo2_archive_state(
                matched, mods_by_id, instance, None,
                archive_selected=True, logger=LOGGER,
            )

            sidecar_ini = _read_ini(sidecar)
            self.assertFalse(sidecar_ini.getboolean("General", "installed"))
            self.assertTrue(sidecar_ini.getboolean("General", "uninstalled"))
            self.assertTrue(unfinished.exists())
            self.assertEqual(result["status"], "completed_with_warnings")
            self.assertEqual(result["unresolved"][0]["status"], "unfinished_marker_prevents_installed")

    def test_existing_unfinished_marker_is_removed_only_after_source_archive_matches(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            instance, downloads, mod_dir, matched, mods_by_id = self._fixture(root)
            archive = downloads / "ExampleMod-123-1.0.7z"
            archive.write_bytes(b"full completed archive")
            unfinished = archive.with_name(archive.name + ".unfinished")
            unfinished.write_text("stale marker", encoding="utf-8")
            source_dir = root / "Vortex Downloads"
            source_dir.mkdir()
            source_archive = source_dir / archive.name
            source_archive.write_bytes(archive.read_bytes())

            result = _repair_vortex_to_mo2_archive_state(
                matched, mods_by_id, instance, {source_archive.name: source_archive},
                archive_selected=True, logger=LOGGER,
            )

            self.assertFalse(unfinished.exists())
            sidecar = _read_ini(archive.with_name(archive.name + ".meta"))
            self.assertTrue(sidecar.getboolean("General", "installed"))
            self.assertFalse(sidecar.getboolean("General", "uninstalled"))
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["linkedModsVerified"], 1)
            self.assertTrue(result["backups"])


if __name__ == "__main__":
    unittest.main()
