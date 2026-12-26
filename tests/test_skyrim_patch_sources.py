# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import io
import os
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mo2_vortex_bridge import skyrim_patch_sources as sources
from mo2_vortex_bridge.localization import configure_localization


class EnglishLocalizationTestCase(unittest.TestCase):
    """Keep message assertions deterministic and aligned with English-first work."""

    def setUp(self):
        language_root = Path(__file__).resolve().parents[1] / "languages"
        catalogs = {
            path.stem: json.loads(path.read_text(encoding="utf-8"))
            for path in language_root.glob("*.json")
        }
        configure_localization(catalogs, "en")


class FakeResponse:
    def __init__(self, data: bytes = b"ok", url: str = "https://example.test/file.bin", status: int = 200,
                 headers: dict[str, str] | None = None):
        self._data = io.BytesIO(data)
        self._url = url
        self.status = status
        self.headers = headers or {"Content-Length": str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size: int = -1):
        return self._data.read(size)

    def geturl(self):
        return self._url


class SkyrimPatchSourceTests(EnglishLocalizationTestCase):

    def test_reference_scanner_does_not_accept_old_direct_game_root_backup_layout(self):
        from mo2_vortex_bridge.skyrim_patch_sources import _candidate_ssevss_reference_roots
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Selected Skyrim"
            game.mkdir()
            backup_root = base / "backups"
            old_backup = backup_root / "old-full-folder-backup"
            (old_backup / "Data").mkdir(parents=True)
            (old_backup / "SkyrimSE.exe").write_bytes(b"old")
            (old_backup / "Data" / "example.bsa").write_bytes(b"old data")

            candidates = _candidate_ssevss_reference_roots(game, backup_root=backup_root)

            self.assertNotIn(old_backup.resolve(), candidates)

    def test_windows_version_selection_prefers_product_version_over_generic_fixed_pe_version(self):
        self.assertEqual(
            sources._select_windows_file_version(["1.5.97.0"], ["1.0.0.0"], "1.0.0.0"),
            "1.5.97.0",
        )

    def test_windows_version_selection_ignores_generic_placeholder_versions(self):
        self.assertIsNone(sources._select_windows_file_version(["1.0.0.0"], ["0.0.0.0"], "1.0.0.0"))

    def test_windows_version_selection_uses_meaningful_fixed_version_as_fallback(self):
        self.assertEqual(sources._select_windows_file_version([], [], "1.6.1170.0"), "1.6.1170.0")

    def test_find_ssevss_patch_matches_exact_store_and_source_target_pair(self):
        rows = [
            {"file_id": 1, "file_name": "Steam-1.6.1170-To-1.6.640.zip"},
            {"file_id": 2, "file_name": "GOG-1.6.1179-To-1.6.1170.zip"},
        ]
        self.assertEqual(sources.find_ssevss_patch(rows, "steam", "1.6.1170.0", "1.6.640"), rows[0])
        self.assertEqual(sources.find_ssevss_patch(rows, "gog", "1.6.1179", "1.6.1170"), rows[1])
        self.assertIsNone(sources.find_ssevss_patch(rows, "epic", "1.6.1170", "1.6.640"))
        self.assertIsNone(sources.find_ssevss_patch(rows, "steam", "1.7.104", "1.5.97"))

    def test_detect_storefront_gog_steam_epic_and_xbox(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            epic = base / "EpicGame"
            (epic / ".egstore").mkdir(parents=True)
            self.assertEqual(sources.detect_storefront(epic), "epic")

            gog = base / "GOG" / "Skyrim"
            gog.mkdir(parents=True)
            (gog / "goggame-123456.info").write_text("{}", encoding="utf-8")
            self.assertEqual(sources.detect_storefront(gog), "gog")

            library = base / "SteamLibrary"
            steam_game = library / "steamapps" / "common" / "Skyrim Special Edition"
            steam_game.mkdir(parents=True)
            (library / "steamapps" / "appmanifest_489830.acf").write_text('"appid" "489830"', encoding="utf-8")
            self.assertEqual(sources.detect_storefront(steam_game), "steam")

            xbox = base / "WindowsApps" / "Skyrim"
            xbox.mkdir(parents=True)
            self.assertEqual(sources.detect_storefront(xbox), "xbox")

    def test_download_stream_writes_atomically_and_returns_sha256(self):
        payload = b"skyrim-patch-data"
        response = FakeResponse(payload, "https://cdn.example.test/file.bin")
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "file.bin"
            size, digest = sources._download_stream(
                "https://cdn.example.test/file.bin", target,
                opener=lambda *_args, **_kwargs: response,
            )
            self.assertEqual(size, len(payload))
            self.assertEqual(digest, __import__("hashlib").sha256(payload).hexdigest())
            self.assertEqual(target.read_bytes(), payload)
            self.assertFalse(target.with_name(target.name + ".part").exists())
            with self.assertRaises(FileExistsError):
                sources._download_stream(
                    "https://cdn.example.test/file.bin", target,
                    opener=lambda *_args, **_kwargs: FakeResponse(payload, "https://cdn.example.test/file.bin"),
                )

    def test_download_stream_rejects_untrusted_redirect_and_removes_partial(self):
        payload = b"data"
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "file.bin"
            with self.assertRaises(ValueError):
                sources._download_stream(
                    "https://trusted.example/file.bin", target,
                    opener=lambda *_args, **_kwargs: FakeResponse(payload, "https://evil.example/file.bin"),
                )
            self.assertFalse(target.exists())
            self.assertFalse(target.with_name(target.name + ".part").exists())

    def test_custom_download_allows_public_https_cdn_redirect_and_writes_manifest(self):
        payload = b"release-binary"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = sources.download_custom_https(
                "https://download.example/source.bin?token=secret",
                root,
                opener=lambda *_args, **_kwargs: FakeResponse(payload, "https://cdn.example.net/source.bin"),
            )
            self.assertEqual(target.read_bytes(), payload)
            manifest_path = target.with_name(target.name + ".mvtb.json")
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(data["sha256"], __import__("hashlib").sha256(payload).hexdigest())
            self.assertNotIn("secret", manifest_path.read_text(encoding="utf-8"))

    def test_custom_download_rejects_plain_http(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):
                sources.download_custom_https("http://example.test/file.zip", Path(temp))

    def test_custom_download_never_fetches_nexus_page_or_cdn(self):
        calls = []
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, "Nexus"):
                sources.download_custom_https(
                    "https://www.nexusmods.com/skyrimspecialedition/mods/195088?tab=files",
                    Path(temp), opener=lambda *args, **kwargs: calls.append((args, kwargs)),
                )
            self.assertFalse(calls)

    def test_custom_download_rejects_redirect_to_nexus(self):
        payload = b"redirected"
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "file.bin"
            with self.assertRaisesRegex(ValueError, "Nexus"):
                sources.download_custom_https(
                    "https://download.example/source.bin", Path(temp),
                    opener=lambda *args, **kwargs: FakeResponse(
                        payload, "https://staticdelivery.nexusmods.com/file.bin"
                    ),
                )
            self.assertFalse(target.exists())
            self.assertFalse(target.with_name(target.name + ".part").exists())

    def test_safe_extract_patch_accepts_and_extracts_zip_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive_path = root / "Steam-1.7.104-To-1.6.1170.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("patch/delta.diff", b"delta")
                archive.writestr("patch/tools/hpatchz.exe", b"tool")
            inspection = sources._inspect_patch_archive(archive_path)
            diff, patcher = sources._safe_extract_patch(
                archive_path, root / "extract", inspection=inspection
            )
            self.assertEqual(diff.read_bytes(), b"delta")
            self.assertEqual(patcher.read_bytes(), b"tool")

    def test_safe_extract_patch_rejects_zip_path_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive_path = root / "Steam-1.7.104-To-1.6.1170.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("../outside.txt", b"unsafe")
                archive.writestr("delta.diff", b"delta")
                archive.writestr("hpatchz.exe", b"tool")
            with self.assertRaisesRegex(ValueError, "unsafe file path"):
                sources._inspect_patch_archive(archive_path)
            self.assertFalse((root.parent / "outside.txt").exists())

    def test_safe_extract_patch_accepts_7z_and_rar_via_7zip_cli(self):
        from subprocess import CompletedProcess

        listing_text = (
            "Path = sample.archive\nType = 7z\nPhysical Size = 100\n\n----------\n\n"
            "Path = patch/delta.diff\nSize = 5\nFolder = -\nAttributes = A\nEncrypted = -\n\n"
            "Path = patch/hpatchz.exe\nSize = 4\nFolder = -\nAttributes = A\nEncrypted = -\n"
        )
        for suffix in (".7z", ".rar"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                archive_path = root / f"Steam-1.7.104-To-1.6.1170{suffix}"
                archive_path.write_bytes(b"mock-archive")
                listing = CompletedProcess([], 0, stdout=listing_text, stderr="")
                success = CompletedProcess([], 0, stdout="Everything is Ok", stderr="")

                def fake_run(args, **_kwargs):
                    if args[1] == "l":
                        return listing
                    if args[1] == "t":
                        return success
                    if args[1] == "x":
                        output_arg = next(arg for arg in args if str(arg).startswith("-o"))
                        output_dir = Path(str(output_arg)[2:])
                        (output_dir / "patch").mkdir(parents=True, exist_ok=True)
                        (output_dir / "patch" / "delta.diff").write_bytes(b"delta")
                        (output_dir / "patch" / "hpatchz.exe").write_bytes(b"tool")
                        return success
                    raise AssertionError(args)

                with patch.object(sources, "_seven_zip_executable", return_value="7z"), \
                     patch.object(sources, "_seven_zip_run", side_effect=fake_run):
                    inspection = sources._inspect_patch_archive(archive_path)
                    diff, patcher = sources._safe_extract_patch(
                        archive_path, root / "extract", inspection=inspection
                    )
                self.assertEqual(diff.read_bytes(), b"delta")
                self.assertEqual(patcher.read_bytes(), b"tool")

    def test_patch_archive_listing_rejects_7z_links_and_unsafe_paths(self):
        from subprocess import CompletedProcess
        for member in ("../escape.diff", "C:/escape.diff", "linked.diff"):
            with self.subTest(member=member), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "Steam-1.7.104-To-1.6.1170.7z"
                path.write_bytes(b"mock")
                link_fields = "Symbolic Link = target\n" if member == "linked.diff" else ""
                output = (
                    f"Path = {path}\nType = 7z\nPhysical Size = 10\n\n----------\n\n"
                    f"Path = {member}\nSize = 5\nFolder = -\nAttributes = A\n{link_fields}Encrypted = -\n"
                )
                with patch.object(sources, "_seven_zip_executable", return_value="7z"), \
                     patch.object(sources, "_seven_zip_run", return_value=CompletedProcess([], 0, output, "")):
                    with self.assertRaises(ValueError):
                        sources._inspect_patch_archive(path)

    def test_test_https_source_accepts_server_4xx_as_reachable(self):
        class Gone(Exception):
            code = 404
        with patch.object(sources.urllib.request, "urlopen", side_effect=__import__("urllib.error").error.HTTPError(
            "https://example.test", 404, "Not Found", {}, None
        )):
            ok, message = sources.test_https_source("https://example.test/file.zip")
        self.assertTrue(ok)
        self.assertIn("HTTP 404", message)

    def test_test_https_source_never_sends_probe_requests_to_nexus(self):
        calls = []
        ok, message = sources.test_https_source(
            "https://www.nexusmods.com/skyrimspecialedition/mods/195088?tab=files",
            opener=lambda *args, **kwargs: calls.append((args, kwargs)),
        )
        self.assertFalse(ok)
        self.assertFalse(calls)
        self.assertIn("normal browser", message)

    def test_ssevss_patch_does_not_reject_generic_exe_version_placeholder(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Skyrim"
            root.mkdir()
            (root / "SkyrimSE.exe").write_bytes(b"not-a-real-exe")
            patch_zip = Path(temp) / "Steam-1.5.97-To-1.7.104.zip"
            with zipfile.ZipFile(patch_zip, "w") as archive:
                archive.writestr("Steam-1.5.97-To-1.7.104.diff", b"diff-data")
                archive.writestr("hpatchz.exe", b"patcher")
                archive.writestr("Steam-1.5.97.sha256", b"checksums")
            progress = []
            # The run must get past the version check; the invalid checksum list stops it.
            with patch.object(sources, "read_windows_file_version", return_value="1.0.0.0"):
                with self.assertRaisesRegex((RuntimeError, ValueError), "SSEVSS"):
                    sources.apply_ssevss_patch(
                        root, patch_zip, "1.5.97", "1.7.104", store="steam", progress=progress.append
                    )
            self.assertIn(sources._tr_source(
                "Die EXE-Versionsmetadaten sind nicht eindeutig; die SSEVSS-Prüfsummenvalidierung "
                "kontrolliert die Quellversion vor Änderungen."
            ), progress)
            self.assertEqual((root / "SkyrimSE.exe").read_bytes(), b"not-a-real-exe")

    def test_ssevss_archive_version_mismatch_is_rejected_before_patch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Skyrim"
            root.mkdir()
            (root / "SkyrimSE.exe").write_bytes(b"not-a-real-exe")
            patch_zip = Path(temp) / "Steam-1.6.1170-To-1.6.640.zip"
            with zipfile.ZipFile(patch_zip, "w") as archive:
                archive.writestr("dummy.txt", "x")
            with patch.object(sources, "read_windows_file_version", return_value="1.7.104.0"):
                with self.assertRaisesRegex(ValueError, "The patch expects"):
                    sources.apply_ssevss_patch(root, patch_zip, "1.6.1170", "1.6.640")
            self.assertEqual((root / "SkyrimSE.exe").read_bytes(), b"not-a-real-exe")

    def test_ssevss_patch_rejects_wrong_store_before_windows_check(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Skyrim"
            root.mkdir()
            (root / "SkyrimSE.exe").write_bytes(b"not-a-real-exe")
            patch_zip = Path(temp) / "GOG-1.6.1179-To-1.6.659.zip"
            with zipfile.ZipFile(patch_zip, "w") as archive:
                archive.writestr("dummy.txt", "x")
            with self.assertRaisesRegex(ValueError, "GOG store"):
                sources.apply_ssevss_patch(
                    root, patch_zip, "1.6.1179", "1.6.659", store="steam"
                )
            self.assertEqual((root / "SkyrimSE.exe").read_bytes(), b"not-a-real-exe")

    def test_ssevss_patch_uses_internal_diff_identity_when_browser_renames_archive(self):
        """The official Nexus archive may be renamed; its DIFF member carries the patch identity."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Skyrim"
            root.mkdir()
            (root / "SkyrimSE.exe").write_bytes(b"not-a-real-exe")
            patch_zip = Path(temp) / "NexusDownload_830772.zip"
            with zipfile.ZipFile(patch_zip, "w") as archive:
                archive.writestr("Steam-1.5.97-To-1.7.104.diff", b"diff-data")
                archive.writestr("hpatchz.exe", b"patcher")
                archive.writestr("Steam-1.5.97.sha256", b"checksums")

            with patch.object(sources, "read_windows_file_version", return_value="1.5.97.0"), \
                 patch.object(sources.os, "name", "posix"):
                with self.assertRaises(RuntimeError):
                    sources.apply_ssevss_patch(
                        root, patch_zip, "1.5.97", "1.7.104", store="steam"
                    )

            self.assertEqual((root / "SkyrimSE.exe").read_bytes(), b"not-a-real-exe")

    def test_ssevss_patch_rejects_archive_and_internal_diff_identity_conflict(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Skyrim"
            root.mkdir()
            (root / "SkyrimSE.exe").write_bytes(b"exe")
            patch_zip = Path(temp) / "Steam-1.5.97-To-1.7.104.zip"
            with zipfile.ZipFile(patch_zip, "w") as archive:
                archive.writestr("Steam-1.6.640-To-1.7.104.diff", b"diff-data")
                archive.writestr("hpatchz.exe", b"patcher")

            with self.assertRaisesRegex(ValueError, "archive name and internal DIFF file"):
                sources.apply_ssevss_patch(
                    root, patch_zip, "1.5.97", "1.7.104", store="steam"
                )

    def test_ssevss_patch_reports_expected_and_detected_versions_on_identity_mismatch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Skyrim"
            root.mkdir()
            (root / "SkyrimSE.exe").write_bytes(b"exe")
            patch_zip = Path(temp) / "NexusDownload_830772.zip"
            with zipfile.ZipFile(patch_zip, "w") as archive:
                archive.writestr("Steam-1.5.97-To-1.6.640.diff", b"diff-data")
                archive.writestr("hpatchz.exe", b"patcher")

            with self.assertRaisesRegex(ValueError, r"expected=STEAM 1\.5\.97 → 1\.7\.104"):
                sources.apply_ssevss_patch(
                    root, patch_zip, "1.5.97", "1.7.104", store="steam"
                )

    def test_apply_ssevss_patch_rejects_non_windows_before_modifying_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Skyrim"
            root.mkdir()
            (root / "SkyrimSE.exe").write_bytes(b"exe")
            patch_zip = Path(temp) / "Steam-1.6.1170-To-1.6.640.zip"
            with zipfile.ZipFile(patch_zip, "w") as archive:
                archive.writestr("diff.diff", b"diff")
                archive.writestr("hpatchz.exe", b"not executable")
            with patch.object(sources.os, "name", "posix"):
                with self.assertRaises(RuntimeError):
                    sources.apply_ssevss_patch(root, patch_zip, "1.6.1170", "1.6.640")
            self.assertEqual((root / "SkyrimSE.exe").read_bytes(), b"exe")


if __name__ == "__main__":
    unittest.main()


class TestFileLevelPatchInstall(EnglishLocalizationTestCase):
    def test_promote_downloaded_build_accepts_and_forwards_detailed_progress(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            download = base / "downloaded-build"
            game = base / "game"
            backup_root = base / "bridge-storage"
            download.mkdir()
            game.mkdir()
            (download / "SkyrimSE.exe").write_bytes(b"new-skyrim-exe")
            (game / "SkyrimSE.exe").write_bytes(b"old-skyrim-exe")
            (download / "same.bsa").write_bytes(b"same-content")
            (game / "same.bsa").write_bytes(b"same-content")

            updates = []
            progress_detail = lambda phase, done, total: updates.append((phase, done, total))
            # Simulate the Windows-only guard without changing pathlib's host OS behavior.
            fake_os = SimpleNamespace(name="nt", walk=os.walk, getpid=os.getpid, replace=os.replace)
            with patch.object(sources, "os", fake_os), \
                    patch.object(sources, "read_windows_file_version", return_value="1.5.97.0"), \
                    patch.object(sources, "patch_storage_root", return_value=backup_root):
                backup = sources.promote_downloaded_build(
                    download, game, "1.5.97.0", backup_enabled=True,
                    progress=lambda _message: None,
                    progress_detail=progress_detail,
                )

            phases = {phase for phase, _done, _total in updates}
            self.assertIn("Compare patched files", phases)
            self.assertIn("Back up original files", phases)
            self.assertIn("Transfer changed files", phases)
            for phase in ("Back up original files", "Transfer changed files"):
                final = [item for item in updates if item[0] == phase][-1]
                self.assertEqual(final[1], final[2])
            self.assertTrue(backup and backup.is_dir())
            self.assertEqual((game / "SkyrimSE.exe").read_bytes(), b"new-skyrim-exe")
            self.assertEqual((backup / "files" / "SkyrimSE.exe").read_bytes(), b"old-skyrim-exe")

    def test_comparison_phase_is_reported_even_when_no_same_size_files_need_hashing(self):
        from mo2_vortex_bridge.skyrim_patch_sources import _install_changed_files
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp); source = base / "source"; target = base / "game"; backups = base / "backups"
            source.mkdir(); target.mkdir()
            (source / "SkyrimSE.exe").write_bytes(b"new-content-is-a-different-size")
            (target / "SkyrimSE.exe").write_bytes(b"old")
            updates = []
            _install_changed_files(
                source, target, backup_enabled=True, backup_root=backups,
                progress_detail=lambda phase, done, total: updates.append((phase, done, total)),
            )
            self.assertIn(("Compare patched files", 0, 0), updates)
            self.assertIn("Back up original files", {item[0] for item in updates})
            self.assertIn("Transfer changed files", {item[0] for item in updates})

    def test_progress_reports_comparison_backup_and_transfer_phases(self):
        from mo2_vortex_bridge.skyrim_patch_sources import _install_changed_files
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp); source = base / "source"; target = base / "game"; backups = base / "backups" / "patches"
            source.mkdir(); target.mkdir()
            (source / "SkyrimSE.exe").write_bytes(b"new-exe-content")
            (source / "same.bsa").write_bytes(b"identical")
            (target / "SkyrimSE.exe").write_bytes(b"old-exe-content")
            (target / "same.bsa").write_bytes(b"identical")
            (target / "removed.dll").write_bytes(b"remove-me")
            updates = []
            backup = _install_changed_files(
                source, target, backup_enabled=True, backup_root=backups,
                progress_detail=lambda phase, done, total: updates.append((phase, done, total)),
            )
            phases = {item[0] for item in updates}
            self.assertIn("Compare patched files", phases)
            self.assertIn("Back up original files", phases)
            self.assertIn("Transfer changed files", phases)
            for phase in ("Back up original files", "Transfer changed files"):
                final = [item for item in updates if item[0] == phase][-1]
                self.assertEqual(final[1], final[2])
            self.assertEqual((target / "SkyrimSE.exe").read_bytes(), b"new-exe-content")
            self.assertFalse((target / "removed.dll").exists())
            self.assertEqual((backup / "files" / "SkyrimSE.exe").read_bytes(), b"old-exe-content")
            self.assertEqual((backup / "files" / "removed.dll").read_bytes(), b"remove-me")

    def test_working_copy_reports_copied_bytes(self):
        from mo2_vortex_bridge.skyrim_patch_sources import _copy_tree_with_progress
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp); source = base / "source"; target = base / "target"
            (source / "Data").mkdir(parents=True)
            (source / "SkyrimSE.exe").write_bytes(b"x" * (2 * 1024 * 1024))
            (source / "Data" / "base.bsa").write_bytes(b"y" * (1024 * 1024))
            total = sum(path.stat().st_size for path in source.rglob("*") if path.is_file())
            updates = []
            _copy_tree_with_progress(
                source, target, total_bytes=total,
                progress_detail=lambda phase, done, count: updates.append((phase, done, count)),
            )
            self.assertTrue(any(done > 0 for _phase, done, _count in updates))
            self.assertEqual(updates[-1], ("Working copy", total, total))
            self.assertEqual((target / "SkyrimSE.exe").stat().st_size, 2 * 1024 * 1024)

    def test_only_changed_and_deleted_original_files_are_backed_up(self):
        from mo2_vortex_bridge.skyrim_patch_sources import _install_changed_files
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp); source = base / "source"; target = base / "game"; backups = base / "backups" / "patches"
            source.mkdir(); target.mkdir()
            (source / "SkyrimSE.exe").write_bytes(b"new-exe")
            (source / "Data").mkdir(); (source / "Data" / "same.bsa").write_bytes(b"same")
            (target / "SkyrimSE.exe").write_bytes(b"old-exe")
            (target / "Data").mkdir(); (target / "Data" / "same.bsa").write_bytes(b"same")
            (target / "old.dll").write_bytes(b"remove-me")
            backup = _install_changed_files(source, target, backup_enabled=True, backup_root=backups)
            self.assertTrue(backup and backup.is_dir())
            self.assertEqual((backup / "files" / "SkyrimSE.exe").read_bytes(), b"old-exe")
            self.assertEqual((backup / "files" / "old.dll").read_bytes(), b"remove-me")
            self.assertFalse((backup / "files" / "Data" / "same.bsa").exists())
            self.assertEqual((target / "SkyrimSE.exe").read_bytes(), b"new-exe")
            self.assertEqual((target / "Data" / "same.bsa").read_bytes(), b"same")
            self.assertFalse((target / "old.dll").exists())

    def test_backup_disabled_still_uses_temporary_rollback_only(self):
        from mo2_vortex_bridge.skyrim_patch_sources import _install_changed_files
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp); source = base / "source"; target = base / "game"; backups = base / "backups" / "patches"
            source.mkdir(); target.mkdir()
            (source / "SkyrimSE.exe").write_bytes(b"new")
            (target / "SkyrimSE.exe").write_bytes(b"old")
            backup = _install_changed_files(source, target, backup_enabled=False, backup_root=backups)
            self.assertIsNone(backup)
            self.assertFalse(backups.exists())
            self.assertEqual((target / "SkyrimSE.exe").read_bytes(), b"new")

class NexusManualFileUrlTests(EnglishLocalizationTestCase):
    def test_manual_file_url_targets_exact_file_and_browser_download_mode(self):
        self.assertEqual(
            sources.build_nexus_manual_file_url(sources.SSEVSS_MOD_ID, "987654"),
            "https://www.nexusmods.com/skyrimspecialedition/mods/195088?tab=files&file_id=987654&nmm=0",
        )

    def test_nxm_mode_is_explicit_and_opt_in(self):
        self.assertTrue(
            sources.build_nexus_manual_file_url(
                sources.SSEVSS_MOD_ID, 987654, use_nxm_link=True
            ).endswith("?tab=files&file_id=987654&nmm=1")
        )

    def test_manual_file_url_rejects_invalid_or_unapproved_ids(self):
        for file_id in ("", "0", "-1", "abc", None):
            with self.subTest(file_id=file_id), self.assertRaises(ValueError):
                sources.build_nexus_manual_file_url(sources.SSEVSS_MOD_ID, file_id)
        with self.assertRaises(ValueError):
            sources.build_nexus_manual_file_url(999999, 987654)


class TestSSEVSSRejectsLanguageMultiTargetArchive(EnglishLocalizationTestCase):
    def test_italian_multi_target_patch_is_rejected_before_game_files_change(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Skyrim"
            root.mkdir()
            exe = root / "SkyrimSE.exe"
            exe.write_bytes(b"unchanged-exe")
            patch_zip = Path(temp) / "Steam-Italian-1.7.104-To-1.5and1.6.zip"
            with zipfile.ZipFile(patch_zip, "w") as archive:
                archive.writestr("Steam-Italian-1.7.104-to-1.5and1.6.diff", b"localized-multi-target-diff")
                archive.writestr("hpatchz.exe", b"patcher")

            with self.assertRaisesRegex(ValueError, "Language variants.*multi-target"):
                sources.apply_ssevss_patch(
                    root, patch_zip, "1.5.97", "1.7.104", store="steam"
                )
            self.assertEqual(exe.read_bytes(), b"unchanged-exe")
            self.assertEqual(sorted(path.name for path in root.iterdir()), ["SkyrimSE.exe"])


class TestSSEVSSSourcePreflight(EnglishLocalizationTestCase):
    def _write_source_tree(self, root: Path):
        import hashlib
        (root / "Data").mkdir(parents=True, exist_ok=True)
        contents = {
            "SkyrimSE.exe": b"skyrim-executable-source",
            "Data/Skyrim - Sounds.bsa": b"official-source-bsa",
        }
        for name, payload in contents.items():
            target = root.joinpath(*name.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
        lines = [
            f"{hashlib.sha256(payload).hexdigest()} *{name.replace('/', chr(92))}"
            for name, payload in contents.items()
        ]
        return "\n".join(lines) + "\n", contents

    def test_preflight_validates_all_source_files_and_reports_byte_progress(self):
        from mo2_vortex_bridge.skyrim_patch_sources import _preflight_ssevss_source
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Skyrim"
            game.mkdir()
            manifest_text, contents = self._write_source_tree(game)
            manifest = base / "Steam-1.5.97.sha256"
            manifest.write_text(manifest_text, encoding="utf-8")
            updates = []
            result = _preflight_ssevss_source(
                game, manifest,
                progress_detail=lambda phase, done, total: updates.append((phase, done, total)),
            )
            self.assertEqual(result["files"], 2)
            self.assertEqual(result["bytes"], sum(map(len, contents.values())))
            self.assertTrue(updates)
            self.assertEqual(updates[-1], (
                "Check SSEVSS source files",
                sum(map(len, contents.values())),
                sum(map(len, contents.values())),
            ))

    def test_preflight_reports_missing_expected_file_by_name(self):
        from mo2_vortex_bridge.skyrim_patch_sources import _preflight_ssevss_source
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Skyrim"
            game.mkdir()
            manifest_text, _contents = self._write_source_tree(game)
            manifest = base / "Steam-1.5.97.sha256"
            manifest.write_text(manifest_text, encoding="utf-8")
            (game / "Data" / "Skyrim - Sounds.bsa").unlink()
            with self.assertRaisesRegex(RuntimeError, r"Data/Skyrim - Sounds\.bsa") as caught:
                _preflight_ssevss_source(game, manifest)
            self.assertIn("No 20-GiB working copy has been created", str(caught.exception))
            self.assertTrue((game / "SkyrimSE.exe").is_file())

    def test_preflight_reports_modified_file_and_expected_actual_hash(self):
        from mo2_vortex_bridge.skyrim_patch_sources import _preflight_ssevss_source
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Skyrim"
            game.mkdir()
            manifest_text, _contents = self._write_source_tree(game)
            manifest = base / "Steam-1.5.97.sha256"
            manifest.write_text(manifest_text, encoding="utf-8")
            (game / "Data" / "Skyrim - Sounds.bsa").write_bytes(b"modified by another build")
            with self.assertRaisesRegex(RuntimeError, r"Data/Skyrim - Sounds\.bsa.*expected"):
                _preflight_ssevss_source(game, manifest)

    def test_reference_repair_only_accepts_exact_manifest_hash(self):
        import hashlib
        from mo2_vortex_bridge.skyrim_patch_sources import _find_verified_ssevss_repairs
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Selected"
            reference = base / "Reference"
            game.mkdir(); (reference / "Data").mkdir(parents=True)
            expected_bytes = b"genuine 1.5.97 file"
            wrong_bytes = b"similar filename, wrong build"
            (reference / "Data" / "Skyrim - Patch.bsa").write_bytes(expected_bytes)
            manifest = [("Data/Skyrim - Patch.bsa", hashlib.sha256(expected_bytes).hexdigest())]
            repairs, unresolved = _find_verified_ssevss_repairs(
                game, manifest, {"Data/Skyrim - Patch.bsa"}, reference_roots=[reference],
            )
            self.assertFalse(unresolved)
            self.assertEqual(repairs["Data/Skyrim - Patch.bsa"], reference / "Data" / "Skyrim - Patch.bsa")
            (reference / "Data" / "Skyrim - Patch.bsa").write_bytes(wrong_bytes)
            repairs, unresolved = _find_verified_ssevss_repairs(
                game, manifest, {"Data/Skyrim - Patch.bsa"}, reference_roots=[reference],
            )
            self.assertFalse(repairs)
            self.assertEqual(unresolved, ["Data/Skyrim - Patch.bsa"])

    def test_reference_repair_can_reuse_a_previous_bridge_patch_backup(self):
        import hashlib
        from mo2_vortex_bridge.skyrim_patch_sources import _find_verified_ssevss_repairs
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Selected"
            backup_root = base / "backups" / "patches"
            saved = backup_root / "patch_20260101" / "files" / "Data" / "Skyrim - Patch.bsa"
            game.mkdir()
            saved.parent.mkdir(parents=True)
            expected = b"exact source version backup content"
            saved.write_bytes(expected)
            manifest = [("Data/Skyrim - Patch.bsa", hashlib.sha256(expected).hexdigest())]
            repairs, unresolved = _find_verified_ssevss_repairs(
                game, manifest, {"Data/Skyrim - Patch.bsa"}, backup_root=backup_root,
            )
            self.assertFalse(unresolved)
            self.assertEqual(repairs["Data/Skyrim - Patch.bsa"], saved)

    def test_documented_1597_downgrade_cleanup_is_scoped_to_working_tree(self):
        from mo2_vortex_bridge.skyrim_patch_sources import _cleanup_ssevss_downgrade_artifacts
        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp) / "stage"
            cache = stage / "Data" / "ShaderCache"
            cache.mkdir(parents=True)
            (cache / "shader.bin").write_bytes(b"old shader cache")
            _cleanup_ssevss_downgrade_artifacts(stage, "1.5.97")
            self.assertFalse(cache.exists())
            cache.mkdir(parents=True)
            (cache / "shader.bin").write_bytes(b"must remain for newer target")
            _cleanup_ssevss_downgrade_artifacts(stage, "1.7.104")
            self.assertTrue((cache / "shader.bin").is_file())

    def test_appdata_content_catalog_is_backed_up_before_cleanup(self):
        from unittest.mock import patch
        from mo2_vortex_bridge.skyrim_patch_sources import (
            _apply_ssevss_external_cleanup, _prepare_ssevss_external_cleanup,
        )
        with tempfile.TemporaryDirectory() as temp:
            local_appdata = Path(temp) / "LocalAppData"
            catalog = local_appdata / "Skyrim Special Edition" / "ContentCatalog.txt"
            catalog.parent.mkdir(parents=True)
            catalog.write_bytes(b"old version catalog")
            with patch.dict("os.environ", {"LOCALAPPDATA": str(local_appdata)}), \
                 patch.object(sources, "patch_storage_root", return_value=Path(temp) / "BridgeData"):
                cleanup = _prepare_ssevss_external_cleanup("1.5.97", "steam", backup_enabled=True)
                self.assertIsNotNone(cleanup)
                self.assertTrue(catalog.is_file())
                saved = cleanup[1]
                self.assertEqual(saved.read_bytes(), catalog.read_bytes())
                _apply_ssevss_external_cleanup(cleanup)
            self.assertFalse(catalog.exists())
            self.assertTrue(saved.is_file())

    def test_appdata_content_catalog_uses_temporary_backup_when_persistent_backup_is_disabled(self):
        from mo2_vortex_bridge.skyrim_patch_sources import (
            _apply_ssevss_external_cleanup, _prepare_ssevss_external_cleanup,
        )
        with tempfile.TemporaryDirectory() as temp:
            local_appdata = Path(temp) / "LocalAppData"
            work = Path(temp) / "patch-work"
            catalog = local_appdata / "Skyrim Special Edition" / "ContentCatalog.txt"
            catalog.parent.mkdir(parents=True)
            work.mkdir()
            catalog.write_bytes(b"catalog to remove after a successful downgrade")
            with patch.dict("os.environ", {"LOCALAPPDATA": str(local_appdata)}):
                cleanup = _prepare_ssevss_external_cleanup(
                    "1.5.97", "steam", backup_enabled=False, temporary_root=work,
                )
                self.assertIsNotNone(cleanup)
                self.assertFalse(cleanup[2])
                self.assertEqual(cleanup[1].read_bytes(), catalog.read_bytes())
                _apply_ssevss_external_cleanup(cleanup)
            self.assertFalse(catalog.exists())
            self.assertTrue(cleanup[1].is_file())
            import shutil
            shutil.rmtree(work)
            self.assertFalse(cleanup[1].exists())

    def test_parse_hpatchz_version_detects_progress_capable_release(self):
        self.assertEqual(sources._parse_hpatchz_version("hpatchz v4.12.0"), (4, 12, 0))
        self.assertEqual(sources._parse_hpatchz_version("HDiffPatch hpatchz 5.1.3"), (5, 1, 3))
        self.assertEqual(sources._parse_hpatchz_version("hpatchz v4.11"), (4, 11, 0))
        self.assertIsNone(sources._parse_hpatchz_version("unknown patcher"))

    def test_hpatchz_progress_parser_handles_carriage_returns_ansi_and_chunk_boundaries(self):
        percentages = []
        parser = sources._HpatchzProgressParser(percentages.append)
        parser.feed("\r  patch progress: [======] 2")
        parser.feed("0.5%\r\x1b[?25l  patch progress: [================] 100.0%\r")
        self.assertEqual(percentages, [20.5, 100.0])
        self.assertEqual(parser.last_percent, 100.0)

    def test_hpatchz_uses_conpty_for_412_and_reports_native_progress(self):
        import subprocess
        from mo2_vortex_bridge import windows_conpty

        progress_updates = []

        def fake_conpty(command, **kwargs):
            kwargs["on_output"]("\r  patch progress: [========] 42.5%\r")
            kwargs["on_output"]("\r  patch progress: [================] 100.0%\r")
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(sources, "_get_hpatchz_version", return_value=(4, 12, 0)), \
             patch.object(windows_conpty, "run_pseudoconsole", side_effect=fake_conpty) as conpty_runner:
            result = sources._run_hpatchz_with_progress(
                ["hpatchz.exe", "-f", ".", "patch.diff", "."], Path("hpatchz.exe"),
                progress_detail=lambda phase, done, total: progress_updates.append((phase, done, total)),
                runner=subprocess.run,
            )

        self.assertEqual(result.returncode, 0)
        conpty_runner.assert_called_once()
        self.assertIn(("Apply delta patch (SSEVSS / hpatchz; current file)", 425, 1000), progress_updates)
        self.assertIn(("Apply delta patch (SSEVSS / hpatchz; current file)", 1000, 1000), progress_updates)

    def test_hpatchz_old_version_uses_hidden_indeterminate_fallback(self):
        import subprocess
        import sys

        messages = []
        progress_updates = []
        with patch.object(sources, "_get_hpatchz_version", return_value=(4, 11, 9)):
            result = sources._run_hpatchz_with_progress(
                [sys.executable, "-c", "print('fallback-ok')"], Path(sys.executable),
                progress=messages.append,
                progress_detail=lambda phase, done, total: progress_updates.append((phase, done, total)),
                runner=subprocess.run,
            )
        self.assertEqual(result.returncode, 0)
        self.assertIn("fallback-ok", result.stdout)
        self.assertTrue(any("4.12.0" in message for message in messages))
        self.assertIn(("Apply delta patch (SSEVSS / hpatchz; current file)", 0, 0), progress_updates)

    def test_hpatchz_unavailable_conpty_falls_back_without_console(self):
        import subprocess
        import sys
        from mo2_vortex_bridge import windows_conpty

        messages = []
        with patch.object(sources, "_get_hpatchz_version", return_value=(4, 12, 0)), \
             patch.object(windows_conpty, "run_pseudoconsole", side_effect=windows_conpty.ConPtyUnavailable("unsupported")):
            result = sources._run_hpatchz_with_progress(
                [sys.executable, "-c", "print('no-conpty-fallback')"], Path(sys.executable),
                progress=messages.append, runner=subprocess.run,
            )
        self.assertEqual(result.returncode, 0)
        self.assertIn("no-conpty-fallback", result.stdout)
        self.assertTrue(any("without a visible console window" in message for message in messages))

    def test_pseudoconsole_module_reports_unsupported_non_windows_host(self):
        from mo2_vortex_bridge.windows_conpty import ConPtyUnavailable, run_pseudoconsole
        with patch("mo2_vortex_bridge.windows_conpty.os.name", "posix"):
            with self.assertRaises(ConPtyUnavailable):
                run_pseudoconsole(["hpatchz.exe", "-v"])

    def test_hpatchz_windows_launch_suppresses_console_window(self):
        class FakeStartupInfo:
            def __init__(self):
                self.dwFlags = 0
                self.wShowWindow = None

        with patch.object(sources.subprocess, "STARTUPINFO", FakeStartupInfo, create=True), \
             patch.object(sources.subprocess, "STARTF_USESHOWWINDOW", 1, create=True), \
             patch.object(sources.subprocess, "SW_HIDE", 0, create=True), \
             patch.object(sources.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True):
            kwargs = sources._hpatchz_no_console_kwargs(platform_name="nt")

        self.assertEqual(kwargs["creationflags"], 0x08000000)
        self.assertIsInstance(kwargs["startupinfo"], FakeStartupInfo)
        self.assertTrue(kwargs["startupinfo"].dwFlags & 1)
        self.assertEqual(kwargs["startupinfo"].wShowWindow, 0)
        self.assertEqual(sources._hpatchz_no_console_kwargs(platform_name="posix"), {})

    def test_hpatchz_directory_info_reads_new_reference_size(self):
        from types import SimpleNamespace
        from mo2_vortex_bridge.skyrim_patch_sources import _hpatchz_directory_reference_sizes
        result = SimpleNamespace(returncode=0, stdout="new path count: 40\nnewRefSize: 16078687648\n", stderr="")
        _old_size, new_size = _hpatchz_directory_reference_sizes(
            Path("hpatchz.exe"), Path("patch.diff"), runner=lambda *_a, **_k: result,
        )
        self.assertEqual(new_size, 16078687648)

    def test_hpatchz_directory_info_reads_old_and_new_reference_sizes(self):
        from types import SimpleNamespace
        from mo2_vortex_bridge.skyrim_patch_sources import _hpatchz_directory_reference_sizes
        result = SimpleNamespace(
            returncode=0,
            stdout="oldRefSize: 13547435626\nnewRefSize: 16078687648\n",
            stderr="",
        )
        sizes = _hpatchz_directory_reference_sizes(
            Path("hpatchz.exe"), Path("patch.diff"), runner=lambda *_a, **_k: result,
        )
        self.assertEqual(sizes, (13547435626, 16078687648))

    def test_apply_repairs_missing_source_from_reference_and_runs_hpatchz_in_place_on_stage(self):
        import hashlib
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Skyrim"
            reference = base / "Reference"
            game.mkdir()
            reference_data = reference / "Data"
            reference_data.mkdir(parents=True)
            exe_bytes = b"valid source executable bytes"
            missing_bytes = b"genuine source BSA data"
            (game / "SkyrimSE.exe").write_bytes(exe_bytes)
            (game / "old-version-only.bin").write_bytes(b"removed by the directory diff")
            (reference_data / "required.bsa").write_bytes(missing_bytes)
            patch_zip = base / "Steam-1.5.97-To-1.7.104.zip"
            exe_hash = hashlib.sha256(exe_bytes).hexdigest()
            bsa_hash = hashlib.sha256(missing_bytes).hexdigest()
            with zipfile.ZipFile(patch_zip, "w") as archive:
                archive.writestr("Steam-1.5.97-To-1.7.104.diff", b"dummy diff")
                archive.writestr("hpatchz.exe", b"dummy patcher")
                archive.writestr(
                    "Steam-1.5.97.sha256",
                    f"{exe_hash} *SkyrimSE.exe\n{bsa_hash} *Data\\required.bsa\n",
                )
            calls = []
            def fake_runner(command, **kwargs):
                calls.append((list(command), kwargs))
                if "-info" in command:
                    return SimpleNamespace(returncode=0, stdout="newRefSize: 2048\n", stderr="")
                staged_root = Path(command[-3])
                (staged_root / "old-version-only.bin").unlink()
                (staged_root / "target-version-only.bin").write_bytes(b"added by the directory diff")
                return SimpleNamespace(returncode=0, stdout="patch success", stderr="")
            with patch.object(sources, "_is_windows_host", return_value=True), \
                 patch.object(sources, "read_windows_file_version", side_effect=["1.5.97.0", "1.7.104.0"]), \
                 patch.object(sources.shutil, "disk_usage", return_value=SimpleNamespace(free=10**12)):
                sources.apply_ssevss_patch(
                    game, patch_zip, "1.5.97", "1.7.104", store="steam",
                    backup_enabled=False, reference_roots=[reference], runner=fake_runner,
                )
            patch_call = next(call[0] for call in calls if "-info" not in call[0])
            self.assertEqual(patch_call[-3], patch_call[-1])
            self.assertIn("-f", patch_call)
            self.assertEqual((game / "Data" / "required.bsa").read_bytes(), missing_bytes)
            self.assertEqual((game / "SkyrimSE.exe").read_bytes(), exe_bytes)
            self.assertFalse((game / "old-version-only.bin").exists())
            self.assertEqual((game / "target-version-only.bin").read_bytes(), b"added by the directory diff")

    def test_manifest_parser_rejects_path_traversal_and_duplicate_entries(self):
        from mo2_vortex_bridge.skyrim_patch_sources import _parse_sha256_manifest
        digest = "0" * 64
        with tempfile.TemporaryDirectory() as temp:
            manifest = Path(temp) / "Steam-1.5.97.sha256"
            manifest.write_text(f"{digest} *../outside.exe\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Unsafe file path"):
                _parse_sha256_manifest(manifest)
            manifest.write_text(
                f"{digest} *SkyrimSE.exe\n{digest} *skyrimse.exe\n", encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "Duplicate file path"):
                _parse_sha256_manifest(manifest)

    def test_source_manifest_lookup_requires_exact_store_and_source_version(self):
        from mo2_vortex_bridge.skyrim_patch_sources import _find_ssevss_source_manifest
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            steam_manifest = base / "Steam-1.5.97.sha256"
            steam_manifest.write_text("x", encoding="utf-8")
            self.assertEqual(
                _find_ssevss_source_manifest(base, "steam", "1.5.97"),
                steam_manifest,
            )
            with self.assertRaisesRegex(RuntimeError, "GOG-1.5.97.sha256"):
                _find_ssevss_source_manifest(base, "gog", "1.5.97")

    def test_apply_stops_before_working_copy_when_source_manifest_finds_missing_file(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            game = base / "Skyrim"
            game.mkdir()
            (game / "SkyrimSE.exe").write_bytes(b"valid source executable bytes")
            patch_zip = base / "Steam-1.5.97-To-1.7.104.zip"
            import hashlib
            digest = hashlib.sha256((game / "SkyrimSE.exe").read_bytes()).hexdigest()
            with zipfile.ZipFile(patch_zip, "w") as archive:
                archive.writestr("Steam-1.5.97-To-1.7.104.diff", b"dummy diff")
                archive.writestr("hpatchz.exe", b"dummy patcher")
                archive.writestr(
                    "Steam-1.5.97.sha256",
                    f"{digest} *SkyrimSE.exe\n{'0' * 64} *Data\\required.bsa\n",
                )
            with patch.object(sources, "_is_windows_host", return_value=True), \
                 patch.object(sources, "read_windows_file_version", return_value="1.5.97.0"), \
                 patch.object(sources.shutil, "disk_usage", return_value=SimpleNamespace(free=10**12)), \
                 patch.object(sources, "_copy_tree_with_progress") as copy_mock:
                with self.assertRaisesRegex(RuntimeError, r"Data/required\.bsa"):
                    sources.apply_ssevss_patch(
                        game, patch_zip, "1.5.97", "1.7.104", store="steam"
                    )
                copy_mock.assert_not_called()
            self.assertEqual((game / "SkyrimSE.exe").read_bytes(), b"valid source executable bytes")
            self.assertFalse(any(path.name.startswith(".MVTB_SSEVSS_") for path in base.iterdir()))
