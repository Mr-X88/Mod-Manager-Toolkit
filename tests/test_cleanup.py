# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import os
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mo2_vortex_bridge import cleanup
from mo2_vortex_bridge.vortex_leveldb import VortexLevelDB


class CleanupMo2Tests(unittest.TestCase):
    def make_mo2(self, base: Path) -> Path:
        root = base / "MO2"
        (root / "mods").mkdir(parents=True)
        (root / "profiles" / "Profile A").mkdir(parents=True)
        (root / "profiles" / "Profile B").mkdir(parents=True)
        (root / "downloads").mkdir()
        (root / "ModOrganizer.ini").write_text(
            "[General]\ngameName=Skyrim Special Edition\n[Settings]\ndownloads_directory=downloads\n",
            encoding="utf-8",
        )
        return root

    @staticmethod
    def add_mod(root: Path, name: str, version: str = "1.0", archive: str = "") -> None:
        folder = root / "mods" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "payload.txt").write_text(name, encoding="utf-8")
        (folder / "meta.ini").write_text(
            f"[General]\nversion={version}\ninstallationFile={archive}\n", encoding="utf-8"
        )

    def test_vortex_game_category_fingerprint_ignores_only_deployment_phase_timings(self) -> None:
        plan = {
            "manager": "Vortex",
            "root": "C:/Vortex/Instance2",
            "game_id": "skyrimse",
            "mode": "game_category",
            "paths_to_trash": [],
            "vortex_game_category_deployment_purge": {
                "status": "ready",
                "manifest_sha256": "manifest-sha256",
                "fingerprint": "deployment-content-fingerprint",
                "file_count": 252416,
                "unlink_count": 252416,
                "external_count": 0,
                "missing_count": 0,
                "phase_timings": [
                    {"phase": "deployment_staging_index", "elapsed_seconds": 81.125,
                     "counts": {"indexed_files": 252416}},
                    {"phase": "deployment_identity_match", "elapsed_seconds": 401.75,
                     "counts": {"unlink": 252416}},
                ],
            },
        }
        preview_fingerprint = cleanup._plan_fingerprint(plan)
        rebuilt = json.loads(json.dumps(plan))
        rebuilt["vortex_game_category_deployment_purge"]["phase_timings"][0]["elapsed_seconds"] = 2.5
        rebuilt["vortex_game_category_deployment_purge"]["phase_timings"][1]["elapsed_seconds"] = 8.0
        self.assertEqual(
            cleanup._plan_fingerprint(rebuilt), preview_fingerprint,
            "wall-clock phase timings must not invalidate an otherwise identical approved preview",
        )

        rebuilt["vortex_game_category_deployment_purge"]["fingerprint"] = "changed-file-identities"
        self.assertNotEqual(
            cleanup._plan_fingerprint(rebuilt), preview_fingerprint,
            "a changed manifest/source/target identity fingerprint must still invalidate the preview",
        )
        details = cleanup._cleanup_fingerprint_change_details(plan, rebuilt)
        self.assertIn("Vortex deployment plan fields: fingerprint", details)

        rebuilt = json.loads(json.dumps(plan))
        rebuilt["vortex_game_category_deployment_purge"]["status"] = "not_found"
        self.assertNotEqual(
            cleanup._plan_fingerprint(rebuilt), preview_fingerprint,
            "a changed deployment status must still invalidate the preview",
        )

    def test_vortex_deployment_stat_fingerprint_uses_file_identity_not_mutable_metadata(self) -> None:
        from types import SimpleNamespace
        import stat

        original = SimpleNamespace(
            st_dev=12, st_ino=345, st_size=100, st_mtime_ns=1_000,
            st_mode=stat.S_IFREG | 0o644, st_birthtime_ns=500,
        )
        metadata_touched = SimpleNamespace(
            st_dev=12, st_ino=345, st_size=900, st_mtime_ns=9_000,
            st_mode=stat.S_IFREG | 0o600, st_birthtime_ns=500,
        )
        replacement = SimpleNamespace(
            st_dev=12, st_ino=346, st_size=100, st_mtime_ns=1_000,
            st_mode=stat.S_IFREG | 0o644, st_birthtime_ns=500,
        )

        original_fingerprint = cleanup._vortex_deployment_stat_identity(original)
        self.assertEqual(
            cleanup._vortex_deployment_stat_identity(metadata_touched),
            original_fingerprint,
            "in-place metadata changes must not invalidate an unchanged Vortex file identity",
        )
        self.assertNotEqual(
            cleanup._vortex_deployment_stat_identity(replacement),
            original_fingerprint,
            "a replaced file with a different file ID must invalidate the deployment fingerprint",
        )
        self.assertEqual(cleanup._vortex_deployment_stat_identity(None), "missing")

    def test_mo2_game_category_preview_targets_only_instance_mods_and_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            self.add_mod(root, "Installed Mod", archive="installed.7z")
            (root / "mods" / "Overwrite").mkdir()
            (root / "mods" / "Overwrite" / "generated.txt").write_text("generated", encoding="utf-8")
            (root / "mods" / "Example_separator").mkdir()
            (root / "profiles" / "Profile A" / "modlist.txt").write_text("+Installed Mod\n", encoding="utf-8")
            (root / "profiles" / "Profile A" / "saves").mkdir()
            (root / "profiles" / "Profile A" / "saves" / "save.ess").write_bytes(b"save")
            (root / "downloads" / "installed.7z").write_bytes(b"archive")

            plan = cleanup.build_cleanup_plan("MO2", root, game_id="skyrimse", mode="game_category")

            self.assertEqual(plan["manager"], "MO2")
            self.assertEqual(plan["mode"], "game_category")
            self.assertTrue(plan["mo2_game_category"])
            self.assertEqual(plan["game_id"], "skyrimse")
            self.assertEqual(plan["mo2_game_category_mod_count"], 1)
            self.assertEqual(plan["mo2_game_category_profile_count"], 2)
            self.assertEqual(
                {_cleanup_path for _cleanup_path in plan["paths_to_trash"]},
                {str((root / "mods").resolve()), str((root / "profiles").resolve())},
            )
            self.assertNotIn(str(root / "downloads"), plan["paths_to_trash"])
            self.assertNotIn(str(root / "ModOrganizer.ini"), plan["paths_to_trash"])
            self.assertEqual(plan["profile_files"], [])

    def test_mo2_game_category_execution_removes_instance_payloads_but_preserves_downloads_and_instance(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = self.make_mo2(base)
            self.add_mod(root, "Installed Mod", archive="installed.7z")
            (root / "mods" / "Overwrite").mkdir()
            (root / "mods" / "Overwrite" / "generated.txt").write_text("generated", encoding="utf-8")
            for profile in ("Profile A", "Profile B"):
                (root / "profiles" / profile / "modlist.txt").write_text("+Installed Mod\n", encoding="utf-8")
                (root / "profiles" / profile / "saves").mkdir()
                (root / "profiles" / profile / "saves" / "slot.ess").write_bytes(b"save")
            archive = root / "downloads" / "installed.7z"
            archive.write_bytes(b"archive")
            game_install = base / "Skyrim Special Edition"
            (game_install / "Data").mkdir(parents=True)
            (game_install / "Data" / "Skyrim.esm").write_bytes(b"game")
            ini_before = (root / "ModOrganizer.ini").read_bytes()

            plan = cleanup.build_cleanup_plan("MO2", root, game_id="skyrimse", mode="game_category")
            with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"):
                result = cleanup.execute_cleanup_plan(plan)

            self.assertTrue(result["verified"])
            self.assertTrue(result["mo2_game_category_removed"])
            self.assertEqual(result["mo2_mod_folders_removed"], 1)
            self.assertEqual(result["mo2_profiles_removed"], 2)
            self.assertEqual(list((root / "mods").iterdir()), [])
            self.assertEqual([item.name for item in (root / "profiles").iterdir()], ["Default"])
            self.assertTrue(archive.is_file())
            self.assertEqual(archive.read_bytes(), b"archive")
            self.assertEqual(
                (root / "ModOrganizer.ini").read_bytes().replace(b"selected_profile=@ByteArray(Default)" + os.linesep.encode(), b""),
                ini_before, "only the selected profile may change",
            )
            self.assertTrue(game_install.is_dir())
            self.assertEqual((game_install / "Data" / "Skyrim.esm").read_bytes(), b"game")

    def test_mo2_game_category_execution_ignores_directory_mtime_only_changes_after_preview(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            self.add_mod(root, "Installed Mod", archive="installed.7z")
            (root / "profiles" / "Profile A" / "saves").mkdir()
            (root / "profiles" / "Profile A" / "saves" / "slot.ess").write_bytes(b"save")
            plan = cleanup.build_cleanup_plan("MO2", root, game_id="skyrimse", mode="game_category")

            # Directory last-write times can change independently of their
            # contents on Windows (MO2 and background services may touch them).
            # Such changes must not invalidate an otherwise unchanged preview.
            directories = [
                root / "mods", root / "mods" / "Installed Mod",
                root / "profiles", root / "profiles" / "Profile A",
                root / "profiles" / "Profile A" / "saves",
            ]
            for directory in directories:
                info = directory.stat()
                os.utime(directory, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))

            with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"):
                result = cleanup.execute_cleanup_plan(plan)

            self.assertTrue(result["verified"])
            self.assertTrue(result["mo2_game_category_removed"])
            self.assertEqual(list((root / "mods").iterdir()), [])
            self.assertEqual([item.name for item in (root / "profiles").iterdir()], ["Default"])
            self.assertTrue((root / "downloads").is_dir())

    def test_mo2_game_category_execution_still_detects_file_mtime_change_after_preview(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            self.add_mod(root, "Installed Mod", archive="installed.7z")
            plan = cleanup.build_cleanup_plan("MO2", root, game_id="skyrimse", mode="game_category")
            payload = root / "mods" / "Installed Mod" / "meta.ini"
            info = payload.stat()
            os.utime(payload, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))

            with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"):
                with self.assertRaisesRegex(RuntimeError, "MO2 payload inventory"):
                    cleanup.execute_cleanup_plan(plan)

            self.assertTrue((root / "mods").is_dir())
            self.assertTrue((root / "profiles").is_dir())

    def test_mo2_game_category_execution_still_detects_new_entries_after_preview(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            self.add_mod(root, "Installed Mod", archive="installed.7z")
            plan = cleanup.build_cleanup_plan("MO2", root, game_id="skyrimse", mode="game_category")
            (root / "mods" / "new-after-preview.txt").write_text("new", encoding="utf-8")

            with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"):
                with self.assertRaisesRegex(RuntimeError, "MO2 payload inventory"):
                    cleanup.execute_cleanup_plan(plan)

            self.assertTrue((root / "mods" / "new-after-preview.txt").is_file())
            self.assertTrue((root / "profiles").is_dir())

    def test_mo2_game_category_honors_camel_case_modorganizer_ini_directory_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            custom_mods = root / "Custom Mods"
            custom_profiles = root / "Custom Profiles"
            custom_mods.mkdir()
            (custom_mods / "Mod One").mkdir()
            (custom_mods / "Mod One" / "payload.txt").write_text("mod", encoding="utf-8")
            custom_profiles.mkdir()
            (custom_profiles / "Profile Custom").mkdir()
            (custom_profiles / "Profile Custom" / "saves").mkdir()
            (custom_profiles / "Profile Custom" / "saves" / "one.ess").write_bytes(b"save")
            (root / "ModOrganizer.ini").write_text(
                "[General]\ngameName=Skyrim Special Edition\n"
                "[Settings]\nmodDirectory=%BASE_DIR%/Custom Mods\n"
                "profilesDirectory=Custom Profiles\ndownloadsDirectory=downloads\n",
                encoding="utf-8",
            )

            plan = cleanup.build_cleanup_plan("MO2", root, game_id="skyrimse", mode="game_category")

            self.assertEqual(
                set(plan["mo2_game_category_roots"]),
                {str(custom_mods.resolve()), str(custom_profiles.resolve())},
            )
            self.assertEqual(plan["mo2_game_category_mod_count"], 1)
            self.assertEqual(plan["mo2_game_category_profile_count"], 1)
            self.assertTrue((root / "mods").is_dir(), "unused default mods folder is not mistaken for configured data")
            self.assertTrue((root / "profiles").is_dir(), "unused default profiles folder is not mistaken for configured data")

    def test_mo2_game_category_refuses_custom_shared_mods_or_profile_roots(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = self.make_mo2(base)
            shared = base / "SharedMods"
            shared.mkdir()
            (root / "ModOrganizer.ini").write_text(
                "[General]\ngameName=Skyrim Special Edition\n[Settings]\n"
                "downloads_directory=downloads\nmod_directory=../SharedMods\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "external mods directory"):
                cleanup.build_cleanup_plan("MO2", root, game_id="skyrimse", mode="game_category")

    def test_mo2_game_category_refuses_in_instance_symlinked_mods_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            shared_inside = root / "SharedMods"
            shared_inside.mkdir()
            linked_mods = root / "LinkedMods"
            try:
                linked_mods.symlink_to(shared_inside, target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"directory symlinks are unavailable: {exc}")
            (root / "ModOrganizer.ini").write_text(
                "[General]\ngameName=Skyrim Special Edition\n[Settings]\n"
                "downloads_directory=downloads\nmodDirectory=LinkedMods\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "symbolic link or junction"):
                cleanup.build_cleanup_plan("MO2", root, game_id="skyrimse", mode="game_category")
            self.assertTrue(shared_inside.is_dir(), "the symlink target must never be treated as an owned deletion root")

    def test_mo2_game_category_refuses_downloads_nested_under_mods_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            nested_downloads = root / "mods" / "downloads"
            nested_downloads.mkdir()
            (root / "ModOrganizer.ini").write_text(
                "[General]\ngameName=Skyrim Special Edition\n[Settings]\n"
                "downloads_directory=mods/downloads\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "overlaps the configured downloads directory"):
                cleanup.build_cleanup_plan("MO2", root, game_id="skyrimse", mode="game_category")

    def test_mo2_game_category_refuses_configured_download_path_inside_mods_even_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            nested_downloads = root / "mods" / "downloads"
            if nested_downloads.exists():
                nested_downloads.rmdir()
            (root / "ModOrganizer.ini").write_text(
                "[General]\ngameName=Skyrim Special Edition\n[Settings]\n"
                "downloads_directory=mods/downloads\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "overlaps the configured downloads directory"):
                cleanup.build_cleanup_plan("MO2", root, game_id="skyrimse", mode="game_category")

    def test_mo2_game_category_rejects_stale_game_selection(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            with self.assertRaisesRegex(ValueError, "selected MO2 game changed"):
                cleanup.build_cleanup_plan("MO2", root, game_id="fallout4", mode="game_category")

    def test_disabled_means_disabled_in_every_profile_and_protects_overwrite_and_separators(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            self.add_mod(root, "Active Mod", archive="active.7z")
            self.add_mod(root, "Disabled Mod", archive="disabled.7z")
            (root / "mods" / "Overwrite").mkdir()
            (root / "mods" / "Tools_separator").mkdir()
            (root / "downloads" / "active.7z").write_text("active", encoding="utf-8")
            (root / "downloads" / "disabled.7z").write_text("disabled", encoding="utf-8")
            (root / "profiles" / "Profile A" / "modlist.txt").write_text(
                "+Active Mod\n-Disabled Mod\n+Overwrite\n*ccbgssse001-fish.esm\n+Tools_separator\n",
                encoding="utf-8",
            )
            (root / "profiles" / "Profile B" / "modlist.txt").write_text(
                "-Active Mod\n-Disabled Mod\n", encoding="utf-8"
            )

            plan = cleanup.build_cleanup_plan("MO2", root, mode="disabled")

            self.assertEqual({item["name"] for item in plan["delete"]}, {"Disabled Mod"})
            self.assertEqual({item["name"] for item in plan["keep"]}, {"Active Mod"})
            self.assertEqual(plan["profiles"].__len__(), 2)
            self.assertIn(str(root / "mods" / "Disabled Mod"), plan["paths_to_trash"])
            self.assertIn(str(root / "downloads" / "disabled.7z"), plan["paths_to_trash"])
            self.assertNotIn(str(root / "downloads" / "active.7z"), plan["paths_to_trash"])
            self.assertNotIn("Overwrite", {item["name"] for item in plan["delete"] + plan["keep"]})
            self.assertNotIn("Tools_separator", {item["name"] for item in plan["delete"] + plan["keep"]})

    def test_uninstalled_mode_only_removes_stale_profile_references(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            self.add_mod(root, "Installed Mod")
            for profile in ("Profile A", "Profile B"):
                (root / "profiles" / profile / "modlist.txt").write_text(
                    "+Installed Mod\n-Missing Mod\n*DLC.esm\n", encoding="utf-8"
                )
            plan = cleanup.build_cleanup_plan("MO2", root, mode="uninstalled")
            self.assertEqual([item["name"] for item in plan["delete"]], ["Missing Mod"])
            self.assertEqual([item["name"] for item in plan["keep"]], ["Installed Mod"])
            self.assertEqual(plan["paths_to_trash"], [])

    def test_uninstalled_archives_mode_only_plans_archives_not_referenced_by_installed_mods(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            self.add_mod(root, "Installed Mod", archive="installed.7z")
            (root / "downloads" / "installed.7z").write_bytes(b"installed archive")
            (root / "downloads" / "orphan.zip").write_bytes(b"orphan archive")
            (root / "downloads" / "nested").mkdir()
            (root / "downloads" / "nested" / "orphan.rar").write_bytes(b"orphan archive")
            (root / "downloads" / "notes.txt").write_text("not an archive", encoding="utf-8")
            (root / "profiles" / "Profile A" / "modlist.txt").write_text(
                "+Installed Mod\n", encoding="utf-8",
            )
            (root / "profiles" / "Profile B" / "modlist.txt").write_text(
                "-Installed Mod\n", encoding="utf-8",
            )

            plan = cleanup.build_cleanup_plan("MO2", root, mode="uninstalled_archives")

            self.assertEqual({item["name"] for item in plan["keep"]}, {"installed.7z"})
            self.assertEqual({item["name"] for item in plan["delete"]}, {"orphan.zip", "orphan.rar"})
            self.assertEqual(
                {Path(path).name for path in plan["paths_to_trash"]},
                {"orphan.zip", "orphan.rar"},
            )
            self.assertEqual(plan["profile_files"], [])
            self.assertEqual(plan["profiles"], [])

    def test_uninstalled_archives_execution_does_not_rewrite_mo2_profile_lists(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            self.add_mod(root, "Installed Mod", archive="installed.7z")
            archive = root / "downloads" / "orphan.7z"
            archive.write_bytes(b"orphan")
            original = "+Installed Mod\n-Missing Mod\n"
            profile_file = root / "profiles" / "Profile A" / "modlist.txt"
            profile_file.write_text(original, encoding="utf-8")
            (root / "profiles" / "Profile B" / "modlist.txt").write_text(original, encoding="utf-8")
            plan = cleanup.build_cleanup_plan("MO2", root, mode="uninstalled_archives")
            with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"), \
                 patch("mo2_vortex_bridge.cleanup._send_to_recycle_bin", return_value=cleanup.CleanupRecycleOutcome([str(archive)])) as recycle, \
                 patch("mo2_vortex_bridge.cleanup._write_mo2_profile_modlists", side_effect=AssertionError("archive-only cleanup must not edit profiles")):
                result = cleanup.execute_cleanup_plan(plan)
            self.assertTrue(result["verified"])
            self.assertEqual(result["archives_removed"], 1)
            self.assertEqual(result["mod_records"], 0)
            recycle.assert_called_once()
            self.assertEqual(profile_file.read_text(encoding="utf-8"), original)

    def test_all_mode_keeps_only_non_modlist_directories_out_of_mod_selection(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            self.add_mod(root, "One")
            self.add_mod(root, "Two")
            (root / "mods" / "Overwrite").mkdir()
            (root / "mods" / "separator_separator").mkdir()
            (root / "profiles" / "Profile A" / "modlist.txt").write_text("+One\n-Two\n", encoding="utf-8")
            (root / "profiles" / "Profile B" / "modlist.txt").write_text("", encoding="utf-8")
            plan = cleanup.build_cleanup_plan("MO2", root, mode="all")
            self.assertEqual({item["name"] for item in plan["delete"]}, {"One", "Two"})
            self.assertEqual(plan["keep"], [])
            self.assertEqual(len(plan["paths_to_trash"]), 2)

    def test_execution_moves_payloads_before_removing_mo2_profile_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            self.add_mod(root, "Disabled Mod")
            original = "-Disabled Mod\n"
            for profile in ("Profile A", "Profile B"):
                (root / "profiles" / profile / "modlist.txt").write_text(original, encoding="utf-8")
            plan = cleanup.build_cleanup_plan("MO2", root, mode="disabled")
            moved: list[str] = []

            def fake_recycle(paths, **_kwargs):
                # The native Windows confirmation can still be declined here;
                # profile metadata must not be changed before that decision.
                for profile in ("Profile A", "Profile B"):
                    self.assertEqual(
                        (root / "profiles" / profile / "modlist.txt").read_text(encoding="utf-8"),
                        original,
                    )
                moved.extend(str(path) for path in paths)
                return cleanup.CleanupRecycleOutcome(list(moved))

            with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"), \
                 patch("mo2_vortex_bridge.cleanup._send_to_recycle_bin", side_effect=fake_recycle):
                result = cleanup.execute_cleanup_plan(plan, shell_owner_hwnd=12345)

            self.assertTrue(result["verified"])
            self.assertEqual(result["profile_entries_removed"], 2)
            self.assertIn(str(root / "mods" / "Disabled Mod"), moved)
            self.assertEqual((root / "profiles" / "Profile A" / "modlist.txt").read_text(encoding="utf-8"), "\n")
            self.assertNotIn("backup_dir", result)
            self.assertFalse((root / "backups").exists())
            # The mocked recycle-bin operation leaves the physical payload in place.
            self.assertTrue((root / "mods" / "Disabled Mod").is_dir())

    def test_cleanup_progress_collector_records_post_delete_hresult_by_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            first = Path(temp) / "first"
            second = Path(temp) / "second"
            collector = cleanup._CleanupProgressCollector([first, second])
            collector.record(str(first), 0)
            collector.record(str(second), -2147024891)  # E_ACCESSDENIED
            self.assertTrue(collector.results[cleanup._cleanup_path_key(first)]["succeeded"])
            self.assertFalse(collector.results[cleanup._cleanup_path_key(second)]["succeeded"])
            self.assertEqual(collector.results[cleanup._cleanup_path_key(second)]["hresult"], -2147024891)
            collector.set_finish(0)
            collector.set_progress(2, 1)
            self.assertEqual(collector.finish_hresult, 0)
            self.assertEqual(collector.progress, (2, 1))

    @unittest.skipIf(os.name == "nt", "This test exercises the non-Windows missing-path fast path.")
    def test_recycle_bin_treats_paths_missing_before_queueing_as_already_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            missing = Path(temp) / "already-removed.ini"
            result = cleanup._send_to_recycle_bin([missing])
            self.assertEqual(result.recycled_paths, [])
            self.assertEqual(result.already_missing_paths, [str(missing)])

    def test_windows_delete_operation_flags_use_explicit_recycle_bin_flags_on_windows_8_plus(self) -> None:
        self.assertEqual(
            cleanup._windows_delete_operation_flags((6, 2)),
            cleanup.FOFX_RECYCLEONDELETE | cleanup.FOFX_ADDUNDORECORD,
        )
        self.assertEqual(
            cleanup._windows_delete_operation_flags((10, 0)),
            cleanup.FOFX_RECYCLEONDELETE | cleanup.FOFX_ADDUNDORECORD,
        )
        self.assertEqual(cleanup._windows_delete_operation_flags((6, 1)), cleanup.FOF_ALLOWUNDO)

    def test_copyengine_not_handled_is_diagnosed_and_not_treated_as_success(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "skyrimse"
            collector = cleanup._CleanupProgressCollector([target])
            collector.record(str(target), 0x00270003)  # COPYENGINE_S_NOT_HANDLED
            entry = collector.results[cleanup._cleanup_path_key(target)]
            self.assertFalse(entry["succeeded"])
            self.assertIn("COPYENGINE_S_NOT_HANDLED", cleanup._windows_cleanup_hresult_detail(0x00270003))

    def test_cleanup_progress_collector_accepts_copyengine_dont_process_children_as_success(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "vortex-staging"
            collector = cleanup._CleanupProgressCollector([target])
            collector.record(str(target), 0x00270008)  # COPYENGINE_S_DONT_PROCESS_CHILDREN
            entry = collector.results[cleanup._cleanup_path_key(target)]
            self.assertTrue(entry["succeeded"])
            self.assertEqual(entry["hresult"], 0x00270008)
            self.assertIn(
                "COPYENGINE_S_DONT_PROCESS_CHILDREN",
                cleanup._windows_cleanup_hresult_detail(entry["hresult"]),
            )

    def test_cleanup_progress_collector_does_not_accept_ignored_or_pending_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            ignored = Path(temp) / "ignored"
            pending = Path(temp) / "pending"
            collector = cleanup._CleanupProgressCollector([ignored, pending])
            collector.record(str(ignored), 0x00270005)  # COPYENGINE_S_USER_IGNORED
            collector.record(str(pending), 0x0027000B)  # COPYENGINE_S_PENDING
            self.assertFalse(collector.results[cleanup._cleanup_path_key(ignored)]["succeeded"])
            self.assertFalse(collector.results[cleanup._cleanup_path_key(pending)]["succeeded"])

    def test_cleanup_progress_collector_preserves_repeated_hresult_callback_history(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "needs-admin.ini"
            collector = cleanup._CleanupProgressCollector([target])
            collector.record(str(target), -2144927742)  # 0x80270002 COPYENGINE_E_REQUIRES_ELEVATION
            collector.record(str(target), 0x00270005)  # COPYENGINE_S_USER_IGNORED
            entry = collector.results[cleanup._cleanup_path_key(target)]
            self.assertEqual(entry["history"], [-2144927742, 0x00270005])
            self.assertFalse(entry["succeeded"])
            details = cleanup._windows_cleanup_item_failure_details(
                [str(target)], {cleanup._cleanup_path_key(target): entry},
            )
            self.assertIn("administrator elevation was required", details[0])
            self.assertIn("UAC elevation was not completed", details[0])
            self.assertIn("0x80270002 -> 0x00270005", details[0])

    def test_windows_cleanup_hresult_detail_identifies_shell_elevation_statuses(self) -> None:
        self.assertIn("COPYENGINE_E_REQUIRES_ELEVATION", cleanup._windows_cleanup_hresult_detail(-2144927742))
        self.assertIn("COPYENGINE_S_USER_IGNORED", cleanup._windows_cleanup_hresult_detail(0x00270005))
        self.assertIn("COPYENGINE_S_DONT_PROCESS_CHILDREN", cleanup._windows_cleanup_hresult_detail(0x00270008))
        self.assertIn("COPYENGINE_S_NOT_HANDLED", cleanup._windows_cleanup_hresult_detail(0x00270003))
        self.assertIn("COPYENGINE_S_PENDING", cleanup._windows_cleanup_hresult_detail(0x0027000B))

    def test_cleanup_progress_callback_is_best_effort_and_receives_normalized_values(self) -> None:
        received: list[tuple[str, int, int]] = []
        cleanup._emit_cleanup_progress(
            lambda phase, completed, total: received.append((phase, completed, total)),
            "recycling", -2, 12,
        )
        self.assertEqual(received, [("recycling", 0, 12)])
        cleanup._emit_cleanup_progress(lambda *_args: (_ for _ in ()).throw(RuntimeError("UI gone")), "complete", 1, 1)

    @unittest.skipIf(os.name == "nt", "The Windows Shell uses IFileOperation progress callbacks instead.")
    def test_non_windows_recycle_reports_completed_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "remove-me.txt"
            target.write_text("payload", encoding="utf-8")
            progress: list[tuple[str, int, int]] = []

            def fake_send_to_trash(path: str) -> None:
                Path(path).unlink()

            fake_module = SimpleNamespace(send2trash=fake_send_to_trash)
            with patch.dict("sys.modules", {"send2trash": fake_module}):
                moved = cleanup._send_to_recycle_bin(
                    [target], progress_callback=lambda phase, done, total: progress.append((phase, done, total)),
                )

            self.assertEqual(moved.recycled_paths, [str(target)])
            self.assertFalse(target.exists())
            self.assertEqual(progress, [("recycling_paths", 1, 1)])

    def test_partial_mo2_cleanup_removes_profile_entries_only_for_confirmed_mod_folders(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            self.add_mod(root, "Confirmed Mod")
            self.add_mod(root, "Unconfirmed Mod")
            original = "-Confirmed Mod\n-Unconfirmed Mod\n"
            profile = root / "profiles" / "Profile A" / "modlist.txt"
            profile.write_text(original, encoding="utf-8")
            (root / "profiles" / "Profile B" / "modlist.txt").write_text(original, encoding="utf-8")
            plan = cleanup.build_cleanup_plan("MO2", root, mode="disabled")
            confirmed = str(root / "mods" / "Confirmed Mod")
            partial = cleanup._cleanup_plan_for_confirmed_paths(plan, [confirmed])
            self.assertEqual([item["key"] for item in partial["delete"]], ["Confirmed Mod"])
            self.assertEqual(cleanup._write_mo2_profile_modlists(partial), 2)
            self.assertEqual(profile.read_text(encoding="utf-8"), "-Unconfirmed Mod\n")
            self.assertEqual(
                (root / "profiles" / "Profile B" / "modlist.txt").read_text(encoding="utf-8"),
                "-Unconfirmed Mod\n",
            )

    def test_windows_cleanup_hresult_detail_identifies_common_file_errors(self) -> None:
        self.assertIn("sharing violation", cleanup._windows_cleanup_hresult_detail(0x80070020))
        self.assertIn("access denied", cleanup._windows_cleanup_hresult_detail(0x80070005))
        self.assertIn("lock violation", cleanup._windows_cleanup_hresult_detail(0x80070021))
        self.assertEqual(cleanup._windows_cleanup_hresult_detail(0), "S_OK")

    def test_windows_cleanup_failure_details_include_basename_and_hresult_not_full_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "Data" / "FM_No_FallBack_KID.ini"
            key = cleanup._cleanup_path_key(target)
            details = cleanup._windows_cleanup_item_failure_details(
                [str(target)], {key: {"succeeded": False, "hresult": 0x80070020}},
            )
        self.assertEqual(len(details), 1)
        self.assertIn("FM_No_FallBack_KID.ini", details[0])
        self.assertIn("0x80070020", details[0])
        self.assertIn("sharing violation", details[0])
        self.assertNotIn(str(target.parent), details[0])

    def test_partial_vortex_cleanup_keeps_failed_mod_and_only_removes_confirmed_rule_references(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            confirmed_path = str(Path(temp) / "staging" / "A")
            failed_path = str(Path(temp) / "staging" / "B")
            plan = {
                "manager": "Vortex", "mode": "all", "game_id": "skyrimse",
                "delete": [{"key": "A"}, {"key": "B"}],
                "vortex_partial_cleanup": {
                    "A": {"path": confirmed_path, "mod_prefix": "persistent###mods###skyrimse###A",
                          "profile_prefixes": ["persistent###profiles###P###modState###A"],
                          "archive_id": "101", "archive_prefix": "persistent###downloads###files###101",
                          "archive_path": ""},
                    "B": {"path": failed_path, "mod_prefix": "persistent###mods###skyrimse###B",
                          "profile_prefixes": ["persistent###profiles###P###modState###B"],
                          "archive_id": "202", "archive_prefix": "persistent###downloads###files###202",
                          "archive_path": ""},
                },
                "vortex_rules_source": {
                    "C": [
                        {"type": "requires", "reference": {"id": "A"}},
                        {"type": "recommends", "reference": {"id": "B"}},
                    ]
                },
            }
            partial = cleanup._cleanup_plan_for_confirmed_paths(plan, [confirmed_path])
            self.assertEqual([item["key"] for item in partial["delete"]], ["A"])
            self.assertEqual(set(partial["vortex_delete_prefixes"]), {
                "persistent###mods###skyrimse###A",
                "persistent###profiles###P###modState###A",
                "persistent###downloads###files###101",
            })
            rules = partial["vortex_patch"]["persistent"]["mods"]["skyrimse"]["C"]["rules"]
            self.assertEqual([rule["reference"]["id"] for rule in rules], ["B"])
            self.assertEqual(partial["vortex_deleted_download_ids"], ["101"])

    def test_partial_gamefolder_cleanup_marks_manager_metadata_not_applicable(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Skyrim"
            root.mkdir()
            confirmed = root / "confirmed.ini"
            failed = root / "failed.ini"
            confirmed.write_text("ok", encoding="utf-8")
            failed.write_text("still here", encoding="utf-8")
            plan = {
                "manager": "GameFolder", "root": str(root), "game_id": "skyrimse",
                "mode": "gamefolder", "fingerprint": "stable",
                "gamefolder": {"root": str(root), "rules_file": str(root / "rules.txt")},
                "paths_to_trash": [str(confirmed), str(failed)],
            }
            interrupted = cleanup.CleanupOperationAborted(
                "Shell partial", succeeded_paths=[str(confirmed)], failed_paths=[str(failed)],
            )
            with patch("mo2_vortex_bridge.cleanup.build_cleanup_plan", return_value=plan), \
                 patch("mo2_vortex_bridge.cleanup._send_to_recycle_bin", side_effect=interrupted), \
                 patch("mo2_vortex_bridge.cleanup._apply_cleanup_metadata", side_effect=AssertionError("must not touch manager metadata")):
                with self.assertRaises(cleanup.CleanupOperationAborted) as caught:
                    cleanup.execute_cleanup_plan(plan)

            self.assertEqual(caught.exception.succeeded_paths, [str(confirmed)])
            self.assertIn("keine MO2-/Vortex-Metadaten", str(caught.exception))
            self.assertIn("1/2 Pfade sicher abgeschlossen", str(caught.exception))

    def test_partial_cleanup_execution_updates_only_confirmed_mo2_metadata_then_reports_abort(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            self.add_mod(root, "Confirmed Mod")
            self.add_mod(root, "Remaining Mod")
            original = "-Confirmed Mod\n-Remaining Mod\n"
            profile = root / "profiles" / "Profile A" / "modlist.txt"
            profile.write_text(original, encoding="utf-8")
            (root / "profiles" / "Profile B" / "modlist.txt").write_text(original, encoding="utf-8")
            plan = cleanup.build_cleanup_plan("MO2", root, mode="disabled")
            confirmed = str(root / "mods" / "Confirmed Mod")
            failed = str(root / "mods" / "Remaining Mod")
            interrupted = cleanup.CleanupOperationAborted(
                "Shell aborted", succeeded_paths=[confirmed], failed_paths=[failed],
            )
            with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"), \
                 patch("mo2_vortex_bridge.cleanup._send_to_recycle_bin", side_effect=interrupted):
                with self.assertRaises(cleanup.CleanupOperationAborted) as caught:
                    cleanup.execute_cleanup_plan(plan)
            self.assertEqual(caught.exception.succeeded_paths, [confirmed])
            self.assertEqual(caught.exception.metadata_updated, 2)
            self.assertIn("1/2 Pfade sicher abgeschlossen", str(caught.exception))
            self.assertEqual(profile.read_text(encoding="utf-8"), "-Remaining Mod\n")
            self.assertEqual(
                (root / "profiles" / "Profile B" / "modlist.txt").read_text(encoding="utf-8"),
                "-Remaining Mod\n",
            )

    def test_recycle_abort_diagnostics_distinguish_missing_and_remaining_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            present = base / "still-here"
            present.mkdir()
            missing = base / "already-moved"
            diagnostics = cleanup._recycle_abort_path_diagnostics([present, missing])
            self.assertIn("1/2 Pfade sind nicht mehr vorhanden", diagnostics)
            self.assertIn("1 sind noch vorhanden", diagnostics)
            self.assertIn("können bereits im papierkorb liegen", diagnostics.lower())
            self.assertIn("Metadaten wurden", diagnostics)

    def test_shell_progress_owner_uses_root_window_and_activates_before_progress(self) -> None:
        calls: list[tuple[str, int]] = []

        class FakeUser32:
            @staticmethod
            def GetAncestor(hwnd: int, _flags: int) -> int:
                calls.append(("get_ancestor", hwnd))
                return 456

            @staticmethod
            def BringWindowToTop(hwnd: int) -> bool:
                calls.append(("bring_to_top", hwnd))
                return True

            @staticmethod
            def SetForegroundWindow(hwnd: int) -> bool:
                calls.append(("set_foreground", hwnd))
                return True

            @staticmethod
            def FlashWindow(hwnd: int, _invert: bool) -> bool:
                calls.append(("flash", hwnd))
                return True

        user32 = FakeUser32()
        owner = cleanup._resolve_shell_owner_hwnd(user32, 123)
        activated = cleanup._activate_shell_progress_owner(user32, owner)

        self.assertEqual(owner, 456)
        self.assertTrue(activated)
        self.assertEqual(calls, [
            ("get_ancestor", 123),
            ("bring_to_top", 456),
            ("set_foreground", 456),
        ])

    def test_shell_progress_owner_flashes_taskbar_if_foreground_activation_is_denied(self) -> None:
        calls: list[tuple[str, int]] = []

        class FakeUser32:
            @staticmethod
            def BringWindowToTop(hwnd: int) -> bool:
                calls.append(("bring_to_top", hwnd))
                return True

            @staticmethod
            def SetForegroundWindow(hwnd: int) -> bool:
                calls.append(("set_foreground", hwnd))
                return False

            @staticmethod
            def FlashWindow(hwnd: int, _invert: bool) -> bool:
                calls.append(("flash", hwnd))
                return True

        activated = cleanup._activate_shell_progress_owner(FakeUser32(), 456)
        self.assertFalse(activated)
        self.assertEqual(calls, [
            ("bring_to_top", 456),
            ("set_foreground", 456),
            ("flash", 456),
        ])

    def test_windows_delete_flags_keep_confirmation_progress_and_error_ui_enabled(self) -> None:
        self.assertEqual(cleanup.WINDOWS_DELETE_FLAGS, 0x0040)  # FOF_ALLOWUNDO only
        self.assertFalse(cleanup.WINDOWS_DELETE_FLAGS & 0x0010)  # FOF_NOCONFIRMATION
        self.assertFalse(cleanup.WINDOWS_DELETE_FLAGS & 0x0004)  # FOF_SILENT
        self.assertFalse(cleanup.WINDOWS_DELETE_FLAGS & 0x0400)  # FOF_NOERRORUI

    def test_cancelled_shell_delete_does_not_change_mo2_profile_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            self.add_mod(root, "Disabled Mod")
            original = "-Disabled Mod\n"
            for profile in ("Profile A", "Profile B"):
                (root / "profiles" / profile / "modlist.txt").write_text(original, encoding="utf-8")
            plan = cleanup.build_cleanup_plan("MO2", root, mode="disabled")

            with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"), \
                 patch(
                     "mo2_vortex_bridge.cleanup._send_to_recycle_bin",
                     side_effect=cleanup.CleanupOperationAborted("cancelled"),
                 ):
                with self.assertRaises(cleanup.CleanupOperationAborted):
                    cleanup.execute_cleanup_plan(plan)

            for profile in ("Profile A", "Profile B"):
                self.assertEqual(
                    (root / "profiles" / profile / "modlist.txt").read_text(encoding="utf-8"),
                    original,
                )

    def test_preview_fingerprint_changes_when_profile_activation_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_mo2(Path(temp))
            self.add_mod(root, "Candidate")
            modlist = root / "profiles" / "Profile A" / "modlist.txt"
            modlist.write_text("-Candidate\n", encoding="utf-8")
            (root / "profiles" / "Profile B" / "modlist.txt").write_text("-Candidate\n", encoding="utf-8")
            before = cleanup.build_cleanup_plan("MO2", root, mode="disabled")
            modlist.write_text("+Candidate\n", encoding="utf-8")
            after = cleanup.build_cleanup_plan("MO2", root, mode="disabled")
            self.assertNotEqual(before["fingerprint"], after["fingerprint"])
            self.assertEqual(len(before["delete"]), 1)
            self.assertEqual(len(after["delete"]), 0)

    def test_gamefolder_rules_preserve_required_files_and_delete_only_nonlisted_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "SkyrimSE"
            (game / "Data").mkdir(parents=True)
            (game / "SkyrimSE.exe").write_bytes(b"exe")
            (game / "steam_api64.dll").write_bytes(b"steam")
            (game / "Data" / "Skyrim.esm").write_bytes(b"master")
            (game / "Data" / "ccbgssse001-fish.esl").write_bytes(b"cc")
            (game / "Data" / "my-mod.esp").write_bytes(b"mod")
            rules = base / "protect.txt"
            rules.write_text(
                "[skyrimse|steam]\nrequire=SkyrimSE.exe\nrequire=steam_api64.dll\n"
                "keep=SkyrimSE.exe\nkeep=steam_api64.dll\nkeep=Data/Skyrim.esm\nkeep=Data/cc*.esl\n",
                encoding="utf-8",
            )
            plan = cleanup.build_cleanup_plan(
                "MO2", self._make_gamefolder_mo2(base), game_id="skyrimse",
                game_folder=game, game_variant="steam", rules_file=rules,
            )
            kept = {item["name"] for item in plan["keep"]}
            deleted = {item["name"] for item in plan["delete"]}
            self.assertIn("Data/Skyrim.esm", kept)
            self.assertIn("Data/ccbgssse001-fish.esl", kept)
            self.assertIn("Data/my-mod.esp", deleted)

    def test_builtin_gamefolder_inventory_is_precise_and_excludes_generated_or_mod_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            rules_path = cleanup.ensure_gamefolder_rule_file(Path(temp))
            rules_text = rules_path.read_text(encoding="utf-8")
            self.assertEqual(rules_text, cleanup._DEFAULT_GAMEFOLDER_RULE_TEXT)

            def section(header: str) -> str:
                lines = rules_text.splitlines()
                start = lines.index(f"[{header}]")
                end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("[")), len(lines))
                return "\n".join(lines[start:end])

            se_steam = section("skyrimse|steam")
            se_epic = section("skyrimse|epic")
            vr = section("skyrimvr|steam")
            legacy = section("skyrim|steam")
            fnv = section("falloutnv|steam")

            for block in (se_steam, se_epic):
                self.assertIn("keep=binkw64.dll", block)
                self.assertIn("keep=bink2w64.dll", block)
                self.assertIn("keep=High.ini", block)
                self.assertIn("keep=Skyrim_Default.ini", block)
                self.assertIn("keep=Skyrim/SkyrimPrefs.ini", block)
                self.assertIn("keep=Data/Video/BGS_Logo.bik", block)
                self.assertNotIn("keep=Skyrim.ini", block)
                self.assertNotIn("Data/Strings/", block)
                self.assertNotIn("*.dll", block)
                self.assertNotIn("*.ini", block)
                self.assertNotIn("Data/Skyrim - *.bsa", block)

            # VR's root Skyrim.ini is explicitly present in its official Steam depot;
            # this is not a blanket rule for generated user settings.
            self.assertIn("keep=Skyrim.ini", vr)
            self.assertIn("keep=atimgpud.dll", vr)
            self.assertIn("keep=binkw64.dll", vr)
            self.assertIn("keep=Data/Interface/Translate_*.txt", vr)
            self.assertIn("keep=Data/Strings/Skyrim_*.STRINGS", vr)

            # LE and Fallout: New Vegas have their own legacy shipped runtime files.
            self.assertIn("keep=Data/Update.bsa", legacy)
            self.assertIn("keep=atimgpud.dll", legacy)
            self.assertIn("keep=VeryHigh.ini", legacy)
            self.assertIn("keep=binkw32.dll", legacy)
            self.assertIn("keep=GDFFalloutNV.dll", fnv)
            self.assertIn("keep=libvorbis.dll", fnv)
            self.assertIn("keep=Fallout_default.ini", fnv)

            for excluded in (
                "skse64_loader.exe", "skse64_steam_loader.dll", "dinput8.dll",
                "d3dx9_42.dll", "tbb.dll", "tbbmalloc.dll", "EngineFixes.dll",
            ):
                self.assertNotIn(excluded, rules_text)

    def test_default_skyrimse_gamefolder_cleanup_keeps_vanilla_bink_and_removes_unlisted_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "SkyrimSE"
            data = game / "Data"
            (data / "SKSE" / "Plugins").mkdir(parents=True)
            (game / "Skyrim").mkdir()
            for name in ("SkyrimSE.exe", "steam_api64.dll", "bink2w64.dll", "binkw64.dll",
                         "High.ini", "Low.ini", "Medium.ini", "Ultra.ini", "Skyrim_Default.ini",
                         "Skyrim.ccc", "installscript.vdf"):
                (game / name).write_bytes(b"vanilla")
            (game / "Skyrim" / "SkyrimPrefs.ini").write_bytes(b"shipped-default")
            (game / "Skyrim.ini").write_text("generated/user config", encoding="utf-8")
            (game / "skse64_loader.exe").write_bytes(b"mod-loader")
            (game / "dinput8.dll").write_bytes(b"mod-preloader")
            (data / "Skyrim.esm").write_bytes(b"vanilla-master")
            (data / "Skyrim - Interface.bsa").write_bytes(b"vanilla-archive")
            (data / "my-mod.esp").write_bytes(b"mod")
            (data / "Strings").mkdir()
            (data / "Strings" / "Skyrim_CUSTOM.STRINGS").write_bytes(b"mod-string-table")
            (data / "SKSE" / "Plugins" / "EngineFixes.dll").write_bytes(b"mod-plugin")

            rules_file = cleanup.ensure_gamefolder_rule_file(base)
            plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules_file)
            kept = {item["name"] for item in plan["keep"]}
            deleted = {item["name"] for item in plan["delete"]}

            self.assertIn("bink2w64.dll", kept)
            self.assertIn("binkw64.dll", kept)
            self.assertIn("High.ini", kept)
            self.assertIn("Skyrim/SkyrimPrefs.ini", kept)
            self.assertNotIn("Skyrim.ini", kept)
            self.assertNotIn("skse64_loader.exe", kept)
            self.assertNotIn("dinput8.dll", kept)
            self.assertTrue(any(name.endswith("my-mod.esp") for name in deleted))
            self.assertTrue(any(name in {"Data/Strings", "Data/Strings/Skyrim_CUSTOM.STRINGS"} for name in deleted))
            self.assertTrue(any(name in {"Data/SKSE", "Data/SKSE/Plugins", "Data/SKSE/Plugins/EngineFixes.dll"}
                                for name in deleted))

    def test_skyrimvr_shipped_root_ini_is_preserved_but_user_settings_are_outside_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "SkyrimVR"
            (game / "Data" / "Video").mkdir(parents=True)
            (game / "SkyrimVR.exe").write_bytes(b"exe")
            (game / "steam_api64.dll").write_bytes(b"steam")
            (game / "Skyrim.ini").write_bytes(b"shipped-vr-depot-default")
            (game / "atimgpud.dll").write_bytes(b"runtime")
            (game / "binkw64.dll").write_bytes(b"runtime")
            (game / "Data" / "Skyrim.esm").write_bytes(b"master")
            (game / "Data" / "Video" / "BGS_Logo.bik").write_bytes(b"video")
            rules_file = cleanup.ensure_gamefolder_rule_file(base)
            plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules_file)
            kept = {item["name"] for item in plan["keep"]}
            self.assertIn("Skyrim.ini", kept)
            self.assertIn("atimgpud.dll", kept)
            self.assertIn("binkw64.dll", kept)

    def test_skyrim_ae_files_are_kept_in_their_own_addon_category(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "SkyrimSE"
            data = game / "Data"
            data.mkdir(parents=True)
            (game / "SkyrimSE.exe").write_bytes(b"exe")
            (game / "steam_api64.dll").write_bytes(b"steam")
            (data / "Skyrim.esm").write_bytes(b"master")
            (data / "ccBGSSSE001-Fish.esm").write_bytes(b"free-cc-plugin")
            (data / "ccBGSSSE001-Fish.bsa").write_bytes(b"free-cc-assets")
            (data / "ccAFDSSE001-DweSanctuary.esm").write_bytes(b"ae-plugin")
            (data / "ccAFDSSE001-DweSanctuary.bsa").write_bytes(b"ae-assets")
            (data / "my-mod.esp").write_bytes(b"mod")
            rules = base / "protect.txt"
            rules.write_text(
                "[skyrimse|steam]\nrequire=SkyrimSE.exe\nrequire=steam_api64.dll\n"
                "keep=SkyrimSE.exe\nkeep=steam_api64.dll\nkeep=Data/Skyrim.esm\n"
                "[addon|skyrimse|anniversary_edition]\n"
                "name=Skyrim Anniversary Edition / Creation Club\nkeep=Data/cc*\n",
                encoding="utf-8",
            )

            plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)
            kept = {item["name"]: item for item in plan["keep"]}
            deleted = {item["name"] for item in plan["delete"]}
            expected_addon_files = {
                "Data/ccBGSSSE001-Fish.esm",
                "Data/ccBGSSSE001-Fish.bsa",
                "Data/ccAFDSSE001-DweSanctuary.esm",
                "Data/ccAFDSSE001-DweSanctuary.bsa",
            }
            self.assertTrue(expected_addon_files.issubset(kept))
            self.assertTrue(all(
                kept[name]["status"] == "protected add-on: Skyrim Anniversary Edition / Creation Club"
                for name in expected_addon_files
            ))
            self.assertTrue(all(kept[name]["category"] == "Skyrim Anniversary Edition / Creation Club"
                                for name in expected_addon_files))
            self.assertIn("Data/my-mod.esp", deleted)
            self.assertEqual(plan["gamefolder"]["addon_categories"][0]["id"], "anniversary_edition")

    def test_custom_addon_categories_are_game_specific(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "FalloutNV"
            (game / "Data" / "DLC").mkdir(parents=True)
            (game / "FalloutNV.exe").write_bytes(b"exe")
            (game / "steam_api.dll").write_bytes(b"steam")
            (game / "Data" / "FalloutNV.esm").write_bytes(b"master")
            (game / "Data" / "DLC" / "DeadMoney.esm").write_bytes(b"dlc")
            (game / "Data" / "DLC" / "unrelated.esp").write_bytes(b"mod")
            rules = base / "protect.txt"
            rules.write_text(
                "[falloutnv|steam]\nrequire=FalloutNV.exe\nrequire=steam_api.dll\n"
                "keep=FalloutNV.exe\nkeep=steam_api.dll\nkeep=Data/FalloutNV.esm\n"
                "[addon|falloutnv|dead_money]\nname=Dead Money DLC\nkeep=Data/DLC/DeadMoney.esm\n",
                encoding="utf-8",
            )

            plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)
            kept = {item["name"]: item for item in plan["keep"]}
            deleted = {item["name"] for item in plan["delete"]}
            self.assertEqual(kept["Data/DLC/DeadMoney.esm"]["status"], "protected add-on: Dead Money DLC")
            self.assertIn("Data/DLC/unrelated.esp", deleted)

    def test_existing_protection_list_gets_ae_addon_category_once_without_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            rules_dir = project / "cleanup_rules"
            rules_dir.mkdir()
            rules = rules_dir / "gamefolder_protection.txt"
            original = (
                "# User customized protection list\n"
                "[skyrimse|steam]\nrequire=SkyrimSE.exe\nrequire=steam_api64.dll\n"
                "keep=SkyrimSE.exe\nkeep=steam_api64.dll\nkeep=Data/Skyrim.esm\n"
            )
            rules.write_text(original, encoding="utf-8")

            first = cleanup.ensure_gamefolder_rule_file(project)
            after_first = first.read_text(encoding="utf-8")
            second = cleanup.ensure_gamefolder_rule_file(project)
            after_second = second.read_text(encoding="utf-8")

            self.assertEqual(first, rules)
            self.assertTrue(after_first.startswith(original))
            self.assertIn("[addon|skyrimse|anniversary_edition]", after_first)
            self.assertIn("keep=Data/cc*", after_first)
            self.assertIn("keep=bink2w64.dll", after_first)
            self.assertIn("keep=Skyrim/SkyrimPrefs.ini", after_first)
            self.assertNotIn("keep=Skyrim.ini", after_first.split("[skyrimse|steam]", 1)[1].split("[", 1)[0])
            self.assertEqual(after_second.count("[addon|skyrimse|anniversary_edition]"), 1)
            self.assertIn("# User customized protection list", after_second)

    def test_gamefolder_standalone_detects_game_and_store_without_manager(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "SkyrimSE"
            (game / "Data").mkdir(parents=True)
            (game / "SkyrimSE.exe").write_bytes(b"exe")
            (game / "steam_api64.dll").write_bytes(b"steam")
            (game / "Data" / "Skyrim.esm").write_bytes(b"master")
            (game / "Data" / "unexpected.esp").write_bytes(b"mod")
            rules = base / "protect.txt"
            rules.write_text(
                "[skyrimse|steam]\nrequire=SkyrimSE.exe\nrequire=steam_api64.dll\n"
                "keep=SkyrimSE.exe\nkeep=steam_api64.dll\nkeep=Data/Skyrim.esm\n",
                encoding="utf-8",
            )

            plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)

            self.assertEqual(plan["manager"], "GameFolder")
            self.assertEqual(plan["game_id"], "skyrimse")
            self.assertEqual(plan["gamefolder"]["variant"], "steam")
            keep_rows = {item["name"]: item for item in plan["keep"]}
            self.assertEqual(set(keep_rows), {
                "SkyrimSE.exe", "steam_api64.dll", "Data/Skyrim.esm", "Data",
            })
            self.assertEqual(keep_rows["Data"]["status"],
                             "container retained because it contains protected content")
            self.assertEqual({item["name"] for item in plan["delete"]}, {"Data/unexpected.esp"})

    def test_gamefolder_standalone_execution_does_not_require_mod_manager(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "FalloutNV"
            (game / "Data").mkdir(parents=True)
            (game / "FalloutNV.exe").write_bytes(b"exe")
            (game / "steam_api.dll").write_bytes(b"steam")
            (game / "Data" / "FalloutNV.esm").write_bytes(b"master")
            (game / "Data" / "unlisted.esp").write_bytes(b"mod")
            rules = base / "protect.txt"
            rules.write_text(
                "[falloutnv|steam]\nrequire=FalloutNV.exe\nrequire=steam_api.dll\n"
                "keep=FalloutNV.exe\nkeep=steam_api.dll\nkeep=Data/FalloutNV.esm\n",
                encoding="utf-8",
            )
            plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)
            moved: list[str] = []

            def fake_recycle(paths, **_kwargs):
                moved.extend(str(path) for path in paths)
                return cleanup.CleanupRecycleOutcome(list(moved))

            with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed", side_effect=AssertionError("manager check must not run")), \
                 patch("mo2_vortex_bridge.cleanup._send_to_recycle_bin", side_effect=fake_recycle):
                result = cleanup.execute_cleanup_plan(plan)

            self.assertTrue(result["verified"])
            self.assertEqual(moved, [str(game / "Data" / "unlisted.esp")])

    def test_gamefolder_removes_orphaned_vortex_markers_and_empty_directories_but_preserves_live_markers(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "SkyrimSE"
            data = game / "Data"
            (data / "Meshes" / "Orphan").mkdir(parents=True)
            (data / "Mixed").mkdir()
            (data / "EmptyBranch" / "EmptyChild").mkdir(parents=True)
            game.mkdir(exist_ok=True)

            (game / "SkyrimSE.exe").write_bytes(b"exe")
            (game / "steam_api64.dll").write_bytes(b"steam")
            (data / "Skyrim.esm").write_bytes(b"master")
            # Vortex marker at Data must remain because Data still contains a protected game file.
            (data / "__folder_managed_by_vortex").write_bytes(b"")
            # Orphaned deployment tree: both payload and Vortex marker can be removed.
            (data / "Meshes" / "Orphan" / "creature.nif").write_bytes(b"mod")
            (data / "Meshes" / "Orphan" / "__folder_managed_by_vortex").write_bytes(b"")
            # The marker in a retained subtree is still needed by Vortex.
            (data / "Mixed" / "protected-custom-file.txt").write_bytes(b"kept")
            (data / "Mixed" / "__folder_managed_by_vortex").write_bytes(b"")
            rules = base / "protect.txt"
            rules.write_text(
                "[skyrimse|steam]\nrequire=SkyrimSE.exe\nrequire=steam_api64.dll\n"
                "keep=SkyrimSE.exe\nkeep=steam_api64.dll\nkeep=Data/Skyrim.esm\n"
                "keep=Data/Mixed/protected-custom-file.txt\n",
                encoding="utf-8",
            )

            plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)
            keep = {item["name"]: item["status"] for item in plan["keep"]}
            delete = {item["name"]: item["status"] for item in plan["delete"]}
            paths = {Path(value) for value in plan["paths_to_trash"]}

            self.assertIn("Data/__folder_managed_by_vortex", keep)
            self.assertIn("Data/Mixed/__folder_managed_by_vortex", keep)
            # Unprotected branches are represented as one atomic folder item;
            # marker files and nested empty folders are intentionally not listed.
            self.assertIn("Data/Meshes", delete)
            self.assertIn(game / "Data" / "Meshes", paths)
            self.assertIn(game / "Data" / "EmptyBranch", paths)
            self.assertNotIn(game / "Data" / "EmptyBranch" / "EmptyChild", paths)
            self.assertIn("Data/EmptyBranch", delete)
            self.assertNotIn("Data/EmptyBranch/EmptyChild", delete)
            self.assertEqual(plan["gamefolder"]["vortex_marker_paths"], [])
            self.assertEqual(len(plan["gamefolder"]["empty_directory_paths"]), 0)

    def test_gamefolder_does_not_remove_vortex_marker_if_keep_rule_matches_marker_itself(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "SkyrimSE"
            (game / "Data").mkdir(parents=True)
            (game / "SkyrimSE.exe").write_bytes(b"exe")
            (game / "steam_api64.dll").write_bytes(b"steam")
            (game / "Data" / "Skyrim.esm").write_bytes(b"master")
            marker = game / "Data" / "__folder_managed_by_vortex"
            marker.write_bytes(b"")
            rules = base / "protect.txt"
            rules.write_text(
                "[skyrimse|steam]\nrequire=SkyrimSE.exe\nrequire=steam_api64.dll\n"
                "keep=SkyrimSE.exe\nkeep=steam_api64.dll\nkeep=Data/Skyrim.esm\n"
                "keep=Data/__folder_managed_by_vortex\n",
                encoding="utf-8",
            )

            plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)
            self.assertIn("Data/__folder_managed_by_vortex", {item["name"] for item in plan["keep"]})
            self.assertNotIn("Data/__folder_managed_by_vortex", {item["name"] for item in plan["delete"]})
            self.assertNotIn(str(marker), plan["paths_to_trash"])

    def test_gamefolder_standalone_rejects_ambiguous_protection_sections(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Game"
            game.mkdir()
            (game / "game.exe").write_bytes(b"exe")
            rules = base / "protect.txt"
            rules.write_text(
                "[game_a|steam]\nrequire=game.exe\nkeep=game.exe\n"
                "[game_b|other]\nrequire=game.exe\nkeep=game.exe\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "matches multiple protection-list sections"):
                cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)


    def test_gamefolder_groups_unprotected_subfolders_as_atomic_trees_without_following_nested_links(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "SkyrimSE"
            (game / "Data" / "OnlyMod" / "textures").mkdir(parents=True)
            (game / "Data" / "Mixed").mkdir()
            (game / "Data" / "WithLink").mkdir()
            (game / "SkyrimSE.exe").write_bytes(b"exe")
            (game / "steam_api64.dll").write_bytes(b"steam")
            (game / "Data" / "Skyrim.esm").write_bytes(b"master")
            (game / "Data" / "OnlyMod" / "plugin.esp").write_bytes(b"mod")
            (game / "Data" / "OnlyMod" / "textures" / "texture.dds").write_bytes(b"tex")
            (game / "Data" / "Mixed" / "unlisted.esp").write_bytes(b"mod")
            (game / "Data" / "Mixed" / "keep.txt").write_bytes(b"keep")
            (game / "Data" / "WithLink" / "unlisted.esp").write_bytes(b"mod")
            outside = base / "outside"
            outside.mkdir()
            (outside / "do-not-touch.txt").write_text("external", encoding="utf-8")
            try:
                (game / "Data" / "WithLink" / "external-link").symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("This platform cannot create a test symlink")
            rules = base / "protect.txt"
            rules.write_text(
                "[skyrimse|steam]\nrequire=SkyrimSE.exe\nrequire=steam_api64.dll\n"
                "keep=SkyrimSE.exe\nkeep=steam_api64.dll\nkeep=Data/Skyrim.esm\n"
                "keep=Data/Mixed/keep.txt\n",
                encoding="utf-8",
            )

            plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)
            paths = {Path(value) for value in plan["paths_to_trash"]}
            self.assertIn(game / "Data" / "OnlyMod", paths)
            self.assertNotIn(game / "Data" / "OnlyMod" / "plugin.esp", paths)
            self.assertIn(game / "Data" / "Mixed" / "unlisted.esp", paths)
            self.assertNotIn(game / "Data" / "Mixed", paths)
            self.assertIn(game / "Data" / "WithLink", paths)
            self.assertNotIn(game / "Data" / "WithLink" / "unlisted.esp", paths)
            self.assertTrue((outside / "do-not-touch.txt").is_file())

    def test_gamefolder_scan_does_not_open_unprotected_subtree(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Game"
            (game / "Data" / "Mods" / "Deep" / "Assets").mkdir(parents=True)
            (game / "game.exe").write_bytes(b"exe")
            (game / "steam_api.dll").write_bytes(b"steam")
            (game / "Data" / "master.esm").write_bytes(b"master")
            (game / "Data" / "Mods" / "Deep" / "Assets" / "mod.bin").write_bytes(b"mod")
            rules = base / "protect.txt"
            rules.write_text(
                "[falloutnv|steam]\nrequire=game.exe\nrequire=steam_api.dll\n"
                "keep=game.exe\nkeep=steam_api.dll\nkeep=Data/master.esm\n",
                encoding="utf-8",
            )

            real_scandir = os.scandir
            scanned: list[Path] = []

            def recording_scandir(path):
                scanned.append(Path(path))
                return real_scandir(path)

            with patch("mo2_vortex_bridge.cleanup.os.scandir", side_effect=recording_scandir):
                plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)

            self.assertEqual(set(scanned), {game, game / "Data"})
            self.assertEqual([item["name"] for item in plan["delete"]], ["Data/Mods"])
            self.assertEqual(plan["gamefolder"]["scan_stats"]["subtrees_pruned"], 1)
            self.assertEqual(plan["gamefolder"]["scan_stats"]["directories_scanned"], 2)

    def test_gamefolder_keeps_protected_directory_as_one_opaque_keep_item(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Game"
            protected = game / "Data" / "Mods" / "ProtectedPack"
            (protected / "Deep" / "Assets").mkdir(parents=True)
            (game / "Data" / "Mods" / "DisposablePack" / "Meshes").mkdir(parents=True)
            (game / "game.exe").write_bytes(b"exe")
            (game / "steam_api.dll").write_bytes(b"steam")
            (game / "Data" / "master.esm").write_bytes(b"master")
            (protected / "Deep" / "Assets" / "keep-me.bin").write_bytes(b"keep")
            (game / "Data" / "Mods" / "DisposablePack" / "Meshes" / "remove-me.bin").write_bytes(b"remove")
            rules = base / "protect.txt"
            rules.write_text(
                "[falloutnv|steam]\nrequire=game.exe\nrequire=steam_api.dll\n"
                "keep=game.exe\nkeep=steam_api.dll\nkeep=Data/master.esm\n"
                "keep=Data/Mods/ProtectedPack\n",
                encoding="utf-8",
            )

            scanned: list[Path] = []
            real_scandir = os.scandir

            def recording_scandir(path):
                scanned.append(Path(path))
                return real_scandir(path)

            with patch("mo2_vortex_bridge.cleanup.os.scandir", side_effect=recording_scandir):
                plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)

            keep_names = {item["name"] for item in plan["keep"]}
            delete_names = {item["name"] for item in plan["delete"]}
            self.assertIn("Data/Mods/ProtectedPack", keep_names)
            self.assertNotIn("Data/Mods/ProtectedPack/Deep/Assets/keep-me.bin", keep_names)
            self.assertIn("Data/Mods/DisposablePack", delete_names)
            self.assertEqual(set(scanned), {game, game / "Data", game / "Data" / "Mods"})

    def test_gamefolder_scan_fingerprint_keeps_opaque_unprotected_tree_as_one_item(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Game"
            (game / "Data" / "Mods").mkdir(parents=True)
            (game / "game.exe").write_bytes(b"exe")
            (game / "steam_api.dll").write_bytes(b"steam")
            (game / "Data" / "master.esm").write_bytes(b"master")
            (game / "Data" / "Mods" / "one.esp").write_bytes(b"one")
            rules = base / "protect.txt"
            rules.write_text(
                "[falloutnv|steam]\nrequire=game.exe\nrequire=steam_api.dll\n"
                "keep=game.exe\nkeep=steam_api.dll\nkeep=Data/master.esm\n",
                encoding="utf-8",
            )
            before = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)
            (game / "Data" / "Mods" / "two.esp").write_bytes(b"two")
            after = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)
            self.assertEqual(before["fingerprint"], after["fingerprint"])
            self.assertEqual(len(before["delete"]), 1)
            self.assertEqual(len(after["delete"]), 1)
            self.assertEqual(after["delete"][0]["name"], "Data/Mods")

    def test_gamefolder_execution_ignores_harmless_directory_timestamp_changes_after_preview(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Game"
            data = game / "Data"
            data.mkdir(parents=True)
            (game / "game.exe").write_bytes(b"exe")
            (game / "steam_api.dll").write_bytes(b"steam")
            (data / "master.esm").write_bytes(b"master")
            (data / "unlisted.esp").write_bytes(b"mod")
            rules = base / "protect.txt"
            rules.write_text(
                "[falloutnv|steam]\nrequire=game.exe\nrequire=steam_api.dll\n"
                "keep=game.exe\nkeep=steam_api.dll\nkeep=Data/master.esm\n",
                encoding="utf-8",
            )
            plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)
            moved: list[str] = []

            # Windows/NTFS can update directory metadata independently of the
            # actual directory entries. This must not invalidate an unchanged preview.
            for directory in (game, data):
                info = directory.stat()
                os.utime(directory, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))

            def fake_recycle(paths, **_kwargs):
                moved.extend(str(path) for path in paths)
                return cleanup.CleanupRecycleOutcome(list(moved))

            with patch("mo2_vortex_bridge.cleanup._send_to_recycle_bin", side_effect=fake_recycle):
                result = cleanup.execute_cleanup_plan(plan)

            self.assertTrue(result["verified"])
            self.assertEqual(moved, [str(data / "unlisted.esp")])

    def test_gamefolder_execution_reconciles_only_previously_planned_paths_that_are_now_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Game"
            data = game / "Data"
            data.mkdir(parents=True)
            (game / "game.exe").write_bytes(b"exe")
            (game / "steam_api.dll").write_bytes(b"steam")
            (data / "master.esm").write_bytes(b"master")
            already_removed = data / "unlisted.ini"
            already_removed.write_bytes(b"mod")
            rules = base / "protect.txt"
            rules.write_text(
                "[falloutnv|steam]\nrequire=game.exe\nrequire=steam_api.dll\n"
                "keep=game.exe\nkeep=steam_api.dll\nkeep=Data/master.esm\n",
                encoding="utf-8",
            )
            plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)
            already_removed.unlink()

            with patch("mo2_vortex_bridge.cleanup._send_to_recycle_bin") as recycle:
                result = cleanup.execute_cleanup_plan(plan)

            recycle.assert_called_once_with([], nested_reparse_checked=True, shell_owner_hwnd=None)
            self.assertTrue(result["verified"])
            self.assertEqual(result["trashed_paths"], [])
            self.assertEqual(result["already_missing_paths"], [str(already_removed)])
            self.assertEqual(result["completed_cleanup_paths"], [str(already_removed)])

    def test_gamefolder_stale_preview_reconciliation_rejects_new_unapproved_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Game"
            data = game / "Data"
            data.mkdir(parents=True)
            (game / "game.exe").write_bytes(b"exe")
            (game / "steam_api.dll").write_bytes(b"steam")
            (data / "master.esm").write_bytes(b"master")
            disappearing = data / "unlisted.ini"
            disappearing.write_bytes(b"mod")
            rules = base / "protect.txt"
            rules.write_text(
                "[falloutnv|steam]\nrequire=game.exe\nrequire=steam_api.dll\n"
                "keep=game.exe\nkeep=steam_api.dll\nkeep=Data/master.esm\n",
                encoding="utf-8",
            )
            plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)
            disappearing.unlink()
            (data / "new-unapproved.ini").write_bytes(b"new")
            fresh = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)

            self.assertIsNone(cleanup._gamefolder_only_planned_delete_roots_disappeared(plan, fresh))

    def test_gamefolder_stale_preview_reconciliation_rejects_changed_protected_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Game"
            data = game / "Data"
            data.mkdir(parents=True)
            (game / "game.exe").write_bytes(b"exe")
            (game / "steam_api.dll").write_bytes(b"steam")
            protected = data / "master.esm"
            protected.write_bytes(b"master")
            disappearing = data / "unlisted.ini"
            disappearing.write_bytes(b"mod")
            rules = base / "protect.txt"
            rules.write_text(
                "[falloutnv|steam]\nrequire=game.exe\nrequire=steam_api.dll\n"
                "keep=game.exe\nkeep=steam_api.dll\nkeep=Data/master.esm\n",
                encoding="utf-8",
            )
            plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)
            disappearing.unlink()
            protected.write_bytes(b"changed protected content")
            fresh = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)

            self.assertIsNone(cleanup._gamefolder_only_planned_delete_roots_disappeared(plan, fresh))

    def test_gamefolder_execution_still_rejects_file_last_write_change_after_preview(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Game"
            data = game / "Data"
            data.mkdir(parents=True)
            (game / "game.exe").write_bytes(b"exe")
            (game / "steam_api.dll").write_bytes(b"steam")
            (data / "master.esm").write_bytes(b"master")
            changing = data / "unlisted.esp"
            changing.write_bytes(b"mod")
            rules = base / "protect.txt"
            rules.write_text(
                "[falloutnv|steam]\nrequire=game.exe\nrequire=steam_api.dll\n"
                "keep=game.exe\nkeep=steam_api.dll\nkeep=Data/master.esm\n",
                encoding="utf-8",
            )
            plan = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)
            info = changing.stat()
            os.utime(changing, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
            with patch("mo2_vortex_bridge.cleanup._send_to_recycle_bin") as recycle:
                with self.assertRaisesRegex(RuntimeError, "game-folder entries, file sizes, or last-write times"):
                    cleanup.execute_cleanup_plan(plan)
                recycle.assert_not_called()

    def test_execution_stops_before_manager_metadata_changes_when_payload_has_nested_link(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = self.make_mo2(base)
            self.add_mod(root, "Linked Mod")
            outside = base / "outside"
            outside.mkdir()
            (outside / "keep.txt").write_text("outside", encoding="utf-8")
            try:
                (root / "mods" / "Linked Mod" / "linked").symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("This platform cannot create a test symlink")
            for profile in ("Profile A", "Profile B"):
                (root / "profiles" / profile / "modlist.txt").write_text("-Linked Mod\n", encoding="utf-8")
            plan = cleanup.build_cleanup_plan("MO2", root, mode="disabled")
            with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"), \
                 patch("mo2_vortex_bridge.cleanup._send_to_recycle_bin") as recycle:
                with self.assertRaisesRegex(ValueError, "symbolic link, junction, or unreadable"):
                    cleanup.execute_cleanup_plan(plan)
            recycle.assert_not_called()
            self.assertEqual((root / "profiles" / "Profile A" / "modlist.txt").read_text(encoding="utf-8"), "-Linked Mod\n")

    def test_leveldb_cleanup_uses_targeted_prefix_iterator_and_preserves_similar_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "state.v2"
            db_path.mkdir()
            exact = b"persistent###mods###game###mod-a"
            descendant = exact + b"###name"
            sibling = b"persistent###mods###game###mod-ab###name"
            unrelated = b"settings###unrelated###value"

            class Batch:
                def __init__(self, data):
                    self.data = data
                def __enter__(self):
                    return self
                def __exit__(self, *_args):
                    return False
                def delete(self, key):
                    self.data.pop(key, None)
                def put(self, key, value):
                    self.data[key] = value

            class TargetedDB:
                def __init__(self):
                    self.data = {exact: b"{}", descendant: b'"A"', sibling: b'"AB"', unrelated: b"true"}
                    self.iterated = []
                def get(self, key):
                    return self.data.get(key)
                def iterator(self, prefix=None):
                    rows = [(key, value) for key, value in self.data.items() if prefix is None or key.startswith(prefix)]
                    self.iterated.extend(key for key, _value in rows)
                    return iter(rows)
                def write_batch(self):
                    return Batch(self.data)
                def close(self):
                    pass

            fake = TargetedDB()
            with VortexLevelDB(db_path, db_factory=lambda *_a, **_k: fake) as db:
                db.write_cleanup_patch({}, [exact.decode("utf-8")])
            self.assertEqual(fake.iterated, [descendant])
            self.assertNotIn(exact, fake.data)
            self.assertNotIn(descendant, fake.data)
            self.assertIn(sibling, fake.data)
            self.assertIn(unrelated, fake.data)

    def _make_gamefolder_mo2(self, base: Path) -> Path:
        root = self.make_mo2(base / "unused")
        return root

    def test_recycle_bin_refuses_mod_directory_with_nested_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            mod = base / "Mod"
            external = base / "External"
            mod.mkdir()
            external.mkdir()
            (external / "keep.txt").write_text("outside", encoding="utf-8")
            try:
                (mod / "linked-data").symlink_to(external, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"Directory symlinks are unavailable in this environment: {exc}")
            with self.assertRaisesRegex(ValueError, "contains a symbolic link or junction"):
                cleanup._send_to_recycle_bin([mod])
            self.assertTrue((external / "keep.txt").is_file())

    def test_gamefolder_requires_exact_store_section_and_identity_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Game"
            game.mkdir()
            (game / "SkyrimSE.exe").write_bytes(b"exe")
            rules = base / "protect.txt"
            rules.write_text("[skyrimse|steam]\nrequire=SkyrimSE.exe\nrequire=steam_api64.dll\nkeep=SkyrimSE.exe\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "No protection-list section"):
                cleanup._gamefolder_plan("skyrimse", "epic", game, rules)
            with self.assertRaisesRegex(ValueError, "required game files"):
                cleanup._gamefolder_plan("skyrimse", "steam", game, rules)


class CleanupVortexTests(unittest.TestCase):
    def test_instance2_app_and_outer_install_roots_auto_resolve_to_vortex_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            outer = base / "Vortex"
            app_root = outer / "Vortex"
            app_root.mkdir(parents=True)
            (app_root / "Vortex.exe").write_bytes(b"fake Vortex executable")
            data_container = outer / "Vortex Data"
            user_data = data_container / "Instance2"
            (user_data / "state.v2").mkdir(parents=True)
            marker = {
                "schemaVersion": 1,
                "instanceName": "Instance2",
                "executable": str(app_root / "Vortex.exe"),
                "userData": str(user_data.resolve()),
                "stagingTemplate": "{USERDATA}/{GAME}/mods",
                "shortcut": str(data_container / "Vortex Instance2.lnk"),
            }
            (data_container / ".mvtb-vortex-instance2.json").write_text(
                json.dumps(marker), encoding="utf-8",
            )

            manager, normalized = cleanup.resolve_cleanup_source("MO2", app_root)
            self.assertEqual(manager, "Vortex")
            self.assertEqual(normalized, user_data.resolve())
            outer_manager, outer_normalized = cleanup.resolve_cleanup_source("MO2", outer)
            self.assertEqual(outer_manager, "Vortex")
            self.assertEqual(outer_normalized, user_data.resolve())

            fake_plan = {
                "manager": "Vortex", "root": str(user_data.resolve()), "game_id": "skyrimse",
                "game_name": "Skyrim Special Edition", "profiles": [],
                "keep": [], "delete": [], "paths_to_trash": [], "vortex_delete_prefixes": [],
                "vortex_patch": {}, "staging_root": "", "download_root": "",
            }
            with patch("mo2_vortex_bridge.cleanup._vortex_plan", return_value=fake_plan) as vortex_plan:
                plan = cleanup.build_cleanup_plan("MO2", app_root, game_id="skyrimse", mode="all")
            self.assertEqual(plan["manager"], "Vortex")
            self.assertEqual(Path(plan["root"]), user_data.resolve())
            vortex_plan.assert_called_once_with(user_data.resolve(), "skyrimse", "all")

            state = {
                "persistent": {
                    "mods": {"skyrimse": {}},
                    "profiles": {"p1": {"id": "p1", "name": "Profile2", "gameId": "skyrimse"}},
                }
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_leveldb_state", return_value=state):
                games = cleanup.list_cleanup_games("MO2", app_root)
            self.assertEqual([item["id"] for item in games], ["skyrimse"])

    def test_vortex_disabled_plan_uses_all_profiles_and_resolved_download_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            user_data = base / "Vortex"
            (user_data / "state.v2").mkdir(parents=True)
            staging = base / "staging"
            downloads = base / "downloads"
            staging.mkdir()
            downloads.mkdir()
            (staging / "active").mkdir()
            (staging / "disabled").mkdir()
            (downloads / "disabled.7z").write_bytes(b"archive")
            state = {
                "persistent": {
                    "mods": {"skyrimse": {
                        "active": {"name": "Active Mod", "version": "1.0", "archiveId": "a"},
                        "disabled": {"name": "Disabled Mod", "version": "2.0", "archiveId": "d"},
                    }},
                    "profiles": {
                        "p1": {"id": "p1", "name": "Profile A", "gameId": "skyrimse",
                               "modState": {"active": {"enabled": True}, "disabled": {"enabled": False}}},
                        "p2": {"id": "p2", "name": "Profile B", "gameId": "skyrimse",
                               "modState": {"active": {"enabled": False}, "disabled": {"enabled": False}}},
                    },
                    "downloads": {"files": {"d": {"localPath": str(downloads / "disabled.7z"), "game": ["skyrimse"]}}},
                },
                "settings": {"mods": {"installPath": {"skyrimse": str(staging)}},
                             "downloads": {"path": str(downloads)}},
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging):
                plan = cleanup.build_cleanup_plan("Vortex", user_data, game_id="skyrimse", mode="disabled")
            self.assertEqual([item["name"] for item in plan["delete"]], ["Disabled Mod"])
            self.assertEqual([item["name"] for item in plan["keep"]], ["Active Mod"])
            self.assertIn(str(downloads), plan["download_root"])
            self.assertIn(str(downloads / "disabled.7z"), plan["paths_to_trash"])
            self.assertIn("persistent###mods###skyrimse###disabled", plan["vortex_delete_prefixes"])
            self.assertIn("persistent###profiles###p1###modState###disabled", plan["vortex_delete_prefixes"])

    def test_vortex_cleanup_accepts_outer_userdata_profile_and_state_v2_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            outer = base / "VortexSE2"
            user_data = outer / "profile"
            (user_data / "state.v2").mkdir(parents=True)
            custom_outer = base / "VortexCustom"
            custom_user_data = custom_outer / "profil"
            (custom_user_data / "state.v2").mkdir(parents=True)
            staging = base / "staging"
            downloads = base / "downloads"
            staging.mkdir()
            downloads.mkdir()
            state = {
                "persistent": {
                    "mods": {"skyrimse": {"mod-a": {"archiveId": "archive-a"}}},
                    "profiles": {"profile-a": {"id": "profile-a", "name": "Default",
                                                   "gameId": "skyrimse", "modState": {}}},
                    "downloads": {"files": {}},
                },
                "settings": {"mods": {"installPath": {"skyrimse": str(staging)}},
                             "downloads": {"path": str(downloads)}},
            }
            for selected, expected_root in (
                (outer, user_data), (user_data, user_data), (user_data / "state.v2", user_data),
                (custom_outer, custom_user_data), (custom_user_data, custom_user_data),
                (custom_user_data / "state.v2", custom_user_data),
            ):
                with self.subTest(selected=str(selected)), \
                     patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                     patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_leveldb_state", return_value=state), \
                     patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging):
                    plan = cleanup.build_cleanup_plan("Vortex", selected, game_id="skyrimse", mode="all")
                    games = cleanup.list_cleanup_games("Vortex", selected)
                    self.assertEqual(Path(plan["root"]), expected_root.resolve())
                    self.assertEqual([item["id"] for item in games], ["skyrimse"])

    def test_vortex_uninstalled_archives_refuses_missing_selected_staging_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            user_data = base / "Vortex" / "profile"
            (user_data / "state.v2").mkdir(parents=True)
            downloads = base / "downloads"
            downloads.mkdir()
            missing_staging = base / "missing-staging"
            state = {
                "persistent": {"mods": {"skyrimse": {"mod-a": {"archiveId": "archive-a"}}},
                               "downloads": {"files": {}}},
                "settings": {"mods": {"installPath": {"skyrimse": str(missing_staging)}},
                             "downloads": {"path": str(downloads)}},
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=missing_staging):
                with self.assertRaisesRegex(ValueError, "staging folder is missing or unsafe"):
                    cleanup.build_cleanup_plan("Vortex", user_data, game_id="skyrimse", mode="uninstalled_archives")

    def test_vortex_uninstalled_archives_only_removes_archives_not_backed_by_live_staging(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            user_data = base / "VortexSE2" / "profile"
            (user_data / "state.v2").mkdir(parents=True)
            staging = base / "staging"
            downloads = base / "downloads"
            staging.mkdir()
            downloads.mkdir()
            (staging / "installed-mod").mkdir()
            installed_archive = downloads / "installed.7z"
            uninstalled_archive = downloads / "uninstalled.zip"
            installed_archive.write_bytes(b"installed")
            uninstalled_archive.write_bytes(b"uninstalled")
            (downloads / "shared.7z").write_bytes(b"shared")
            state = {
                "persistent": {
                    "mods": {"skyrimse": {
                        "installed-mod": {"archiveId": "archive-installed"},
                        "uninstalled-mod": {"archiveId": "archive-uninstalled"},
                    }},
                    "downloads": {"files": {
                        "archive-installed": {"localPath": str(installed_archive), "game": ["skyrimse"],
                                              "modInfo": {"meta": {"fileName": "installed.7z", "fileVersion": "1.0"}}},
                        "archive-uninstalled": {"game": ["skyrimse"],
                                                "modInfo": {"meta": {"fileName": "uninstalled.zip", "fileVersion": "1.0"}}},
                        "archive-shared": {"localPath": str(downloads / "shared.7z"), "game": ["skyrimse", "fallout4"],
                                           "modInfo": {"meta": {"fileName": "shared.7z", "fileVersion": "1.0"}}},
                    }},
                },
                "settings": {"mods": {"installPath": {"skyrimse": str(staging)}},
                             "downloads": {"path": str(downloads)}},
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging):
                plan = cleanup.build_cleanup_plan("Vortex", user_data.parent, game_id="skyrimse", mode="uninstalled_archives")
            self.assertEqual([item["key"] for item in plan["delete"]], ["archive-uninstalled"])
            self.assertEqual(plan["paths_to_trash"], [str(uninstalled_archive)])
            self.assertIn("archive-shared", {item["key"] for item in plan["keep"]})
            self.assertEqual(plan["vortex_delete_prefixes"], [
                "persistent###downloads###files###archive-uninstalled",
            ])
            self.assertEqual({item["key"] for item in plan["keep"]}, {"archive-installed", "archive-shared"})

    def test_vortex_archive_plan_keeps_shared_file_used_by_an_installed_download_record(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            user_data = base / "Vortex" / "profile"
            (user_data / "state.v2").mkdir(parents=True)
            staging = base / "staging"
            downloads = base / "downloads"
            staging.mkdir()
            downloads.mkdir()
            (staging / "installed-mod").mkdir()
            shared = downloads / "shared.7z"
            shared.write_bytes(b"shared")
            state = {
                "persistent": {
                    "mods": {"skyrimse": {
                        "installed-mod": {"archiveId": "archive-installed"},
                        "uninstalled-mod": {"archiveId": "archive-uninstalled"},
                    }},
                    "downloads": {"files": {
                        "archive-installed": {"localPath": str(shared), "game": ["skyrimse"],
                                              "modInfo": {"meta": {"fileName": "shared.7z"}}},
                        "archive-uninstalled": {"localPath": str(shared), "game": ["skyrimse"],
                                                "modInfo": {"meta": {"fileName": "shared.7z"}}},
                    }},
                },
                "settings": {"mods": {"installPath": {"skyrimse": str(staging)}},
                             "downloads": {"path": str(downloads)}},
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging):
                plan = cleanup.build_cleanup_plan("Vortex", user_data, game_id="skyrimse", mode="uninstalled_archives")
            self.assertEqual(plan["paths_to_trash"], [])
            self.assertEqual({item["key"] for item in plan["keep"]}, {"archive-installed", "archive-uninstalled"})

    def test_vortex_disabled_mod_keeps_the_archive_of_another_mod_with_its_own_row(self) -> None:
        for other_key, trashed in (("enabled-mod", False), (None, True)):
            with self.subTest(other=other_key), tempfile.TemporaryDirectory() as temp:
                base = Path(temp)
                user_data = base / "Vortex" / "profile"
                (user_data / "state.v2").mkdir(parents=True)
                staging, downloads = base / "staging", base / "downloads"
                downloads.mkdir()
                archive = downloads / "shared.7z"
                archive.write_bytes(b"shared")
                mods = {"disabled-mod": {"archiveId": "row-1"}}
                if other_key:
                    mods[other_key] = {"archiveId": "row-2"}
                for key in mods:
                    (staging / key).mkdir(parents=True)
                    mods[key].update(id=key, installationPath=key, state="installed")
                state = {
                    "persistent": {
                        "mods": {"skyrimse": mods},
                        "profiles": {"p": {"id": "p", "gameId": "skyrimse", "name": "P",
                                           "modState": {"enabled-mod": {"enabled": True}}}},
                        "downloads": {"files": {row: {"localPath": str(archive), "game": ["skyrimse"]}
                                                for row in ("row-1", "row-2")}},
                    },
                    "settings": {"mods": {"installPath": {"skyrimse": str(staging)}},
                                 "downloads": {"path": str(downloads)}},
                }
                with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                     patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging):
                    plan = cleanup.build_cleanup_plan("Vortex", user_data, game_id="skyrimse", mode="disabled")
                self.assertEqual([item["key"] for item in plan["delete"]], ["disabled-mod"])
                self.assertIn("persistent###downloads###files###row-1", plan["vortex_delete_prefixes"])
                self.assertEqual(str(archive.resolve()) in plan["paths_to_trash"], trashed)

    def test_vortex_uninstalled_archive_execution_removes_only_download_metadata_after_recycle(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            user_data = base / "Vortex" / "profile"
            (user_data / "state.v2").mkdir(parents=True)
            staging = base / "staging"
            downloads = base / "downloads"
            staging.mkdir()
            downloads.mkdir()
            (staging / "installed-mod").mkdir()
            installed_archive = downloads / "installed.7z"
            uninstalled_archive = downloads / "uninstalled.7z"
            installed_archive.write_bytes(b"installed")
            uninstalled_archive.write_bytes(b"uninstalled")
            state = {
                "persistent": {
                    "mods": {"skyrimse": {
                        "installed-mod": {"archiveId": "archive-installed"},
                        "uninstalled-mod": {"archiveId": "archive-uninstalled"},
                    }},
                    "downloads": {"files": {
                        "archive-installed": {"localPath": str(installed_archive), "game": ["skyrimse"],
                                              "modInfo": {"meta": {"fileName": "installed.7z"}}},
                        "archive-uninstalled": {"localPath": str(uninstalled_archive), "game": ["skyrimse"],
                                                "modInfo": {"meta": {"fileName": "uninstalled.7z"}}},
                    }},
                },
                "settings": {"mods": {"installPath": {"skyrimse": str(staging)}},
                             "downloads": {"path": str(downloads)}},
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging):
                plan = cleanup.build_cleanup_plan("Vortex", user_data.parent, game_id="skyrimse", mode="uninstalled_archives")
            calls: list[list[str]] = []

            def fake_write(_root, _patch, prefixes, _logger, db_factory=None):
                calls.append(list(prefixes))
                state["persistent"]["downloads"]["files"].pop("archive-uninstalled", None)
                return 1

            def fake_recycle(paths, **_kwargs):
                return cleanup.CleanupRecycleOutcome(list(paths))

            with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging), \
                 patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.cleanup._send_to_recycle_bin", side_effect=fake_recycle), \
                 patch("mo2_vortex_bridge.vortex_leveldb.write_vortex_leveldb_cleanup", side_effect=fake_write), \
                 patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_leveldb_prefix", side_effect=lambda *_args, **_kwargs: state):
                result = cleanup.execute_cleanup_plan(plan)

            self.assertTrue(result["verified"])
            self.assertEqual(result["archives_removed"], 1)
            self.assertEqual(result["mod_records"], 0)
            self.assertEqual(calls, [["persistent###downloads###files###archive-uninstalled"]])
            self.assertIn("archive-installed", state["persistent"]["downloads"]["files"])
            self.assertNotIn("archive-uninstalled", state["persistent"]["downloads"]["files"])

    def test_vortex_forget_game_plan_queues_game_folder_and_all_known_game_references(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            user_data = base / "Vortex" / "profile"
            (user_data / "state.v2").mkdir(parents=True)
            game_data = user_data / "skyrimse"
            staging = game_data / "mods"  # configured path intentionally missing
            profile_folder = game_data / "profiles" / "profile-skyrim"
            profile_folder.mkdir(parents=True)
            (profile_folder / "plugins.txt").write_bytes(b"plugin-data")
            downloads = base / "downloads"
            downloads.mkdir()
            archive = downloads / "uninstalled.7z"
            archive.write_bytes(b"mod archive")
            game_install = base / "SkyrimInstall"
            game_install.mkdir()
            state = {
                "persistent": {
                    "mods": {"skyrimse": {"missing-mod": {"archiveId": "archive-a"}},
                             "fallout4": {"other-mod": {"archiveId": "archive-other"}}},
                    "profiles": {
                        "profile-skyrim": {"id": "profile-skyrim", "gameId": "skyrimse", "name": "Skyrim"},
                        "profile-fallout": {"id": "profile-fallout", "gameId": "fallout4", "name": "Fallout"},
                    },
                    "downloads": {"files": {
                        "archive-a": {"localPath": str(archive), "game": ["skyrimse"],
                                      "modInfo": {"meta": {"fileName": "uninstalled.7z"}}},
                        "archive-other": {"game": ["fallout4"]},
                    }},
                    "deployment": {"needToDeploy": {"skyrimse": True, "fallout4": True}},
                    "history": {"historyStacks": {"mods": [{"gameId": "skyrimse"}, {"gameId": "fallout4"}]}},
                },
                "settings": {
                    "mods": {"installPath": {"skyrimse": str(staging), "fallout4": str(base / "fallout" )},
                             "activator": {"skyrimse": "hardlink_activator", "fallout4": "hardlink_activator"}},
                    "downloads": {"path": str(downloads)},
                    "profiles": {"lastActiveProfile": {"skyrimse": "profile-skyrim"},
                                 "activeProfileId": "profile-skyrim"},
                    "gameMode": {"discovered": {"skyrimse": {"path": str(game_install)}},
                                 "current": "skyrimse", "hidden": {"skyrimse": True}},
                },
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging):
                plan = cleanup.build_cleanup_plan(
                    "Vortex", user_data.parent, game_id="skyrimse",
                    mode="game_category", forget_game=True,
                )

            self.assertEqual(plan["mode"], "game_category")
            self.assertEqual(plan["summary"]["delete_count"], 1)
            self.assertEqual(plan["summary"]["profile_count"], 1)
            self.assertEqual(plan["vortex_game_category_inventory"]["files"], 1)
            self.assertEqual(plan["vortex_game_category_inventory"]["folders"], 2)
            self.assertEqual(plan["vortex_game_category_inventory"]["bytes"], len(b"plugin-data"))
            self.assertIn("1 files", plan["game_data_delete"][0]["version"])
            self.assertTrue(plan["game_data_delete"][0]["status"].startswith("Game category"))
            self.assertTrue(plan["vortex_forget_game_staging_missing"])
            self.assertTrue(plan["vortex_forget_game_purge_skipped"])
            self.assertTrue(any("Stop Managing Anyway" in value for value in plan["warnings"]))
            self.assertTrue(plan["vortex_forget_game"])
            self.assertEqual(Path(plan["vortex_forget_game_path"]), game_data.resolve())
            self.assertEqual(plan["paths_to_trash"], [str(game_data.resolve())])
            self.assertNotIn(str(archive.resolve()), plan["paths_to_trash"])
            self.assertEqual(plan["vortex_deleted_download_ids"], [])
            self.assertEqual(plan["vortex_archive_cleanup"], {})
            self.assertTrue(archive.is_file(), "game-category deletion must never schedule or remove downloaded archives")
            self.assertIn("persistent###mods###skyrimse", plan["vortex_forget_game_delete_prefixes"])
            self.assertIn("persistent###profiles###profile-skyrim", plan["vortex_forget_game_delete_prefixes"])
            self.assertNotIn("settings###gameMode###discovered###skyrimse", plan["vortex_forget_game_delete_prefixes"])
            self.assertNotIn("settings###gameMode###hidden###skyrimse", plan["vortex_forget_game_delete_prefixes"])
            self.assertIn("settings###mods###installPath###skyrimse", plan["vortex_forget_game_delete_prefixes"])
            self.assertFalse(any("persistent###downloads###files###" in prefix for prefix in plan["vortex_forget_game_delete_prefixes"]))
            self.assertEqual(plan["vortex_game_data_roots"], [str(game_data.resolve())])

    def test_vortex_forget_game_refuses_to_delete_shared_downloads_inside_game_folder(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            user_data = base / "Vortex" / "profile"
            (user_data / "state.v2").mkdir(parents=True)
            game_data = user_data / "skyrimse"
            staging = game_data / "mods"
            staging.mkdir(parents=True)
            downloads = game_data / "downloads"
            downloads.mkdir()
            state = {
                "persistent": {"mods": {"skyrimse": {}}, "downloads": {"files": {}}},
                "settings": {"mods": {"installPath": {"skyrimse": str(staging)}},
                             "downloads": {"path": str(downloads)}},
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging):
                with self.assertRaisesRegex(ValueError, "configured downloads folder is inside"):
                    cleanup.build_cleanup_plan(
                        "Vortex", user_data.parent, game_id="skyrimse",
                        mode="game_category", forget_game=True,
                    )

    def test_vortex_game_category_refuses_when_a_download_record_points_inside_category(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            user_data = base / "Vortex" / "profile"
            (user_data / "state.v2").mkdir(parents=True)
            category = user_data / "skyrimse"
            (category / "cache").mkdir(parents=True)
            archive = category / "cache" / "mod-download.7z"
            archive.write_bytes(b"download archive")
            downloads = base / "shared-downloads"
            downloads.mkdir()
            staging = category / "mods"  # intentionally missing
            state = {
                "persistent": {
                    "mods": {"skyrimse": {}},
                    "downloads": {"files": {
                        "download-in-category": {
                            "localPath": str(archive),
                            "modInfo": {"meta": {"fileName": archive.name}},
                        },
                    }},
                },
                "settings": {
                    "mods": {"installPath": {"skyrimse": str(staging)}},
                    "downloads": {"path": str(downloads)},
                },
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging):
                with self.assertRaisesRegex(ValueError, "download record.*points inside the category folder"):
                    cleanup.build_cleanup_plan(
                        "Vortex", user_data.parent, game_id="skyrimse",
                        mode="game_category", forget_game=True,
                    )
            self.assertTrue(archive.is_file(), "download archives must never be removed with the game category")

    def test_vortex_forget_game_metadata_write_removes_selected_game_but_preserves_other_games(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            state = {
                "persistent": {
                    "mods": {"skyrimse": {"s1": {}}, "fallout4": {"f1": {}}},
                    "profiles": {
                        "p-skyrim": {"id": "p-skyrim", "gameId": "skyrimse"},
                        "p-fallout": {"id": "p-fallout", "gameId": "fallout4"},
                    },
                    "downloads": {"files": {"shared": {"game": ["skyrimse", "fallout4"], "gameId": "skyrimse"}}},
                    "deployment": {"needToDeploy": {"skyrimse": True, "fallout4": True},
                                   "purged": {"skyrimse": True}},
                    "history": {"historyStacks": {"mods": [{"gameId": "skyrimse"}, {"gameId": "fallout4"}]}},
                },
                "settings": {
                    "mods": {"installPath": {"skyrimse": "C:/Vortex/skyrimse/mods", "fallout4": "D:/Vortex/fallout4/mods"},
                             "activator": {"skyrimse": "hardlink", "fallout4": "hardlink"}},
                    "gameMode": {"discovered": {"skyrimse": {"path": "C:/Games/Skyrim"},
                                                   "fallout4": {"path": "C:/Games/Fallout"}},
                                 "hidden": {"skyrimse": True}, "current": "skyrimse"},
                    "profiles": {"lastActiveProfile": {"skyrimse": "p-skyrim", "fallout4": "p-fallout"},
                                 "activeProfileId": "p-skyrim", "nextProfileId": "p-skyrim"},
                },
            }
            prefixes, patch_data, profile_ids = cleanup._vortex_forget_game_database_ops(state, "skyrimse")
            plan = {
                "manager": "Vortex", "mode": "game_category", "root": temp,
                "game_id": "skyrimse", "vortex_forget_game_applied": True,
                "vortex_delete_prefixes": prefixes,
                "vortex_patch": patch_data,
                "vortex_deleted_download_ids": [],
                "vortex_forget_game_profile_ids": profile_ids,
                "vortex_forget_game_discovered_present": True,
                "vortex_forget_game_hidden_present": True,
            }

            def delete_nested(prefix: str) -> None:
                keys = prefix.split("###")
                current = state
                for key in keys[:-1]:
                    if not isinstance(current, dict) or key not in current:
                        return
                    current = current[key]
                if isinstance(current, dict):
                    current.pop(keys[-1], None)

            def merge(target, update):
                for key, value in update.items():
                    if isinstance(value, dict):
                        child = target.setdefault(key, {})
                        if isinstance(child, dict):
                            merge(child, value)
                        else:
                            target[key] = value
                    else:
                        target[key] = value

            def fake_write(_root, write_patch, delete_prefixes, _logger, db_factory=None):
                for prefix in delete_prefixes:
                    delete_nested(prefix)
                merge(state, write_patch)
                return len(delete_prefixes)

            with patch("mo2_vortex_bridge.vortex_leveldb.write_vortex_leveldb_cleanup", side_effect=fake_write), \
                 patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_leveldb_prefix", side_effect=lambda *_args, **_kwargs: state):
                cleanup._apply_cleanup_metadata(plan, logger=__import__("logging").getLogger("test.forget-game"))

            self.assertNotIn("skyrimse", state["persistent"]["mods"])
            self.assertIn("fallout4", state["persistent"]["mods"])
            self.assertNotIn("p-skyrim", state["persistent"]["profiles"])
            self.assertIn("p-fallout", state["persistent"]["profiles"])
            self.assertIn("skyrimse", state["settings"]["gameMode"]["discovered"],
                          "Stop Managing must retain discovery so the game appears under Unmanaged")
            self.assertIn("skyrimse", state["settings"]["gameMode"]["hidden"],
                          "Stop Managing must preserve the user's hidden preference")
            self.assertNotIn("current", state["settings"]["gameMode"])
            self.assertNotIn("skyrimse", state["settings"]["mods"]["installPath"])
            self.assertNotIn("skyrimse", state["settings"]["mods"]["activator"])
            self.assertNotIn("skyrimse", state["settings"]["profiles"]["lastActiveProfile"])
            self.assertNotIn("activeProfileId", state["settings"]["profiles"])
            self.assertNotIn("nextProfileId", state["settings"]["profiles"])
            self.assertEqual(
                state["persistent"]["downloads"]["files"]["shared"],
                {"game": ["skyrimse", "fallout4"], "gameId": "skyrimse"},
                "download metadata must remain byte-for-byte equivalent at the record level for future reinstall discovery",
            )
            self.assertNotIn("skyrimse", state["persistent"]["deployment"]["needToDeploy"])
            self.assertNotIn("skyrimse", state["persistent"]["deployment"]["purged"])
            self.assertEqual(state["persistent"]["history"]["historyStacks"]["mods"], [{"gameId": "fallout4"}])

    def test_vortex_cleanup_game_choices_exclude_discovered_only_games(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp) / "Vortex" / "Vortex Data" / "Instance2"
            (user_data / "state.v2").mkdir(parents=True)
            state = {
                "persistent": {"mods": {}, "profiles": {}},
                "settings": {"gameMode": {"discovered": {
                    "skyrimse": {"path": "C:/Games/Skyrim"},
                    "bladeandsorcery": {"path": "C:/Games/BaS"},
                    "conanexiles": {"path": "C:/Games/Conan"},
                    "oxygennotincluded": {"path": "C:/Games/Oxygen"},
                    "skyrimvr": {"path": "C:/Games/SkyrimVR"},
                }}},
            }
            with patch("mo2_vortex_bridge.cleanup.resolve_cleanup_source", return_value=("Vortex", user_data)), \
                 patch("mo2_vortex_bridge.vortex_files.resolve_vortex_user_data_folder", return_value=user_data), \
                 patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_leveldb_state", return_value=state):
                games = cleanup.list_cleanup_games("Vortex", user_data)
            self.assertEqual(games, [], "a discovered game is not necessarily configured in this Vortex instance")

    def test_vortex_cleanup_game_choices_only_include_instance_managed_games(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp) / "Vortex" / "Vortex Data" / "Instance2"
            (user_data / "state.v2").mkdir(parents=True)
            state = {
                "persistent": {
                    "mods": {"skyrimse": {"mod-a": {}}},
                    "profiles": {
                        "profile-skyrim": {"id": "profile-skyrim", "gameId": "skyrimse", "name": "Default"},
                        "profile-fallout": {"id": "profile-fallout", "gameId": "fallout4", "name": "Default"},
                    },
                },
                "settings": {
                    "gameMode": {"discovered": {
                        "skyrimse": {"path": "C:/Games/Skyrim"},
                        "fallout4": {"path": "C:/Games/Fallout4"},
                        "skyrimvr": {"path": "C:/Games/SkyrimVR"},
                    }},
                    "mods": {"installPath": {"skyrimse": "D:/Vortex/Instance2/skyrimse"}},
                    "profiles": {"lastActiveProfile": {"fallout4": "profile-fallout"}},
                },
            }
            with patch("mo2_vortex_bridge.cleanup.resolve_cleanup_source", return_value=("Vortex", user_data)), \
                 patch("mo2_vortex_bridge.vortex_files.resolve_vortex_user_data_folder", return_value=user_data), \
                 patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_leveldb_state", return_value=state):
                games = cleanup.list_cleanup_games("Vortex", user_data)
            self.assertEqual([item["id"] for item in games], ["fallout4", "skyrimse"])

    def test_vortex_category_permanent_delete_reports_progress_and_does_not_follow_links(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "skyrimse"
            (root / "profiles" / "p1").mkdir(parents=True)
            (root / "profiles" / "p1" / "plugins.txt").write_text("Skyrim.esm\n", encoding="utf-8")
            (root / "userlist.yaml").write_text("rules: []\n", encoding="utf-8")
            inventory = cleanup._scan_vortex_game_category_inventory(root)
            events = []
            stats = cleanup._permanently_delete_vortex_category_paths(
                [str(root)], {str(root): inventory}, lambda *args: events.append(args),
            )
            self.assertFalse(root.exists())
            self.assertEqual(stats["files_removed"], 2)
            self.assertEqual(stats["directories_removed"], 3)
            self.assertEqual(stats["entries_removed"], 5)
            self.assertTrue(any(event[0] == "deleting_game_category" for event in events))
            self.assertEqual(events[-1], ("deleting_game_category", 5, 5))

    def test_vortex_category_permanent_delete_refuses_reparse_points(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "skyrimse"
            root.mkdir()
            outside = base / "outside"
            outside.mkdir()
            (outside / "keep.txt").write_text("keep", encoding="utf-8")
            link = root / "link"
            try:
                link.symlink_to(outside, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlink creation is not supported in this environment")
            with self.assertRaisesRegex(ValueError, "reparse point"):
                cleanup._permanently_delete_vortex_category_paths([str(root)], {})
            self.assertTrue((outside / "keep.txt").is_file())

    def test_vortex_game_category_missing_staging_deletes_payload_before_db_and_preserves_game_downloads(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp) / "Vortex"
            (user_data / "state.v2").mkdir(parents=True)
            category = user_data / "skyrimse"
            profile = category / "profiles" / "profile-1"
            profile.mkdir(parents=True)
            (profile / "plugins.txt").write_text("Skyrim.esm\n", encoding="utf-8")
            archive_root = Path(temp) / "downloads"
            archive_root.mkdir()
            archive = archive_root / "preserved.7z"
            archive.write_bytes(b"archive")
            game = Path(temp) / "SkyrimInstall"
            game.mkdir()
            (game / "deployed-mod-file.txt").write_text("still deployed", encoding="utf-8")
            state = {
                "persistent": {
                    "mods": {"skyrimse": {"mod-a": {}}},
                    "profiles": {"profile-1": {"id": "profile-1", "gameId": "skyrimse"}},
                    "downloads": {"files": {"download-1": {"localPath": str(archive), "game": ["skyrimse"]}}},
                },
                "settings": {
                    "mods": {"installPath": {"skyrimse": str(category / "mods")}},
                    "downloads": {"path": str(archive_root)},
                    "gameMode": {"discovered": {"skyrimse": {"path": str(game)}}, "current": "skyrimse"},
                },
            }
            plan = {
                "manager": "Vortex", "root": str(user_data), "game_id": "skyrimse",
                "game_name": "Skyrim Special Edition", "mode": "game_category",
                "vortex_forget_game": True, "vortex_game_category": True,
                "vortex_forget_game_path": str(category),
                "vortex_game_category_required_paths": [str(category)],
                "vortex_game_data_roots": [str(category)],
                "paths_to_trash": [str(category)],
                "staging_root": str(category / "mods"), "download_root": str(archive_root),
                "game_location": str(game), "vortex_game_category_payload_inventory": {
                    str(category): cleanup._scan_vortex_game_category_inventory(category),
                },
                "vortex_game_category_inventory": cleanup._scan_vortex_game_category_inventory(category),
                "vortex_forget_game_delete_prefixes": [], "vortex_forget_game_patch": {},
                "vortex_forget_game_profile_ids": ["profile-1"],
                "vortex_forget_game_discovered_present": True,
                "vortex_forget_game_hidden_present": False,
                "vortex_forget_game_staging_missing": True,
                "vortex_forget_game_purge_skipped": True,
                "fingerprint": "test-fingerprint", "_payload_safety_issues": [],
                "delete": [], "vortex_delete_prefixes": [], "vortex_patch": {},
                "vortex_deleted_download_ids": [], "vortex_archive_cleanup": {},
            }
            metadata_calls = []
            def apply_metadata(_plan, **_kwargs):
                self.assertTrue(_plan.get("vortex_forget_game_applied"), "Vortex state may only be changed after all payload roots are confirmed absent")
                self.assertFalse(category.exists(), "filesystem removal must complete before Vortex metadata is written")
                self.assertTrue(archive.is_file(), "download archive must remain present")
                self.assertTrue((game / "deployed-mod-file.txt").is_file(), "deployed game files are preserved in Stop Managing Anyway mode")
                metadata_calls.append(True)
                return 1, 4
            progress = []
            with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"),                  patch("mo2_vortex_bridge.cleanup.build_cleanup_plan", return_value=plan),                  patch("mo2_vortex_bridge.cleanup._apply_cleanup_metadata", side_effect=apply_metadata),                  patch("mo2_vortex_bridge.cleanup._send_to_recycle_bin", side_effect=AssertionError("Recycle Bin must not be used for game-category recovery")):
                result = cleanup.execute_cleanup_plan(plan, progress_callback=lambda *args: progress.append(args))
            self.assertEqual(metadata_calls, [True])
            self.assertEqual(result["permanently_deleted_paths"], [str(category)])
            self.assertEqual(result["permanently_deleted_files"], 1)
            self.assertEqual(result["profile_entries_removed"], 1)
            self.assertEqual(result["trashed_paths"], [])
            self.assertTrue(result["vortex_deployed_game_files_preserved"])
            self.assertTrue(archive.is_file())
            self.assertTrue((game / "deployed-mod-file.txt").is_file())
            self.assertIn(("deleting_game_category", 4, 4), progress)

    def test_vortex_game_category_purges_only_manifest_links_before_deleting_staging_and_keeps_downloads(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            user_data = base / "Vortex" / "Instance2"
            (user_data / "state.v2").mkdir(parents=True)
            category = user_data / "skyrimse"
            staging = category / "mods"

            staged_linked = staging / "mod-a" / "meshes" / "linked.nif"
            staged_linked.parent.mkdir(parents=True)
            staged_linked.write_bytes(b"linked source")
            staged_external = staging / "mod-a" / "meshes" / "replaced.nif"
            staged_external.write_bytes(b"original source")
            profile_dir = category / "profiles" / "profile-1"
            profile_dir.mkdir(parents=True)
            (profile_dir / "plugins.txt").write_text("Skyrim.esm\n", encoding="utf-8")

            game = base / "Games" / "Skyrim Special Edition"
            data = game / "Data"
            deployed_linked = data / "meshes" / "linked.nif"
            deployed_linked.parent.mkdir(parents=True)
            try:
                os.link(staged_linked, deployed_linked)
            except OSError as exc:
                self.skipTest(f"hardlink creation not supported: {exc}")
            deployed_external = data / "meshes" / "replaced.nif"
            deployed_external.write_bytes(b"externally replaced file")
            manifest = data / "vortex.deployment.json"
            manifest.write_text(json.dumps({"files": [
                {"source": "mod-a", "relPath": "meshes/linked.nif"},
                {"source": "mod-a", "relPath": "meshes/replaced.nif"},
            ]}), encoding="utf-8")

            downloads = base / "Downloads"
            downloads.mkdir()
            archive = downloads / "mod-a.7z"
            archive.write_bytes(b"archive remains")
            state = {
                "persistent": {
                    "mods": {"skyrimse": {"mod-a": {"name": "Mod A"}}},
                    "profiles": {"profile-1": {"id": "profile-1", "name": "Default", "gameId": "skyrimse"}},
                    "downloads": {"files": {"archive-a": {"localPath": str(archive), "game": ["skyrimse"]}}},
                },
                "settings": {
                    "mods": {"installPath": {"skyrimse": str(staging)}},
                    "downloads": {"path": str(downloads)},
                    "gameMode": {"discovered": {"skyrimse": {"path": str(game)}}},
                },
            }
            metadata_calls: list[dict[str, Any]] = []

            def apply_metadata(_plan, **_kwargs):
                self.assertFalse(category.exists(), "all Vortex user-data roots must be removed before DB updates")
                self.assertFalse(deployed_linked.exists(), "manifest-owned hardlink must be purged first")
                self.assertTrue(deployed_external.is_file(), "externally replaced game file must be preserved")
                self.assertFalse(manifest.exists(), "Vortex deployment manifest must be removed")
                self.assertTrue(archive.is_file(), "download archive must remain available for reinstall")
                self.assertEqual(state["persistent"]["downloads"]["files"]["archive-a"]["game"], ["skyrimse"])
                metadata_calls.append(_plan)
                return 1, 4

            with patch("mo2_vortex_bridge.vortex_files.resolve_vortex_user_data_folder", return_value=user_data), \
                 patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging), \
                 patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"), \
                 patch("mo2_vortex_bridge.cleanup._apply_cleanup_metadata", side_effect=apply_metadata):
                plan = cleanup.build_cleanup_plan(
                    "Vortex", user_data, game_id="skyrimse", mode="game_category", forget_game=True,
                )
                self.assertEqual(plan["vortex_game_category_deployment_purge"]["unlink_count"], 1)
                self.assertEqual(plan["vortex_game_category_deployment_purge"]["external_count"], 1)
                result = cleanup.execute_cleanup_plan(plan)

            self.assertEqual(len(metadata_calls), 1)
            self.assertEqual(result["vortex_deployed_game_files_unlinked"], 1)
            self.assertEqual(result["vortex_deployed_game_files_external_preserved"], 1)
            self.assertTrue(result["vortex_deployed_game_files_preserved"])
            self.assertTrue(result["vortex_deployment_manifest_removed"])
            self.assertTrue(archive.is_file())
            self.assertTrue(deployed_external.is_file())

    def test_vortex_manifest_purge_uses_single_tree_indexes_and_file_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Game"
            deployment_root = game / "Data"
            staging = base / "Vortex" / "mods"
            deployment_root.mkdir(parents=True)
            rows = []
            file_count = 96
            for index in range(file_count):
                mod_id = f"mod-{index % 12:02d}"
                relative = Path("meshes") / f"group-{index % 4:02d}" / f"asset-{index:04d}.bin"
                source = staging / mod_id / relative
                target = deployment_root / relative
                source.parent.mkdir(parents=True, exist_ok=True)
                target.parent.mkdir(parents=True, exist_ok=True)
                source.write_bytes(f"payload-{index}".encode("ascii"))
                try:
                    os.link(source, target)
                except OSError as exc:
                    self.skipTest(f"hardlink creation not supported: {exc}")
                if not source.stat().st_ino:
                    self.skipTest("filesystem does not expose file IDs through st_ino")
                rows.append({"source": mod_id, "relPath": relative.as_posix()})

            (deployment_root / "vortex.deployment.json").write_text(
                json.dumps({"files": rows}), encoding="utf-8",
            )
            with patch(
                "mo2_vortex_bridge.cleanup._vortex_path_reparse_component",
                side_effect=AssertionError("per-entry ancestor lstat traversal must not run"),
            ), patch(
                "mo2_vortex_bridge.cleanup.os.path.samefile",
                side_effect=AssertionError("regular hardlink identity must use indexed st_dev/st_ino"),
            ):
                plan = cleanup._build_vortex_deployment_purge_plan(game, staging)

            self.assertEqual(plan["status"], "ready")
            self.assertEqual(plan["file_count"], file_count)
            self.assertEqual(plan["unlink_count"], file_count)
            phases = {item["phase"]: item for item in plan["phase_timings"]}
            self.assertIn("deployment_staging_index", phases)
            self.assertIn("deployment_target_index", phases)
            self.assertIn("deployment_identity_match", phases)
            self.assertEqual(phases["deployment_staging_index"]["counts"]["indexed_files"], file_count)
            self.assertEqual(phases["deployment_target_index"]["counts"]["indexed_files"], file_count)
            self.assertEqual(phases["deployment_identity_match"]["counts"]["unlink"], file_count)

            # A changed timestamp is not a changed file: the preview stays valid.
            touched = deployment_root / "meshes" / "group-01" / "asset-0001.bin"
            os.utime(touched, (1_000_000_000, 1_000_000_000))
            again = cleanup._build_vortex_deployment_purge_plan(game, staging)
            self.assertEqual(again["fingerprint"], plan["fingerprint"])
            # A replaced file is one, and it is no longer removed.
            touched.unlink()
            touched.write_bytes(b"payload-1")
            replaced = cleanup._build_vortex_deployment_purge_plan(game, staging)
            self.assertNotEqual(replaced["fingerprint"], plan["fingerprint"])
            self.assertEqual(replaced["unlink_count"], file_count - 1)

    def test_vortex_manifest_purge_fingerprint_ignores_symlink_metadata_but_tracks_target_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Game"
            deployment_root = game / "Data"
            staging = base / "Vortex" / "mods"
            deployment_root.mkdir(parents=True)

            source = staging / "mod-a" / "meshes" / "asset.nif"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"staged source")
            other_source = staging / "mod-b" / "meshes" / "asset.nif"
            other_source.parent.mkdir(parents=True)
            other_source.write_bytes(b"different staged source")

            deployed = deployment_root / "meshes" / "asset.nif"
            deployed.parent.mkdir(parents=True)
            try:
                deployed.symlink_to(source)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"file symlink creation is unavailable: {exc}")

            manifest = deployment_root / "vortex.deployment.json"
            manifest.write_text(
                json.dumps({"files": [{"source": "mod-a", "relPath": "meshes/asset.nif"}]}),
                encoding="utf-8",
            )
            preview = cleanup._build_vortex_deployment_purge_plan(game, staging)
            self.assertEqual(preview["unlink_count"], 1)

            link_info = deployed.lstat()
            try:
                os.utime(
                    deployed,
                    ns=(link_info.st_atime_ns, link_info.st_mtime_ns + 5_000_000_000),
                    follow_symlinks=False,
                )
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink metadata updates are unavailable: {exc}")

            metadata_touched = cleanup._build_vortex_deployment_purge_plan(game, staging)
            self.assertEqual(
                metadata_touched["fingerprint"], preview["fingerprint"],
                "touching only the deployment symlink metadata must not stale the cleanup preview",
            )
            self.assertEqual(metadata_touched["unlink_count"], 1)

            deployed.unlink()
            deployed.symlink_to(other_source)
            replaced = cleanup._build_vortex_deployment_purge_plan(game, staging)
            self.assertEqual(replaced["unlink_count"], 0)
            self.assertEqual(replaced["external_count"], 1)
            self.assertNotEqual(
                replaced["fingerprint"], preview["fingerprint"],
                "a symlink retargeted to a different file must invalidate the preview and be preserved",
            )

    def test_vortex_manifest_index_refuses_symlink_parent_components(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Game"
            deployment_root = game / "Data"
            staging = base / "Vortex" / "mods"
            outside = base / "outside"
            deployment_root.mkdir(parents=True)
            outside.mkdir()
            (outside / "asset.bin").write_bytes(b"outside source")
            (staging / "mod-a").mkdir(parents=True)
            try:
                (staging / "mod-a" / "redirect").symlink_to(outside, target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"directory symlinks are unavailable: {exc}")
            deployed = deployment_root / "meshes" / "asset.bin"
            deployed.parent.mkdir(parents=True)
            deployed.write_bytes(b"deployed file")
            (deployment_root / "vortex.deployment.json").write_text(
                json.dumps({"files": [{"source": "mod-a/redirect", "relPath": "meshes/asset.bin"}]}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "symlink, junction, or non-directory parent"):
                cleanup._build_vortex_deployment_purge_plan(game, staging)
            self.assertTrue(deployed.is_file(), "unsafe manifest paths must never authorize unlinking")
            self.assertTrue((outside / "asset.bin").is_file())

    def test_vortex_game_category_plans_manifest_purge_when_staging_folder_is_present(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp) / "Vortex"
            (user_data / "state.v2").mkdir(parents=True)
            category = user_data / "skyrimse"
            staging = category / "mods"
            staged_file = staging / "mod-a" / "meshes" / "a.nif"
            staged_file.parent.mkdir(parents=True)
            staged_file.write_bytes(b"mod payload")
            game = Path(temp) / "SkyrimInstall"
            deployed_file = game / "Data" / "meshes" / "a.nif"
            deployed_file.parent.mkdir(parents=True)
            try:
                os.link(staged_file, deployed_file)
            except OSError as exc:
                self.skipTest(f"hardlink creation not supported: {exc}")
            manifest = game / "Data" / "vortex.deployment.json"
            manifest.write_text(json.dumps({"files": [{"source": "mod-a", "relPath": "meshes/a.nif"}]}), encoding="utf-8")
            state = {
                "persistent": {"mods": {"skyrimse": {"mod-a": {}}}},
                "settings": {
                    "mods": {"installPath": {"skyrimse": str(staging)}},
                    "gameMode": {"discovered": {"skyrimse": {"path": str(game)}}},
                },
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_files.resolve_vortex_user_data_folder", return_value=user_data), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging):
                plan = cleanup.build_cleanup_plan(
                    "Vortex", user_data, game_id="skyrimse", mode="game_category", forget_game=True,
                )
            self.assertFalse(plan["vortex_forget_game_staging_missing"])
            self.assertFalse(plan["vortex_forget_game_purge_skipped"])
            self.assertEqual(plan["vortex_game_category_deployment_purge"]["status"], "ready")
            self.assertEqual(plan["vortex_game_category_deployment_purge"]["unlink_count"], 1)
            self.assertTrue(deployed_file.exists())

    def test_vortex_game_category_uses_stop_managing_anyway_when_manifest_is_missing_with_registered_mods(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp) / "Vortex"
            (user_data / "state.v2").mkdir(parents=True)
            category = user_data / "skyrimse"
            staging = category / "mods"
            staged_file = staging / "mod-a" / "payload.bin"
            staged_file.parent.mkdir(parents=True)
            staged_file.write_bytes(b"staged mod payload")
            game = Path(temp) / "SkyrimInstall"
            deployed_file = game / "Data" / "meshes" / "deployed-without-manifest.nif"
            deployed_file.parent.mkdir(parents=True)
            deployed_file.write_bytes(b"unknown deployed payload")
            state = {
                "persistent": {"mods": {"skyrimse": {"mod-a": {}}}},
                "settings": {
                    "mods": {"installPath": {"skyrimse": str(staging)}},
                    "gameMode": {"discovered": {"skyrimse": {"path": str(game)}}},
                },
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_files.resolve_vortex_user_data_folder", return_value=user_data), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging):
                plan = cleanup.build_cleanup_plan(
                    "Vortex", user_data, game_id="skyrimse", mode="game_category", forget_game=True,
                )
            self.assertFalse(plan["vortex_forget_game_staging_missing"])
            self.assertTrue(plan["vortex_forget_game_purge_skipped"])
            self.assertEqual(
                plan["vortex_game_category_deployment_purge"]["status"],
                "skipped_no_manifest_stop_managing_anyway",
            )
            self.assertTrue(any("no deployment manifest is available" in value for value in plan["warnings"]))
            self.assertEqual(plan["vortex_game_category_registered_mods"], 1)
            self.assertIn(str(category), plan["paths_to_trash"])
            self.assertTrue(deployed_file.is_file(), "game-installation files must be preserved without a manifest")

    def test_vortex_game_category_no_manifest_deletes_vortex_category_but_preserves_game_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp) / "Vortex"
            (user_data / "state.v2").mkdir(parents=True)
            category = user_data / "skyrimse"
            staging = category / "mods"
            staged_file = staging / "mod-a" / "payload.bin"
            staged_file.parent.mkdir(parents=True)
            staged_file.write_bytes(b"staged mod payload")
            game = Path(temp) / "SkyrimInstall"
            deployed_file = game / "Data" / "meshes" / "deployed-without-manifest.nif"
            deployed_file.parent.mkdir(parents=True)
            deployed_file.write_bytes(b"unknown deployed payload")
            downloads = Path(temp) / "downloads"
            downloads.mkdir()
            archive = downloads / "mod-a.7z"
            archive.write_bytes(b"download archive")
            state = {
                "persistent": {
                    "mods": {"skyrimse": {"mod-a": {}}},
                    "profiles": {"profile-1": {"id": "profile-1", "gameId": "skyrimse"}},
                    "downloads": {"files": {"download-1": {"localPath": str(archive), "game": ["skyrimse"]}}},
                },
                "settings": {
                    "mods": {"installPath": {"skyrimse": str(staging)}},
                    "downloads": {"path": str(downloads)},
                    "gameMode": {"discovered": {"skyrimse": {"path": str(game)}}, "current": "skyrimse"},
                },
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_files.resolve_vortex_user_data_folder", return_value=user_data), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging):
                plan = cleanup.build_cleanup_plan(
                    "Vortex", user_data, game_id="skyrimse", mode="game_category", forget_game=True,
                )

            def apply_metadata(_plan, **_kwargs):
                self.assertFalse(category.exists(), "Vortex category must be deleted before the database commit")
                self.assertTrue(deployed_file.is_file(), "unknown deployed game files must not be changed")
                self.assertTrue(archive.is_file(), "download archives must be preserved")
                self.assertEqual(_plan.get("vortex_forget_game_deployment_status"), "skipped_no_manifest_stop_managing_anyway")
                self.assertTrue(_plan.get("vortex_forget_game_applied"))
                return 1, 4

            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_files.resolve_vortex_user_data_folder", return_value=user_data), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging), \
                 patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"), \
                 patch("mo2_vortex_bridge.cleanup._apply_cleanup_metadata", side_effect=apply_metadata):
                result = cleanup.execute_cleanup_plan(plan)

            self.assertFalse(category.exists())
            self.assertTrue(deployed_file.is_file())
            self.assertTrue(archive.is_file())
            self.assertTrue(result["vortex_deployed_game_files_preserved"])
            self.assertEqual(result["vortex_deployed_game_files_unlinked"], 0)
            self.assertEqual(result["profile_entries_removed"], 1)

    def test_vortex_game_category_refuses_when_staging_path_cannot_be_resolved(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp) / "Vortex"
            (user_data / "state.v2").mkdir(parents=True)
            category = user_data / "skyrimse"
            category.mkdir(parents=True)
            state = {"persistent": {"mods": {"skyrimse": {}}}, "settings": {"mods": {}}}
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", side_effect=RuntimeError("invalid installPath")):
                with self.assertRaisesRegex(ValueError, "Could not safely determine whether the Vortex staging folder exists"):
                    cleanup.build_cleanup_plan(
                        "Vortex", user_data.parent, game_id="skyrimse",
                        mode="game_category", forget_game=True,
                    )
            self.assertTrue(category.exists(), "unresolved staging configuration must fail closed before deleting anything")

    def test_stop_managing_metadata_is_only_applied_after_all_payload_roots_are_deleted(self) -> None:
        game_folder = "/tmp/vortex-user-data/skyrimse"
        external_saves = "/tmp/user-profile-saves/skyrimse-profile"
        plan = {
            "manager": "Vortex", "mode": "game_category", "vortex_forget_game": True,
            "vortex_game_category": True,
            "vortex_forget_game_path": game_folder,
            "vortex_game_category_required_paths": [game_folder, external_saves],
            "vortex_forget_game_delete_prefixes": ["persistent###mods###skyrimse"],
            "vortex_forget_game_patch": {"persistent": {"history": {"historyStacks": {"mods": []}}}},
            "vortex_archive_cleanup": {}, "delete": [], "vortex_delete_prefixes": [],
            "vortex_deleted_download_ids": [],
        }
        category_only = cleanup._cleanup_plan_for_confirmed_paths(plan, [game_folder])
        self.assertFalse(category_only["vortex_forget_game_applied"])
        self.assertEqual(category_only["vortex_delete_prefixes"], [])
        all_roots = cleanup._cleanup_plan_for_confirmed_paths(plan, [game_folder, external_saves])
        self.assertTrue(all_roots["vortex_forget_game_applied"])
        self.assertIn("persistent###mods###skyrimse", all_roots["vortex_delete_prefixes"])
        self.assertEqual(all_roots["vortex_patch"], plan["vortex_forget_game_patch"])

    def test_grouped_historical_vortex_profiles_keep_their_real_leveldb_prefix(self) -> None:
        state = {
            "persistent": {
                "profiles": {
                    "skyrimse": {
                        "profile-1": {"id": "profile-1", "name": "Grouped Profile",
                                      "modState": {"disabled": {"enabled": False}}}
                    }
                }
            }
        }
        entries = cleanup._vortex_game_profile_entries(state, "skyrimse")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["id"], "profile-1")
        self.assertEqual(
            entries[0]["prefix"],
            "persistent###profiles###skyrimse###profile-1",
        )

    def test_leveldb_prefix_deletion_does_not_match_a_longer_mod_key(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "state.v2"
            db_path.mkdir()
            initial = {
                b"persistent###mods###skyrimse###mod-a###name": b'"A"',
                b"persistent###mods###skyrimse###mod-ab###name": b'"AB"',
                b"persistent###profiles###p1###modState###mod-a###enabled": b"true",
                b"persistent###profiles###p1###modState###mod-ab###enabled": b"false",
            }

            class Batch:
                def __init__(self, data):
                    self.data = data
                def __enter__(self):
                    return self
                def __exit__(self, *_args):
                    return False
                def delete(self, key):
                    self.data.pop(key, None)
                def put(self, key, value):
                    self.data[key] = value

            class FakeDB:
                def __init__(self, data):
                    self.data = data
                def iterator(self, **_kwargs):
                    return iter(list(self.data.items()))
                def write_batch(self):
                    return Batch(self.data)
                def close(self):
                    pass

            fake = FakeDB(dict(initial))
            def factory(_path, **_kwargs):
                return fake

            with VortexLevelDB(db_path, db_factory=factory) as db:
                db.write_cleanup_patch({}, [
                    "persistent###mods###skyrimse###mod-a",
                    "persistent###profiles###p1###modState###mod-a",
                ])
            self.assertNotIn(b"persistent###mods###skyrimse###mod-a###name", fake.data)
            self.assertNotIn(b"persistent###profiles###p1###modState###mod-a###enabled", fake.data)
            self.assertIn(b"persistent###mods###skyrimse###mod-ab###name", fake.data)
            self.assertIn(b"persistent###profiles###p1###modState###mod-ab###enabled", fake.data)


    def test_vortex_cleanup_rejects_game_ids_that_could_escape_game_userdata_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch("mo2_vortex_bridge.vortex_files.resolve_vortex_user_data_folder", return_value=root):
                for unsafe in ("..", "../outside", r"..\outside", ""):
                    with self.subTest(game_id=unsafe), self.assertRaisesRegex(ValueError, "Unsafe Vortex game ID"):
                        cleanup._vortex_plan(root, unsafe, "all")

    def test_vortex_full_game_cleanup_plans_profiles_game_data_and_profile_saves_but_protects_install_staging_and_downloads(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            user_data = base / "Vortex" / "profile"
            (user_data / "state.v2").mkdir(parents=True)
            game_data = user_data / "skyrimse"
            profile_folder = game_data / "profiles" / "profile-a"
            profile_folder.mkdir(parents=True)
            (profile_folder / "plugins.txt").write_text("+Skyrim.esm\n", encoding="utf-8")
            (game_data / "userlist.yaml").write_text("rules: []\n", encoding="utf-8")
            (game_data / "cache").mkdir()
            (game_data / "cache" / "metadata.json").write_text("{}", encoding="utf-8")
            staging = game_data / "mods"
            (staging / "mod-a").mkdir(parents=True)
            (staging / "mod-a" / "payload.txt").write_text("mod", encoding="utf-8")
            (staging / "__folder_managed_by_vortex").write_text("managed", encoding="utf-8")
            (staging / "orphan-mod" / "nested").mkdir(parents=True)
            (staging / "orphan-mod" / "nested" / "stale.txt").write_text("orphan", encoding="utf-8")
            (staging / "orphan-metadata.json").write_text("{}", encoding="utf-8")
            backup_dir = user_data / "temp" / "state_backups_full"
            backup_dir.mkdir(parents=True)
            snapshot = {
                "persistent": {
                    "mods": {"skyrimse": {"old-mod": {}}, "fallout4": {"f4-mod": {}}},
                    "profiles": {
                        "profile-skyrim": {"id": "profile-skyrim", "gameId": "skyrimse"},
                        "profile-f4": {"id": "profile-f4", "gameId": "fallout4"},
                    },
                    "downloads": {"files": {"archive-a": {"localPath": "shared.7z"}}},
                    "deployment": {"needToDeploy": {"skyrimse": True, "fallout4": False},
                                   "purged": {"skyrimse": False, "fallout4": True}},
                    "history": {"historyStacks": {"mods": [
                        {"gameId": "skyrimse", "type": "did-deploy"},
                        {"gameId": "fallout4", "type": "did-deploy"},
                    ]}},
                },
                "settings": {
                    "profiles": {"activeProfileId": "profile-skyrim",
                                 "lastActiveProfile": {"skyrimse": "profile-skyrim", "fallout4": "profile-f4"}},
                    "mods": {"activator": {"skyrimse": "hardlink_activator"}},
                    "gameMode": {"discovered": {"skyrimse": {"path": "C:/Games/Skyrim"}}},
                },
            }
            (backup_dir / "manual.json").write_text(json.dumps(snapshot), encoding="utf-8")
            downloads = base / "Downloads"
            downloads.mkdir()
            archive = downloads / "mod-a.7z"
            archive.write_bytes(b"archive")
            game_install = base / "Games" / "Skyrim Special Edition"
            game_install.mkdir(parents=True)
            (game_install / "SkyrimSE.exe").write_bytes(b"exe")
            profile_saves = base / "Documents" / "My Games" / "Skyrim Special Edition" / "Saves" / "profile-a"
            profile_saves.mkdir(parents=True)
            (profile_saves / "save.ess").write_bytes(b"save")

            state = {
                "persistent": {
                    "mods": {"skyrimse": {"mod-a": {"name": "Mod A", "archiveId": "archive-a"}}},
                    "profiles": {
                        "profile-a": {"id": "profile-a", "name": "Profile A", "gameId": "skyrimse",
                                      "modState": {"mod-a": {"enabled": True}}},
                        "profile-f4": {"id": "profile-f4", "name": "Fallout Profile", "gameId": "fallout4"},
                    },
                    "downloads": {"files": {"archive-a": {"localPath": str(archive), "game": ["skyrimse"]}}},
                    "deployment": {"needToDeploy": {"skyrimse": False, "fallout4": True},
                                   "purged": {"skyrimse": False, "fallout4": True}},
                    "history": {"historyStacks": {"mods": [
                        {"gameId": "skyrimse", "type": "did-deploy"},
                        {"gameId": "fallout4", "type": "did-deploy"},
                    ]}},
                },
                "settings": {
                    "mods": {"installPath": {"skyrimse": str(staging)}},
                    "downloads": {"path": str(downloads)},
                    "gameMode": {"discovered": {"skyrimse": {"path": str(game_install)}}},
                    "profiles": {"activeProfileId": "profile-a",
                                 "lastActiveProfile": {"skyrimse": "profile-a", "fallout4": "profile-f4"}},
                },
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging), \
                 patch("mo2_vortex_bridge.profile_data.resolve_vortex_profile_save_dir",
                       side_effect=lambda _game, _name, profile_id, profile_dir=None:
                       profile_saves if profile_id == "profile-a" else None):
                plan = cleanup._vortex_plan(user_data, "skyrimse", "all")

            planned_paths = {Path(value).resolve() for value in plan["paths_to_trash"]}
            self.assertEqual(planned_paths, {
                (staging / "mod-a").resolve(),
                (staging / "orphan-mod").resolve(),
                (staging / "orphan-metadata.json").resolve(),
                (game_data / "profiles").resolve(),
                (game_data / "cache").resolve(),
                (game_data / "userlist.yaml").resolve(),
                profile_saves.resolve(),
            })
            self.assertNotIn(staging.resolve(), planned_paths)
            self.assertNotIn((staging / "__folder_managed_by_vortex").resolve(), planned_paths)
            self.assertNotIn(downloads.resolve(), planned_paths)
            self.assertNotIn(game_install.resolve(), planned_paths)
            self.assertTrue(any(item.get("name") == "orphan-mod" for item in plan["game_data_delete"]))
            self.assertTrue(any(item.get("name") == "orphan-metadata.json" for item in plan["game_data_delete"]))
            self.assertTrue(any(item.get("name") == "__folder_managed_by_vortex" for item in plan["game_data_keep"]))
            self.assertEqual(len(plan["vortex_snapshot_rewrites"]), 1)
            self.assertEqual(Path(plan["vortex_snapshot_rewrites"][0]["path"]), backup_dir / "manual.json")
            self.assertTrue(any(item.get("name") == "manual.json" for item in plan["game_data_keep"]))
            self.assertTrue(any("Purge Mods" in warning for warning in plan["warnings"]))
            self.assertIn(str(staging), plan["vortex_protected_paths"])
            self.assertIn(str(downloads.resolve()), plan["vortex_protected_paths"])
            self.assertIn(str(game_install.resolve()), plan["vortex_protected_paths"])
            self.assertEqual({item["id"] for item in plan["profiles"]}, {"profile-a"})
            self.assertIn("persistent###mods###skyrimse", plan["vortex_full_reset_prefixes"])
            self.assertIn("persistent###profiles###profile-a", plan["vortex_full_reset_prefixes"])
            self.assertIn("settings###profiles###lastActiveProfile###skyrimse", plan["vortex_full_reset_prefixes"])
            self.assertIn("settings###profiles###activeProfileId", plan["vortex_full_reset_prefixes"])
            self.assertNotIn("settings###profiles###lastActiveProfile###fallout4", plan["vortex_full_reset_prefixes"])
            self.assertIn("persistent###deployment###needToDeploy###skyrimse", plan["vortex_full_reset_prefixes"])
            self.assertIn("persistent###deployment###purged###skyrimse", plan["vortex_full_reset_prefixes"])
            self.assertEqual(plan["vortex_full_reset_patch"]["persistent"]["deployment"]["needToDeploy"],
                             {"fallout4": True})
            self.assertEqual(plan["vortex_full_reset_patch"]["persistent"]["history"]["historyStacks"]["mods"],
                             [{"gameId": "fallout4", "type": "did-deploy"}])
            self.assertTrue(any("Purge Mods" in warning for warning in plan["warnings"]))
            self.assertFalse(any("downloads" in prefix for prefix in plan["vortex_full_reset_prefixes"]))
            self.assertEqual(plan["vortex_deleted_download_ids"], [])

    def test_vortex_full_game_partial_abort_keeps_profile_records_until_all_game_data_is_confirmed(self) -> None:
        mod_a = str(Path("/tmp/staging/mod-a"))
        mod_b = str(Path("/tmp/staging/mod-b"))
        profile_data = str(Path("/tmp/Vortex/skyrimse/profiles"))
        game_config = str(Path("/tmp/Vortex/skyrimse/userlist.yaml"))
        orphan_staging_payload = str(Path("/tmp/Vortex/skyrimse/mods/orphan"))
        plan = {
            "manager": "Vortex", "mode": "all", "game_id": "skyrimse",
            "delete": [{"key": "mod-a", "path": mod_a}, {"key": "mod-b", "path": mod_b}],
            "vortex_partial_cleanup": {
                "mod-a": {"path": mod_a, "mod_prefix": "persistent###mods###skyrimse###mod-a",
                           "profile_prefixes": ["persistent###profiles###profile-a###modState###mod-a"]},
                "mod-b": {"path": mod_b, "mod_prefix": "persistent###mods###skyrimse###mod-b",
                           "profile_prefixes": ["persistent###profiles###profile-a###modState###mod-b"]},
            },
            "vortex_game_data_paths": [profile_data, game_config, orphan_staging_payload],
            "vortex_staging_payload_paths": [orphan_staging_payload],
            "vortex_full_reset_profile_prefixes": ["persistent###profiles###profile-a"],
            "vortex_full_reset_settings_prefixes": ["settings###profiles###lastActiveProfile###skyrimse"],
            "vortex_full_reset_mod_prefix": "persistent###mods###skyrimse",
            "vortex_rules_source": {},
            "vortex_snapshot_rewrites": [{"path": "/tmp/manual.json", "sha256": "abc"}],
            "vortex_full_reset_patch": {"persistent": {"deployment": {"needToDeploy": {}}}},
        }
        partial = cleanup._cleanup_plan_for_confirmed_paths(plan, [mod_a, mod_b, profile_data])
        self.assertTrue(partial["vortex_mods_reset_complete"])
        self.assertFalse(partial["vortex_profiles_reset"])
        self.assertFalse(partial["vortex_full_game_reset"])
        self.assertIn("persistent###mods###skyrimse", partial["vortex_delete_prefixes"])
        self.assertNotIn("persistent###profiles###profile-a", partial["vortex_delete_prefixes"])
        self.assertNotIn("settings###profiles###lastActiveProfile###skyrimse", partial["vortex_delete_prefixes"])
        self.assertEqual(partial["vortex_snapshot_rewrites"], [])
        self.assertNotIn("deployment", partial["vortex_patch"].get("persistent", {}))
        staging_partial = cleanup._cleanup_plan_for_confirmed_paths(
            plan, [mod_a, mod_b, profile_data, game_config],
        )
        self.assertFalse(staging_partial["vortex_full_game_reset"])
        self.assertEqual(staging_partial["vortex_snapshot_rewrites"], [])

        completed = cleanup._cleanup_plan_for_confirmed_paths(
            plan, [mod_a, mod_b, profile_data, game_config, orphan_staging_payload],
        )
        self.assertTrue(completed["vortex_mods_reset_complete"])
        self.assertTrue(completed["vortex_profiles_reset"])
        self.assertTrue(completed["vortex_full_game_reset"])
        self.assertIn("persistent###profiles###profile-a", completed["vortex_delete_prefixes"])
        self.assertIn("settings###profiles###lastActiveProfile###skyrimse", completed["vortex_delete_prefixes"])
        self.assertEqual(completed["vortex_snapshot_rewrites"], plan["vortex_snapshot_rewrites"])
        self.assertIn("deployment", completed["vortex_patch"].get("persistent", {}))
        self.assertEqual(completed["vortex_deleted_download_ids"], [])

    def test_vortex_full_game_plan_can_reset_database_profiles_when_no_filesystem_payload_remains(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            user_data = base / "Vortex" / "profile"
            (user_data / "state.v2").mkdir(parents=True)
            staging = base / "staging"
            staging.mkdir()
            downloads = base / "downloads"
            downloads.mkdir()
            state = {
                "persistent": {
                    "mods": {"skyrimse": {}},
                    "profiles": {"profile-a": {"id": "profile-a", "name": "Profile A", "gameId": "skyrimse"}},
                    "downloads": {"files": {}},
                },
                "settings": {
                    "mods": {"installPath": {"skyrimse": str(staging)}},
                    "downloads": {"path": str(downloads)},
                    "profiles": {"activeProfileId": "profile-a", "nextProfileId": "profile-a",
                                 "lastActiveProfile": {"skyrimse": "profile-a"}},
                },
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging), \
                 patch("mo2_vortex_bridge.profile_data.resolve_vortex_profile_save_dir", return_value=None):
                plan = cleanup._vortex_plan(user_data, "skyrimse", "all")
            self.assertEqual(plan["paths_to_trash"], [])
            self.assertEqual(plan["profiles"], [{"id": "profile-a", "name": "Profile A"}])
            self.assertIn("persistent###profiles###profile-a", plan["vortex_full_reset_prefixes"])
            self.assertIn("settings###profiles###activeProfileId", plan["vortex_full_reset_prefixes"])
            self.assertIn("settings###profiles###nextProfileId", plan["vortex_full_reset_prefixes"])
            self.assertTrue(plan["vortex_full_game_reset"])

            # A metadata-only reset is still executable even when there are no
            # remaining folders to send to the Recycle Bin.
            plan["fingerprint"] = "stable-metadata-only-preview"
            fresh = dict(plan)
            progress_events: list[tuple[str, int, int]] = []
            progress_callback = lambda phase, completed, total: progress_events.append(
                (phase, completed, total)
            )
            with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"), \
                 patch("mo2_vortex_bridge.cleanup.build_cleanup_plan", return_value=fresh), \
                 patch("mo2_vortex_bridge.cleanup._send_to_recycle_bin", return_value=cleanup.CleanupRecycleOutcome()) as recycle, \
                 patch("mo2_vortex_bridge.cleanup._apply_cleanup_metadata", return_value=(1, 4)) as apply_metadata:
                result = cleanup.execute_cleanup_plan(plan, progress_callback=progress_callback)
            recycle.assert_called_once_with([], nested_reparse_checked=True, shell_owner_hwnd=None,
                                            progress_callback=progress_callback)
            apply_metadata.assert_called_once()
            self.assertTrue(result["verified"])
            self.assertEqual(result["profile_entries_removed"], 1)
            self.assertEqual(result["vortex_rows_deleted"], 4)
            self.assertEqual(
                [phase for phase, _completed, _total in progress_events],
                ["revalidating", "validating", "recycling_started", "metadata", "complete"],
            )

    def test_vortex_full_game_path_validation_rejects_protected_roots_even_if_added_to_preview(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            staging = base / "staging"
            staging.mkdir()
            downloads = base / "downloads"
            downloads.mkdir()
            game = base / "Game"
            game.mkdir()
            plan = {
                "manager": "Vortex", "root": str(base / "Vortex"), "game_id": "skyrimse", "mode": "all",
                "fingerprint": "same-preview", "delete": [], "paths_to_trash": [str(staging)],
                "staging_root": str(staging), "download_root": str(downloads), "game_location": str(game),
                "vortex_game_data_roots": [], "vortex_full_game_reset": True,
                "vortex_full_reset_prefixes": ["persistent###profiles###profile-a"],
            }
            with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"), \
                 patch("mo2_vortex_bridge.cleanup.build_cleanup_plan", return_value=dict(plan)), \
                 patch("mo2_vortex_bridge.cleanup._send_to_recycle_bin") as recycle:
                with self.assertRaisesRegex(ValueError, "staging root or unapproved staging data"):
                    cleanup.execute_cleanup_plan(plan)
            recycle.assert_not_called()

    def test_vortex_full_game_metadata_reset_uses_game_scoped_prefixes_and_verifies_other_games_survive(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "state.v2").mkdir()
            profile_prefixes = ["persistent###profiles###profile-a"]
            settings_prefixes = [
                "settings###profiles###lastActiveProfile###skyrimse",
                "settings###profiles###activeProfileId",
            ]
            full_prefixes = ["persistent###mods###skyrimse", *profile_prefixes, *settings_prefixes]
            plan = {
                "manager": "Vortex", "mode": "all", "root": str(root), "game_id": "skyrimse",
                "profiles": [{"id": "profile-a", "name": "Profile A"}],
                "delete": [{"key": "mod-a"}],
                "vortex_delete_prefixes": [], "vortex_full_game_reset": True,
                "vortex_full_reset_prefixes": full_prefixes,
                "vortex_profiles_reset": True, "vortex_mods_reset_complete": True,
                "vortex_full_reset_profile_ids": ["profile-a"],
                "vortex_deleted_download_ids": [], "vortex_patch": {},
            }
            calls: list[list[str]] = []

            def fake_write(_root, _patch, prefixes, _logger, db_factory=None):
                calls.append(list(prefixes))
                return 7

            def fake_read(_root, prefix, _logger, db_factory=None):
                if prefix == "persistent###profiles###":
                    return {"persistent": {"profiles": {
                        "profile-f4": {"id": "profile-f4", "name": "Fallout Profile", "gameId": "fallout4"}
                    }}}
                if prefix == "settings###profiles###":
                    return {"settings": {"profiles": {
                        "activeProfileId": "profile-f4",
                        "lastActiveProfile": {"fallout4": "profile-f4"},
                    }}}
                if prefix == "persistent###mods###skyrimse###":
                    return {"persistent": {"mods": {}}}
                if prefix == "persistent###deployment###":
                    return {"persistent": {"deployment": {"needToDeploy": {}, "purged": {}}}}
                if prefix == "persistent###history###":
                    return {"persistent": {"history": {"historyStacks": {"mods": []}}}}
                raise AssertionError(f"Unexpected verification prefix: {prefix}")

            with patch("mo2_vortex_bridge.vortex_leveldb.write_vortex_leveldb_cleanup", side_effect=fake_write), \
                 patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_leveldb_prefix", side_effect=fake_read):
                profile_count, db_rows = cleanup._apply_cleanup_metadata(
                    plan, logger=__import__("logging").getLogger("test.cleanup-full-game"),
                )
            self.assertEqual(calls, [full_prefixes])
            self.assertEqual(profile_count, 1)
            self.assertEqual(db_rows, 7)


class VortexFullResetAuxiliaryTests(unittest.TestCase):
    @staticmethod
    def _sample_snapshot() -> dict:
        return {
            "persistent": {
                "mods": {"skyrimse": {"skyrim-mod": {}}, "fallout4": {"fallout-mod": {}}},
                "profiles": {
                    "skyrim-profile": {"id": "skyrim-profile", "gameId": "skyrimse"},
                    "fallout-profile": {"id": "fallout-profile", "gameId": "fallout4"},
                },
                "downloads": {"files": {"shared-archive": {"localPath": "shared.7z", "game": ["skyrimse", "fallout4"]}}},
                "deployment": {
                    "needToDeploy": {"skyrimse": True, "fallout4": False},
                    "purged": {"skyrimse": False, "fallout4": True},
                },
                "history": {"historyStacks": {"mods": [
                    {"gameId": "skyrimse", "type": "will-deploy"},
                    {"gameId": "fallout4", "type": "did-deploy"},
                ]}},
            },
            "settings": {
                "profiles": {
                    "activeProfileId": "skyrim-profile",
                    "lastActiveProfile": {"skyrimse": "skyrim-profile", "fallout4": "fallout-profile"},
                },
                "mods": {"activator": {"skyrimse": "hardlink_activator", "fallout4": "hardlink_activator"}},
                "gameMode": {"discovered": {"skyrimse": {"path": "C:/Games/Skyrim"}, "fallout4": {"path": "C:/Games/Fallout4"}}},
            },
        }

    def test_snapshot_scrub_removes_selected_game_but_preserves_downloads_other_game_and_global_settings(self):
        state = self._sample_snapshot()
        changed, counts = cleanup._scrub_vortex_state_snapshot(state, "SkyrimSE")

        self.assertTrue(changed)
        self.assertGreater(counts["mods"], 0)
        self.assertGreater(counts["profiles"], 0)
        self.assertGreater(counts["deployment"], 0)
        self.assertGreater(counts["history"], 0)
        self.assertGreater(counts["settings"], 0)
        self.assertNotIn("skyrimse", state["persistent"]["mods"])
        self.assertIn("fallout4", state["persistent"]["mods"])
        self.assertNotIn("skyrim-profile", state["persistent"]["profiles"])
        self.assertIn("fallout-profile", state["persistent"]["profiles"])
        self.assertIn("shared-archive", state["persistent"]["downloads"]["files"])
        self.assertNotIn("skyrimse", state["persistent"]["deployment"]["needToDeploy"])
        self.assertIn("fallout4", state["persistent"]["deployment"]["needToDeploy"])
        self.assertEqual([item["gameId"] for item in state["persistent"]["history"]["historyStacks"]["mods"]], ["fallout4"])
        self.assertNotIn("skyrimse", state["settings"]["profiles"]["lastActiveProfile"])
        self.assertNotIn("activeProfileId", state["settings"]["profiles"])
        self.assertIn("skyrimse", state["settings"]["mods"]["activator"])
        self.assertIn("skyrimse", state["settings"]["gameMode"]["discovered"])

    def test_backup_snapshot_scan_and_atomic_rewrite_only_touches_snapshots_with_selected_game_data(self):
        import logging

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            backup_dir = root / "temp" / "state_backups_full"
            backup_dir.mkdir(parents=True)
            manual = backup_dir / "manual.json"
            unrelated = backup_dir / "other-game-only.json"
            manual.write_text(json.dumps(self._sample_snapshot()), encoding="utf-8")
            other_state = {
                "persistent": {"mods": {"fallout4": {"mod": {}}},
                               "profiles": {"profile-f4": {"id": "profile-f4", "gameId": "fallout4"}}},
                "settings": {"profiles": {"lastActiveProfile": {"fallout4": "profile-f4"}}},
            }
            unrelated.write_text(json.dumps(other_state), encoding="utf-8")

            rewrites, keep_entries, warnings = cleanup._scan_vortex_state_backup_snapshots(root, "skyrimse")
            self.assertEqual([Path(item["path"]) for item in rewrites], [manual.resolve()])
            self.assertEqual(len(keep_entries), 1)
            self.assertEqual(warnings, [])

            count = cleanup._rewrite_vortex_state_backup_snapshots(
                rewrites, "skyrimse", logging.getLogger("test.vortex-snapshot-rewrite"),
            )
            self.assertEqual(count, 1)
            scrubbed = json.loads(manual.read_text(encoding="utf-8"))
            untouched = json.loads(unrelated.read_text(encoding="utf-8"))
            self.assertNotIn("skyrimse", scrubbed["persistent"]["mods"])
            self.assertIn("fallout4", scrubbed["persistent"]["mods"])
            self.assertIn("shared-archive", scrubbed["persistent"]["downloads"]["files"])
            self.assertIn("fallout4", untouched["persistent"]["mods"])

            stale_raw = manual.read_text(encoding="utf-8") + " "
            manual.write_text(stale_raw, encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "changed after preview"):
                cleanup._rewrite_vortex_state_backup_snapshots(
                    rewrites, "skyrimse", logging.getLogger("test.vortex-snapshot-stale"),
                )

    def test_auxiliary_leveldb_patch_removes_only_selected_game_deployment_and_mod_history(self):
        state = self._sample_snapshot()
        patch_data = cleanup._vortex_full_reset_auxiliary_patch(state, "skyrimse")
        persistent_patch = patch_data["persistent"]
        self.assertEqual(persistent_patch["deployment"]["needToDeploy"], {"fallout4": False})
        self.assertEqual(persistent_patch["deployment"]["purged"], {"fallout4": True})
        self.assertEqual(persistent_patch["history"]["historyStacks"]["mods"], [
            {"gameId": "fallout4", "type": "did-deploy"},
        ])

    def test_vortex_game_data_scan_only_descends_into_protected_path_ancestors(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game_data = base / "Vortex" / "skyrimse"
            protected = game_data / "profiles" / "profile-a" / "saves"
            protected.mkdir(parents=True)
            cache = game_data / "cache" / "nested"
            cache.mkdir(parents=True)
            (cache / "large-file.bin").write_bytes(b"not opened by the scanner")
            (game_data / "settings.yaml").write_text("settings", encoding="utf-8")

            real_scandir = os.scandir
            scanned: list[Path] = []

            def tracked_scandir(path):
                scanned.append(Path(path))
                return real_scandir(path)

            stats: dict[str, int] = {}
            with patch("mo2_vortex_bridge.cleanup.os.scandir", side_effect=tracked_scandir):
                delete, keep, paths = cleanup._collect_vortex_game_data_paths(
                    game_data, [protected], validate_nested_safety=False, stats=stats,
                )

            self.assertEqual(set(scanned), {game_data, game_data / "profiles", game_data / "profiles" / "profile-a"})
            self.assertNotIn(game_data / "cache", scanned)
            self.assertNotIn(cache, scanned)
            self.assertIn(str((game_data / "cache").resolve()), paths)
            self.assertIn(str((game_data / "settings.yaml").resolve()), paths)
            self.assertNotIn(str(protected.resolve()), paths)
            self.assertEqual(stats, {"directories_scanned": 3, "entries_seen": 5, "subtrees_pruned": 1})
            self.assertTrue(any(item["status"] == "protected folder" for item in keep))
            self.assertEqual({Path(item["key"]) for item in delete}, {
                game_data / "cache", game_data / "settings.yaml",
            })

    def test_vortex_atomic_directory_fingerprint_ignores_nested_content_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            payload = base / "staging" / "mod-a"
            nested = payload / "deep" / "textures"
            nested.mkdir(parents=True)
            (nested / "one.dds").write_bytes(b"one")
            plan = {
                "manager": "Vortex", "mode": "all", "vortex_full_game_reset": True,
                "paths_to_trash": [str(payload)],
            }
            before = cleanup._plan_fingerprint(plan)
            (nested / "new.dds").write_bytes(b"new")
            after = cleanup._plan_fingerprint(plan)
            self.assertEqual(before, after)

    def test_vortex_full_cleanup_uses_structure_only_deployment_manifest_inspection(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            user_data = base / "Vortex"
            (user_data / "state.v2").mkdir(parents=True)
            game_data = user_data / "skyrimse"
            game_data.mkdir(parents=True)
            staging = game_data / "mods"
            staging.mkdir()
            (staging / "__folder_managed_by_vortex").write_text("managed", encoding="utf-8")
            game_install = base / "Games" / "Skyrim Special Edition"
            (game_install / "Data").mkdir(parents=True)
            (game_install / "Data" / "vortex.deployment.json").write_text(
                json.dumps({"files": [{"source": "mod-a", "relPath": "meshes/a.nif"}]}),
                encoding="utf-8",
            )
            state = {
                "persistent": {
                    "mods": {"skyrimse": {}},
                    "profiles": {},
                    "downloads": {"files": {}},
                },
                "settings": {
                    "mods": {"installPath": {"skyrimse": str(staging)}},
                    "gameMode": {"discovered": {"skyrimse": {"path": str(game_install)}}},
                },
            }
            quick_result = {
                "status": "valid", "verificationLevel": "structure_only",
                "path": str(game_install / "Data" / "vortex.deployment.json"),
                "fileCount": 125000, "sourceCount": 1, "sourceFoldersChecked": 1,
                "missingSourceFolders": [], "missingStagedFiles": None,
                "missingDeployedFiles": None, "malformedEntries": 0,
                "perFileChecks": "skipped",
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging), \
                 patch("mo2_vortex_bridge.vortex_direct.inspect_vortex_deployment_manifest_structure",
                       return_value=quick_result) as structure_inspector, \
                 patch("mo2_vortex_bridge.vortex_direct.inspect_vortex_deployment_manifest",
                       side_effect=AssertionError("per-file manifest inspection must not run")) as full_inspector:
                plan = cleanup.build_cleanup_plan("Vortex", user_data, game_id="skyrimse", mode="all")

            structure_inspector.assert_called_once()
            full_inspector.assert_not_called()
            self.assertEqual(plan["vortex_deployment_manifest"]["verificationLevel"], "structure_only")
            self.assertTrue(any(
                phase.get("phase") == "deployment_manifest_inspection"
                and phase.get("counts", {}).get("per_file_checks") == "skipped"
                for phase in plan.get("scan_phase_timings", [])
            ))

    def test_staging_inventory_deletes_registered_and_orphaned_payloads_but_preserves_root_marker(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "mods"
            (root / "registered").mkdir(parents=True)
            (root / "orphaned" / "nested").mkdir(parents=True)
            (root / "orphaned.txt").write_text("stale", encoding="utf-8")
            marker = root / "__folder_managed_by_vortex"
            marker.write_text("managed", encoding="utf-8")
            delete_entries, keep_entries, paths = cleanup._collect_vortex_staging_payload_paths(
                root, [str(root / "registered")],
            )
            self.assertEqual({Path(item) for item in paths}, {
                (root / "registered").resolve(), (root / "orphaned").resolve(), (root / "orphaned.txt").resolve(),
            })
            self.assertEqual({item["name"] for item in delete_entries}, {"orphaned", "orphaned.txt"})
            self.assertEqual([item["name"] for item in keep_entries], ["__folder_managed_by_vortex"])

    def test_vortex_staging_payload_fingerprint_treats_selected_folders_as_atomic_roots(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "mods"
            payload = root / "registered"
            nested = payload / "nested"
            nested.mkdir(parents=True)
            (nested / "asset.bin").write_bytes(b"asset")
            outside = Path(temp) / "outside"
            outside.mkdir()
            try:
                # The nested link remains inside the folder object. The Bridge
                # must not resolve or enumerate it while fingerprinting a whole
                # folder that the Vortex full reset will move as one item.
                (nested / "link").symlink_to(outside, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("Symbolic links are not available in this test environment")

            with patch("mo2_vortex_bridge.cleanup._contains_reparse_point",
                       side_effect=AssertionError("atomic folder must not be recursively walked")):
                _delete, _keep, paths = cleanup._collect_vortex_staging_payload_paths(
                    root, [str(payload)], validate_nested_safety=False,
                )

            stats: dict[str, int] = {}
            plan = {
                "manager": "Vortex", "mode": "all", "vortex_full_game_reset": True,
                "paths_to_trash": paths,
            }
            cleanup._plan_fingerprint(plan, stats)
            self.assertEqual(stats["payload_paths"], 1)
            self.assertEqual(stats["directories"], 0)
            self.assertEqual(stats["entries"], 0)
            self.assertEqual(stats["atomic_directories"], 1)
            self.assertEqual(plan["_payload_safety_issues"], [])
            self.assertTrue((outside).is_dir())

    def test_vortex_full_cleanup_logs_phase_timings_and_fingerprints_nested_payload_as_atomic(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            user_data = base / "Vortex"
            (user_data / "state.v2").mkdir(parents=True)
            staging = base / "staging"
            payload = staging / "mod-a"
            payload.mkdir(parents=True)
            outside = base / "outside"
            outside.mkdir()
            try:
                (payload / "junction").symlink_to(outside, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("Symbolic links are not available in this test environment")
            state = {
                "persistent": {
                    "mods": {"skyrimse": {"mod-a": {"name": "Mod A", "version": "1.0"}}},
                    "profiles": {"p1": {"id": "p1", "name": "Default", "gameId": "skyrimse",
                                          "modState": {"mod-a": {"enabled": True}}}},
                    "downloads": {"files": {}},
                },
                "settings": {"mods": {"installPath": {"skyrimse": str(staging)}}},
            }
            with patch("mo2_vortex_bridge.vortex_leveldb.load_vortex_cleanup_state", return_value=state), \
                 patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging):
                with self.assertLogs("mvtb.cleanup", level="INFO") as captured:
                    plan = cleanup.build_cleanup_plan("Vortex", user_data, game_id="skyrimse", mode="all")
            joined = "\n".join(captured.output)
            self.assertIn("phase=leveldb_state_read", joined)
            self.assertIn("phase=mod_inventory_and_profile_membership", joined)
            self.assertIn("phase=staging_inventory", joined)
            self.assertIn("phase=payload_fingerprint", joined)
            self.assertIn("atomic_directories=", joined)
            self.assertEqual(plan["_payload_safety_issues"], [])
            self.assertIn(str(payload.resolve()), plan["paths_to_trash"])
            self.assertTrue(outside.is_dir())

    def test_backup_scan_refuses_temp_symlink_and_leaves_unparseable_snapshots_untouched(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "temp").mkdir()
            outside = root / "outside"
            outside.mkdir()
            (outside / "manual.json").write_text(json.dumps(self._sample_snapshot()), encoding="utf-8")
            link = root / "temp" / "state_backups_full"
            try:
                link.symlink_to(outside, target_is_directory=True)
            except OSError:
                if os.name != "nt":
                    raise
                # Symlinks need a special right on Windows; a junction does not.
                import _winapi
                _winapi.CreateJunction(str(outside), str(link))
            with self.assertRaisesRegex(ValueError, "symbolic link or reparse point"):
                cleanup._scan_vortex_state_backup_snapshots(root, "skyrimse")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            backup_dir = root / "temp" / "state_backups_full"
            backup_dir.mkdir(parents=True)
            bad = backup_dir / "damaged.json"
            bad.write_text("{not-json", encoding="utf-8")
            rewrites, keep_entries, warnings = cleanup._scan_vortex_state_backup_snapshots(root, "skyrimse")
            self.assertEqual(rewrites, [])
            self.assertEqual(keep_entries, [])
            self.assertEqual(len(warnings), 1)
            self.assertTrue(bad.exists())


class CleanupInstalledGameDetectionTests(unittest.TestCase):
    @staticmethod
    def _make_steam_game(base: Path) -> tuple[Path, Path, Path]:
        steam = base / "Steam"
        library = base / "SteamLibrary"
        game = library / "steamapps" / "common" / "Skyrim Special Edition"
        game.mkdir(parents=True)
        (game / "SkyrimSE.exe").write_bytes(b"exe")
        (game / "steam_api64.dll").write_bytes(b"steam")
        (steam / "steamapps").mkdir(parents=True)
        (steam / "steamapps" / "libraryfolders.vdf").write_text(
            '"libraryfolders" { "0" { "path" "' + str(steam).replace('\\', '\\\\') + '" } '
            '"1" { "path" "' + str(library).replace('\\', '\\\\') + '" } }',
            encoding="utf-8",
        )
        (library / "steamapps" / "appmanifest_489830.acf").write_text(
            '"AppState" { "appid" "489830" "installdir" "Skyrim Special Edition" }',
            encoding="utf-8",
        )
        return steam, library, game

    @staticmethod
    def _rules(base: Path, extra: str = "") -> Path:
        rules = base / "protection.txt"
        rules.write_text(
            "[skyrimse|steam]\nrequire=SkyrimSE.exe\nrequire=steam_api64.dll\n"
            "keep=SkyrimSE.exe\nkeep=steam_api64.dll\n" + extra,
            encoding="utf-8",
        )
        return rules

    def test_detects_game_from_secondary_steam_library_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            steam, library, game = self._make_steam_game(base)
            rules = self._rules(base)
            detected = cleanup.detect_installed_game_folders(
                rules, steam_roots=[steam], registry_candidates=[],
                epic_manifest_dirs=[], gog_manifest_dirs=[], xbox_roots=[],
            )
            self.assertEqual(len(detected), 1)
            self.assertEqual(Path(detected[0]["path"]), game.resolve())
            self.assertEqual(detected[0]["game_id"], "skyrimse")
            self.assertEqual(detected[0]["variant"], "steam")
            self.assertIn("Steam-Bibliothek", detected[0]["source"])
            self.assertEqual(library, game.parents[2])

    def test_windows_registry_candidate_is_accepted_only_after_required_file_validation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            _steam, _library, game = self._make_steam_game(base)
            rules = self._rules(base)
            detected = cleanup.detect_installed_game_folders(
                rules, steam_roots=[],
                registry_candidates=[("Windows installed-app registry", game)],
                epic_manifest_dirs=[], gog_manifest_dirs=[], xbox_roots=[],
            )
            self.assertEqual([Path(item["path"]) for item in detected], [game.resolve()])
            self.assertEqual(detected[0]["source"], "Windows installed-app registry")

    def test_registry_candidate_missing_required_file_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "not-a-game"
            game.mkdir()
            (game / "SkyrimSE.exe").write_bytes(b"exe")
            rules = self._rules(base)
            detected = cleanup.detect_installed_game_folders(
                rules, steam_roots=[],
                registry_candidates=[("Windows installed-app registry", game)],
                epic_manifest_dirs=[], gog_manifest_dirs=[], xbox_roots=[],
            )
            self.assertEqual(detected, [])

    def test_ambiguous_store_protection_sections_are_not_auto_selected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            _steam, _library, game = self._make_steam_game(base)
            rules = self._rules(
                base,
                "\n[skyrimse|gog]\nrequire=SkyrimSE.exe\nrequire=steam_api64.dll\nkeep=SkyrimSE.exe\n",
            )
            detected = cleanup.detect_installed_game_folders(
                rules, steam_roots=[],
                registry_candidates=[("Windows installed-app registry", game)],
                epic_manifest_dirs=[], gog_manifest_dirs=[], xbox_roots=[],
            )
            self.assertEqual(detected, [])


if __name__ == "__main__":
    unittest.main()
