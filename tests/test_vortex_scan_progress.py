# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import io
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mo2_vortex_bridge.bundle import create_bundle
from mo2_vortex_bridge.companion import _manifest_base, export_mo2, _read_ini as _read_ini_for_test, _read_manifest_and_members
from mo2_vortex_bridge.transfer import export_mo2_bundle, import_bundle_to_mo2_profile
from mo2_vortex_bridge.vortex_files import (
    VortexStateFile, summarize_vortex_state, vortex_state_to_export,
)
from datetime import datetime, timezone


class VortexScanProgressTests(unittest.TestCase):
    def test_mo2_to_mo2_between_instances_uses_export_matching_and_target_import(self):
        """Different MO2 instances use the same filtered mapping flow; no profile clone or source-path assumptions."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source_instance = root / "Source MO2 Instance"
            target_instance = root / "Target MO2 Instance"
            source_mods = source_instance / "mods"
            source_profile = source_instance / "profiles" / "Source Profile"
            target_mods = target_instance / "mods"
            (source_mods / "Active Match Mod").mkdir(parents=True)
            (source_mods / "Disabled Source Mod").mkdir()
            (source_mods / "New Active Source Mod").mkdir()
            source_profile.mkdir(parents=True)
            target_mods.mkdir(parents=True)
            (target_instance / "profiles").mkdir()

            (source_mods / "Active Match Mod" / "meta.ini").write_text(
                "[General]\nname=Active Match Mod\nversion=1.0\n", encoding="utf-8",
            )
            (source_mods / "Active Match Mod" / "source-only.txt").write_text("source", encoding="utf-8")
            (source_mods / "Disabled Source Mod" / "meta.ini").write_text(
                "[General]\nname=Disabled Source Mod\nversion=0.1\n", encoding="utf-8",
            )
            (source_mods / "New Active Source Mod" / "meta.ini").write_text(
                "[General]\nname=New Active Source Mod\nversion=2.0\n", encoding="utf-8",
            )
            (source_mods / "New Active Source Mod" / "new-mod-file.txt").write_text(
                "copied from source instance", encoding="utf-8",
            )
            (source_profile / "modlist.txt").write_text(
                "+Active Match Mod\n-Disabled Source Mod\n+New Active Source Mod\n", encoding="utf-8",
            )
            (source_profile / "settings.ini").write_text("[General]\n", encoding="utf-8")

            matched_target = target_mods / "Active Match Mod"
            matched_target.mkdir()
            (matched_target / "meta.ini").write_text(
                "[General]\nname=Active Match Mod\nversion=1.0\n", encoding="utf-8",
            )
            (matched_target / "target-owned.txt").write_text("must stay", encoding="utf-8")
            bundle = root / "source-profile.mvtb"
            export_mo2_bundle(
                source_instance, "Source Profile", "skyrimspecialedition", bundle,
                logging.getLogger("test.mo2-to-mo2-cross-instance-export"),
                selection={
                    "mod_name": True, "archive": True, "identifiers": True, "version": True,
                    "categories": True, "mod_type": True, "source": True, "fomod": True,
                    "profile_membership": True, "mod_status": True, "mod_rules": True,
                    "dependencies": True, "plugin_order": False,
                    "save_games": False, "game_settings": False, "mod_files": True,
                },
                preserve_matching_identity=True,
            )

            result = import_bundle_to_mo2_profile(
                bundle, target_instance, "Imported Profile",
                logging.getLogger("test.mo2-to-mo2-cross-instance-import"),
                include_mod_files=True,
                source_mods_root=source_mods,
                auto_root_injector=False,
                matching_rows=[["name", "version"]],
            )

            self.assertEqual(result["matchedMods"], 2)
            self.assertEqual(result["unmatchedMods"], [])
            self.assertEqual(
                (matched_target / "target-owned.txt").read_text(encoding="utf-8"),
                "must stay",
            )
            copied_target = target_mods / "New Active Source Mod"
            self.assertEqual(
                (copied_target / "new-mod-file.txt").read_text(encoding="utf-8"),
                "copied from source instance",
            )
            imported_modlist = (target_instance / "profiles" / "Imported Profile" / "modlist.txt").read_text(
                encoding="utf-8",
            )
            self.assertIn("+Active Match Mod", imported_modlist)
            self.assertIn("+New Active Source Mod", imported_modlist)
            self.assertNotIn("Disabled Source Mod", imported_modlist)
            # MO2 stores the target modlist bottom-to-top. The source profile
            # pane order for active mods is New Active Source Mod (top), then
            # Active Match Mod (bottom); the file must therefore contain the
            # reverse sequence so MO2 reconstructs the same visible order.
            active_file_rows = [
                line for line in imported_modlist.splitlines()
                if line.startswith("+") and not line.startswith("+#")
            ]
            self.assertEqual(active_file_rows, [
                "+Active Match Mod",
                "+New Active Source Mod",
            ])
            self.assertEqual(
                [line[1:] for line in reversed(active_file_rows)],
                ["New Active Source Mod", "Active Match Mod"],
            )

    def test_vortex_game_summary_includes_discovered_display_name_and_domain(self):
        state = {
            "persistent": {"mods": {"skyrimse": {}}, "profiles": {}},
            "settings": {"gameMode": {
                "current": "skyrimse",
                "discovered": {"skyrimse": {
                    "name": "Skyrim Special Edition",
                    "domainName": "skyrimspecialedition",
                }},
            }},
        }
        snapshot = VortexStateFile(
            path=Path("state.json"), root=Path("."), kind="full-json-backup",
            modified_at=datetime.now(timezone.utc), age_seconds=0,
        )
        summary = summarize_vortex_state(state, snapshot)
        self.assertEqual(summary["games"][0]["id"], "skyrimse")
        self.assertEqual(summary["games"][0]["name"], "Skyrim Special Edition")
        self.assertEqual(summary["games"][0]["domainName"], "skyrimspecialedition")

    def test_mo2_scan_progress_counts_all_scanned_mod_folders(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            profile_dir = root / "profiles" / "Source"
            mods_dir.mkdir()
            profile_dir.mkdir(parents=True)
            for name, version in (("Active Mod", "1.0"), ("Disabled Mod", "2.0"), ("Unlisted Mod", "3.0")):
                folder = mods_dir / name
                folder.mkdir()
                (folder / "meta.ini").write_text(
                    f"[General]\nversion={version}\n", encoding="utf-8"
                )
            (profile_dir / "modlist.txt").write_text(
                "+Active Mod\n-Disabled Mod\n", encoding="utf-8"
            )
            updates = []

            export_mo2(
                mods_dir,
                profile_dir,
                "skyrimspecialedition",
                "Source",
                None,
                root / "mo2-scan.mvtb",
                logging.getLogger("test.mo2-scan-progress"),
                progress_callback=lambda current, total, label, unit: updates.append(
                    (current, total, label, unit)
                ),
            )

            # The FOMOD archive check follows as an operation of its own.
            scan = [item for item in updates if item[3] == "scan"]
            self.assertEqual(updates[:len(scan)], scan)
            self.assertEqual({item[3] for item in updates[len(scan):]}, {"fomod_archive_check"})
            self.assertEqual([item[0] for item in scan], [0, 1, 2, 3])
            self.assertTrue(all(item[1] == 3 for item in scan))

    def test_mo2_scan_strips_version_tag_from_name_but_keeps_physical_folder_and_archive(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            profile_dir = root / "profiles" / "Source"
            tagged_folder = mods_dir / "SkyUI [v6.12]"
            tagged_folder.mkdir(parents=True)
            profile_dir.mkdir(parents=True)
            (tagged_folder / "meta.ini").write_text(
                "[General]\nversion=6.12\ninstallationFile=SkyUI Archive [v6.12].7z\n",
                encoding="utf-8",
            )
            (profile_dir / "modlist.txt").write_text("+SkyUI [v6.12]\n", encoding="utf-8")
            bundle_path = root / "tagged-mo2.mvtb"
            export_mo2(
                mods_dir, profile_dir, "skyrimspecialedition", "Source", None,
                bundle_path, logging.getLogger("test.mo2-scan-version-tag"),
            )
            manifest, _members = _read_manifest_and_members(bundle_path, logging.getLogger("test.mo2-scan-version-tag-read"))
            record = manifest["mods"][0]
            self.assertEqual(record["name"], "SkyUI")
            self.assertEqual(record["extensions"]["mo2"]["sourceFolderName"], "SkyUI [v6.12]")
            self.assertEqual(record["archive"]["fileName"], "SkyUI Archive [v6.12].7z")

    def test_vortex_scan_strips_version_tag_from_name_but_preserves_archive_filename(self):
        state = {
            "persistent": {
                "mods": {"skyrimse": {
                    "tagged-key": {"attributes": {
                        "customFileName": "SkyUI [v6.12]", "modName": "SkyUI [v6.12]",
                        "version": "6.12", "fileName": "SkyUI Archive [v6.12].7z",
                    }},
                }},
                "profiles": {"profile-1": {
                    "name": "Test Profile", "gameId": "skyrimse",
                    "modState": {"tagged-key": {"enabled": True}},
                }},
            },
            "settings": {"gameMode": {"current": "skyrimse"},
                         "profiles": {"activeProfileId": "profile-1"}},
        }
        export_data = vortex_state_to_export(
            state, logging.getLogger("test.vortex-scan-version-tag"),
            "skyrimse", "profile-1", None, include_fomod=False,
        )
        record = export_data["mods"][0]
        self.assertEqual(record["name"], "SkyUI")
        self.assertEqual(record["vortexAttributes"]["customFileName"], "SkyUI")
        self.assertEqual(record["vortexAttributes"]["modName"], "SkyUI")
        self.assertEqual(record["archiveName"], "SkyUI Archive [v6.12].7z")

    def test_progress_counts_every_vortex_record_including_disabled_and_unknown(self):
        state = {
            "persistent": {
                "mods": {
                    "skyrimse": {
                        "active-key": {"attributes": {"customFileName": "Active Mod"}},
                        "disabled-key": {"attributes": {"modName": "Disabled Mod"}},
                        "unknown-key": {"attributes": {"name": "Unknown Mod"}},
                    }
                },
                "profiles": {
                    "profile-1": {
                        "name": "Test Profile",
                        "gameId": "skyrimse",
                        "modState": {
                            "active-key": {"enabled": True},
                            "disabled-key": {"enabled": False},
                        },
                    }
                },
            },
            "settings": {
                "gameMode": {"current": "skyrimse"},
                "profiles": {"activeProfileId": "profile-1"},
            },
        }
        updates = []

        export_data = vortex_state_to_export(
            state,
            logging.getLogger("test.vortex-scan-progress"),
            "skyrimse",
            "profile-1",
            None,
            include_fomod=False,
            progress_callback=lambda current, total, label, unit: updates.append(
                (current, total, label, unit)
            ),
        )

        # The enabled mod is also indexed for file conflicts, as its own phase.
        self.assertEqual([item[:2] for item in updates if item[3] == "file-conflicts"], [(1, 1)])
        updates = [item for item in updates if item[3] != "file-conflicts"]
        self.assertEqual([item[0] for item in updates], [0, 1, 2, 3])
        self.assertTrue(all(item[1] == 3 for item in updates))
        self.assertEqual(updates[0][3], "scan")
        self.assertIn("Active Mod", updates[1][2])
        self.assertIn("Disabled Mod", updates[2][2])
        self.assertIn("Unknown Mod", updates[3][2])
        self.assertEqual([mod["id"] for mod in export_data["mods"]], ["active-key"])

    def test_vortex_active_archive_paths_are_collected_during_the_same_active_scan(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            active_archive = root / "active.7z"
            disabled_archive = root / "disabled.7z"
            active_archive.write_bytes(b"active")
            disabled_archive.write_bytes(b"disabled")
            state = {
                "persistent": {
                    "mods": {"skyrimse": {
                        "active-key": {"archiveId": "active-download", "attributes": {"customFileName": "Active Mod"}},
                        "disabled-key": {"archiveId": "disabled-download", "attributes": {"customFileName": "Disabled Mod"}},
                    }},
                    "downloads": {"files": {
                        "active-download": {"localPath": str(active_archive), "archiveName": "canonical-active.7z"},
                        "disabled-download": {"localPath": str(disabled_archive)},
                    }},
                    "profiles": {"profile-1": {
                        "name": "Test Profile", "gameId": "skyrimse",
                        "modState": {
                            "active-key": {"enabled": True},
                            "disabled-key": {"enabled": False},
                        },
                    }},
                },
                "settings": {"gameMode": {"current": "skyrimse"},
                             "profiles": {"activeProfileId": "profile-1"}},
            }
            archive_paths = {}
            export_data = vortex_state_to_export(
                state, logging.getLogger("test.vortex-active-archive-scan"),
                "skyrimse", "profile-1", None, include_fomod=False,
                archive_paths_out=archive_paths,
            )
            self.assertEqual([item["id"] for item in export_data["mods"]], ["active-key"])
            active_record = export_data["mods"][0]
            # The physical localPath name and its exact byte size are captured
            # from the same file. The stale Vortex archiveName remains only a
            # lookup alias and must not be paired with active.7z's byte count.
            self.assertEqual(active_record["archiveName"], "active.7z")
            self.assertEqual(active_record["archiveSizeBytes"], len(b"active"))
            self.assertEqual(archive_paths, {
                "active.7z": active_archive.resolve(),
                "canonical-active.7z": active_archive.resolve(),
            })

    def test_vortex_active_archive_paths_resolve_basename_in_configured_game_download_folder(self):
        """A relative Vortex localPath must be resolved against settings.downloads.path."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            downloads_root = root / "Downloads"
            game_downloads = downloads_root / "skyrimse"
            game_downloads.mkdir(parents=True)
            archive_name = "Female NPCs Cleaned-Up-36490-3-1.1.1.rar"
            archive_path = game_downloads / archive_name
            archive_path.write_bytes(b"local Vortex download payload")

            state = {
                "persistent": {
                    "mods": {"skyrimse": {
                        "female-npcs-cleaned-up": {
                            "archiveId": "download-female-npcs",
                            "attributes": {"customFileName": "(Body) Female NPCs Cleaned-Up"},
                        },
                    }},
                    "downloads": {"files": {
                        "download-female-npcs": {
                            # Vortex snapshots can store only the basename here.
                            "localPath": archive_name,
                            "archiveName": archive_name,
                        },
                    }},
                    "profiles": {"profile-1": {
                        "name": "Test Profile", "gameId": "skyrimse",
                        "modState": {"female-npcs-cleaned-up": {"enabled": True}},
                    }},
                },
                "settings": {
                    "gameMode": {"current": "skyrimse"},
                    "profiles": {"activeProfileId": "profile-1"},
                    "downloads": {"path": str(downloads_root)},
                },
            }
            archive_paths = {}
            vortex_state_to_export(
                state, logging.getLogger("test.vortex-relative-archive-path"),
                "skyrimse", "profile-1", None,
                include_fomod=False, archive_paths_out=archive_paths,
            )

            self.assertEqual(archive_paths[archive_name], archive_path.resolve())

    def test_vortex_archive_path_index_reports_duplicate_names_with_different_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first_dir = root / "first"
            second_dir = root / "second"
            first_dir.mkdir()
            second_dir.mkdir()
            first_archive = first_dir / "shared-name.7z"
            second_archive = second_dir / "shared-name.7z"
            first_archive.write_bytes(b"first Vortex archive")
            second_archive.write_bytes(b"different Vortex archive")
            state = {
                "persistent": {
                    "mods": {"skyrimse": {
                        "active-one": {"archiveId": "download-one", "attributes": {"customFileName": "First Mod"}},
                        "active-two": {"archiveId": "download-two", "attributes": {"customFileName": "Second Mod"}},
                    }},
                    "downloads": {"files": {
                        "download-one": {"localPath": str(first_archive), "archiveName": "shared-name.7z"},
                        "download-two": {"localPath": str(second_archive), "archiveName": "shared-name.7z"},
                    }},
                    "profiles": {"profile-1": {
                        "name": "Test Profile", "gameId": "skyrimse",
                        "modState": {
                            "active-one": {"enabled": True},
                            "active-two": {"enabled": True},
                        },
                    }},
                },
                "settings": {"gameMode": {"current": "skyrimse"},
                             "profiles": {"activeProfileId": "profile-1"}},
            }
            archive_paths = {}
            conflicts = set()
            vortex_state_to_export(
                state, logging.getLogger("test.vortex-archive-path-collision"),
                "skyrimse", "profile-1", None, include_fomod=False,
                archive_paths_out=archive_paths, archive_path_conflicts_out=conflicts,
            )
            self.assertEqual(archive_paths["shared-name.7z"], first_archive.resolve())
            self.assertEqual(conflicts, {"shared-name.7z"})

    def test_vortex_to_mo2_newly_copied_folder_uses_transfer_provenance_without_second_match(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mo2_instance = root / "MO2"
            (mo2_instance / "mods").mkdir(parents=True)
            (mo2_instance / "profiles").mkdir()

            staging_root = root / "Vortex Staging"
            source_folder = staging_root / "BodySlide staged"
            source_folder.mkdir(parents=True)
            (source_folder / "CalienteTools.txt").write_text("source payload", encoding="utf-8")

            manifest = _manifest_base(
                "skyrimspecialedition", "Skyrim Special Edition", "vortex",
                "Vortex Source", "New folder provenance mapping test",
            )
            manifest["mods"] = [{
                "id": "new-vortex-mod",
                "name": "(Body) BodySlide and Outfit Studio",
                "version": "6.2.0",
                "archive": {"fileName": "BodySlide-201-6.2.0.7z", "format": "7z"},
                "identifiers": {"nexusModId": 201, "nexusFileId": 900001, "other": {}},
                "extensions": {"vortex": {"provenance": {
                    "sourceInstallationPath": "BodySlide staged",
                }}},
            }]
            manifest["profiles"] = [{
                "id": "vortex-profile", "name": "Vortex Source", "manager": "vortex",
                "mods": [{"modRef": "new-vortex-mod", "enabled": True, "priority": 0}],
                "settings": {},
            }]
            bundle_path = root / "vortex-source.mvtb"
            create_bundle(bundle_path, manifest, logger=logging.getLogger("test.new-copy-provenance.bundle"))

            result = import_bundle_to_mo2_profile(
                bundle_path,
                mo2_instance,
                "Imported Vortex Profile",
                logging.getLogger("test.vortex-to-mo2-new-copy-provenance"),
                include_mod_files=True,
                source_mods_root=staging_root,
                auto_root_injector=False,
                matching_rows=[["name", "version"], ["archive_filename"]],
            )

            destination = mo2_instance / "mods" / "(Body) BodySlide and Outfit Studio"
            self.assertTrue(destination.is_dir())
            self.assertEqual((destination / "CalienteTools.txt").read_text(encoding="utf-8"), "source payload")
            self.assertTrue((destination / "meta.ini").is_file())
            self.assertEqual(result["matchedMods"], 1)
            self.assertEqual(result["unmatchedMods"], [])

    def test_vortex_to_mo2_multiple_updated_versions_are_added_side_by_side_with_bracketed_versions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mo2_instance = root / "MO2"
            mods_dir = mo2_instance / "mods"
            mods_dir.mkdir(parents=True)
            (mo2_instance / "profiles").mkdir()

            old_folder = mods_dir / "(Body) BodySlide and Outfit Studio"
            old_folder.mkdir()
            (old_folder / "meta.ini").write_text(
                "[General]\nversion=6.1.0\ninstallationFile=BodySlide-6.1.0.7z\n",
                encoding="utf-8",
            )
            (old_folder / "old-version.txt").write_text("keep old release", encoding="utf-8")

            staging_root = root / "Vortex Staging"
            source_folder = staging_root / "BodySlide staged"
            source_folder.mkdir(parents=True)
            (source_folder / "new-version.txt").write_text("new release payload", encoding="utf-8")
            second_source_folder = staging_root / "BodySlide staged 6.3"
            second_source_folder.mkdir(parents=True)
            (second_source_folder / "new-version.txt").write_text("newer release payload", encoding="utf-8")

            manifest = _manifest_base(
                "skyrimspecialedition", "Skyrim Special Edition", "vortex",
                "Vortex Source", "Version metadata is separate from the MO2 folder name",
            )
            manifest["mods"] = [{
                "id": "bodyslide-vortex",
                "name": "(Body) BodySlide and Outfit Studio",
                "version": "6.2.0",
                "archive": {"fileName": "BodySlide-6.2.0.7z", "format": "7z"},
                "identifiers": {"nexusModId": 201, "nexusFileId": 900002, "other": {}},
                "extensions": {"vortex": {"provenance": {
                    "sourceInstallationPath": "BodySlide staged",
                }}},
            }, {
                "id": "bodyslide-vortex-6.3",
                "name": "(Body) BodySlide and Outfit Studio",
                "version": "6.3.0",
                "archive": {"fileName": "BodySlide-6.3.0.7z", "format": "7z"},
                "identifiers": {"nexusModId": 201, "nexusFileId": 900003, "other": {}},
                "extensions": {"vortex": {"provenance": {
                    "sourceInstallationPath": "BodySlide staged 6.3",
                }}},
            }]
            manifest["profiles"] = [{
                "id": "vortex-profile", "name": "Vortex Source", "manager": "vortex",
                "mods": [
                    {"modRef": "bodyslide-vortex", "enabled": True, "priority": 0},
                    {"modRef": "bodyslide-vortex-6.3", "enabled": True, "priority": 1},
                ],
                "settings": {},
            }]
            bundle_path = root / "vortex-source.mvtb"
            create_bundle(bundle_path, manifest, logger=logging.getLogger("test.version-folder-name.bundle"))

            comparison_stream = io.StringIO()
            comparison_logger = logging.getLogger("test.vortex-to-mo2-no-version-suffix-diagnostic")
            comparison_logger.setLevel(logging.INFO)
            comparison_logger.propagate = False
            comparison_handler = logging.StreamHandler(comparison_stream)
            comparison_logger.addHandler(comparison_handler)
            try:
                result = import_bundle_to_mo2_profile(
                    bundle_path, mo2_instance, "Imported Vortex Profile",
                    comparison_logger,
                    include_mod_files=True, source_mods_root=staging_root,
                    auto_root_injector=False, matching_rows=[["name", "version"], ["archive_filename"]],
                )
            finally:
                comparison_logger.removeHandler(comparison_handler)
                comparison_handler.close()

            comparison_log = comparison_stream.getvalue()
            new_folder = mods_dir / "(Body) BodySlide and Outfit Studio [v6.2.0]"
            second_new_folder = mods_dir / "(Body) BodySlide and Outfit Studio [v6.3.0]"
            self.assertEqual(comparison_log.count("Importing a separate MO2 mod version without replacing the existing mod"), 2)
            self.assertTrue(new_folder.is_dir())
            self.assertTrue(second_new_folder.is_dir())
            self.assertTrue((new_folder / "new-version.txt").is_file())
            self.assertEqual((new_folder / "new-version.txt").read_text(encoding="utf-8"), "new release payload")
            self.assertEqual((second_new_folder / "new-version.txt").read_text(encoding="utf-8"), "newer release payload")
            self.assertTrue((old_folder / "old-version.txt").is_file())
            self.assertEqual((old_folder / "old-version.txt").read_text(encoding="utf-8"), "keep old release")
            self.assertFalse((old_folder / "new-version.txt").exists())
            self.assertEqual(result["matchedMods"], 2)
            self.assertEqual(result["unmatchedMods"], [])
            self.assertEqual(sorted(p.name for p in mods_dir.iterdir() if p.is_dir()), sorted([
                old_folder.name, new_folder.name, second_new_folder.name,
            ]))
            self.assertFalse((mods_dir / "(Body) BodySlide and Outfit Studio (v6.2.0)").exists())

            imported_ini = _read_ini_for_test(new_folder / "meta.ini")
            self.assertEqual(imported_ini["General"].get("version"), "6.2.0")
            # The archive is not present in the test download directory, so
            # MO2's native installationFile link must remain empty. The exact
            # source archive filename is still retained in Bridge Metadata.
            self.assertEqual(imported_ini["General"].get("installationfile", ""), "")
            self.assertEqual(imported_ini["Bridge Metadata"].get("archivename"), "BodySlide-6.2.0.7z")
            second_imported_ini = _read_ini_for_test(second_new_folder / "meta.ini")
            self.assertEqual(second_imported_ini["General"].get("version"), "6.3.0")
            self.assertEqual(second_imported_ini["Bridge Metadata"].get("archivename"), "BodySlide-6.3.0.7z")

    def test_vortex_to_mo2_same_version_collision_does_not_create_duplicate_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mo2_instance = root / "MO2"
            mods_dir = mo2_instance / "mods"
            mods_dir.mkdir(parents=True)
            (mo2_instance / "profiles").mkdir()
            existing = mods_dir / "Same Mod"
            existing.mkdir()
            (existing / "meta.ini").write_text(
                "[General]\nversion=2.0\ninstallationFile=old-archive.7z\n", encoding="utf-8"
            )
            staging_root = root / "Vortex Staging"
            source_folder = staging_root / "Same Mod staged"
            source_folder.mkdir(parents=True)
            (source_folder / "source.txt").write_text("payload", encoding="utf-8")
            manifest = _manifest_base(
                "skyrimspecialedition", "Skyrim Special Edition", "vortex",
                "Vortex Source", "Same version collision protection test",
            )
            manifest["mods"] = [{
                "id": "same-version-mod", "name": "Same Mod", "version": "2.0",
                "archive": {"fileName": "new-archive.7z", "format": "7z"},
                "identifiers": {"nexusModId": None, "nexusFileId": None, "other": {}},
                "extensions": {"vortex": {"provenance": {"sourceInstallationPath": "Same Mod staged"}}},
            }]
            manifest["profiles"] = [{
                "id": "vortex-profile", "name": "Vortex Source", "manager": "vortex",
                "mods": [{"modRef": "same-version-mod", "enabled": True, "priority": 0}],
                "settings": {},
            }]
            bundle_path = root / "same-version.mvtb"
            create_bundle(bundle_path, manifest, logger=logging.getLogger("test.same-version-collision.bundle"))
            with self.assertRaisesRegex(RuntimeError, "target_folder_exists_no_configured_match"):
                import_bundle_to_mo2_profile(
                    bundle_path, mo2_instance, "Imported Same Version",
                    logging.getLogger("test.vortex-to-mo2-same-version-no-copy"),
                    include_mod_files=True, source_mods_root=staging_root,
                    auto_root_injector=False, matching_rows=[["archive_filename"]],
                )
            self.assertEqual([p.name for p in mods_dir.iterdir() if p.is_dir()], ["Same Mod"])
            self.assertEqual((existing / "meta.ini").read_text(encoding="utf-8").splitlines()[1], "version=2.0")

    def test_vortex_to_mo2_import_progress_advances_for_unmatched_entries_too(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mods" / "Target Mod").mkdir(parents=True)
            (root / "profiles").mkdir()
            (root / "mods" / "Target Mod" / "meta.ini").write_text(
                "[General]\nversion=1.0\n", encoding="utf-8"
            )

            manifest = _manifest_base(
                "skyrimspecialedition", "Skyrim Special Edition", "vortex",
                "Source Profile", "Progress test bundle",
            )
            manifest["mods"] = [
                {
                    "id": "matched-ref", "name": "Target Mod", "version": "1.0",
                    "archive": {"fileName": "Target.7z", "format": "7z"},
                    "identifiers": {"nexusModId": None, "nexusFileId": None, "other": {}},
                    "extensions": {"vortex": {"modAttributes": {"customFileName": "Target Mod"}}},
                },
                {
                    "id": "unmatched-ref", "name": "No Target Mod", "version": "9.0",
                    "archive": {"fileName": "Missing.7z", "format": "7z"},
                    "identifiers": {"nexusModId": None, "nexusFileId": None, "other": {}},
                    "extensions": {"vortex": {"modAttributes": {"customFileName": "No Target Mod"}}},
                },
            ]
            manifest["profiles"] = [{
                "id": "source-profile", "name": "Source Profile", "manager": "vortex",
                "mods": [
                    {"modRef": "matched-ref", "enabled": True, "priority": 0},
                    {"modRef": "unmatched-ref", "enabled": True, "priority": 1},
                ],
                "settings": {},
            }]
            bundle_path = root / "source.mvtb"
            create_bundle(bundle_path, manifest, logger=logging.getLogger("test.progress.bundle"))
            updates = []

            # The importer performs the one authoritative matching pass.
            # The metadata phase must reuse those mapped target folders rather
            # than invoking the companion matcher for a second full pass.
            with patch(
                "mo2_vortex_bridge.companion._find_mo2_target_by_matching_rows",
                side_effect=AssertionError("metadata phase must reuse the initial target mapping"),
            ):
                import_bundle_to_mo2_profile(
                    bundle_path,
                    root,
                    "Imported Profile",
                    logging.getLogger("test.vortex-to-mo2-import-progress"),
                    include_mod_files=False,
                    progress_callback=lambda current, total, label, unit: updates.append(
                        (current, total, label, unit)
                    ),
                    auto_root_injector=False,
                    matching_rows=[["name", "version"]],
                )

            self.assertEqual([item[0] for item in updates], [0, 1, 2])
            self.assertTrue(all(item[1] == 2 for item in updates))


if __name__ == "__main__":
    unittest.main()
