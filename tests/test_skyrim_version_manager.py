# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge.skyrim_version_manager import (
    RELIQUARY_DRIVER_SOURCE,
    ReliquaryRuntime,
    _expected_sha256,
    _find_app_root,
    _parse_release,
    _safe_extract,
    _sha256_file,
    _refresh_catalog,
    compare_build_versions,
)
from mo2_vortex_bridge.skyrim_version_gui import _decode_fields, _version_sort_key
from mo2_vortex_bridge.localization import configure_localization


class SkyrimVersionManagerTests(unittest.TestCase):
    def setUp(self):
        language_root = Path(__file__).resolve().parents[1] / "languages"
        catalogs = {
            path.stem: json.loads(path.read_text(encoding="utf-8"))
            for path in language_root.glob("*.json")
        }
        configure_localization(catalogs, "en")

    def test_release_metadata_selects_windows_x64_asset_and_checksum_file(self):
        release = {
            "tag_name": "v1.0.1",
            "assets": [
                {"name": "Reliquary-1.0.1-win-x64.zip", "browser_download_url": "https://github.com/halgari/reliquary/releases/download/v1.0.1/Reliquary-1.0.1-win-x64.zip", "size": 1234},
                {"name": "SHA256SUMS", "browser_download_url": "https://github.com/halgari/reliquary/releases/download/v1.0.1/SHA256SUMS", "size": 100},
            ],
        }
        name, url, sums = _parse_release(release)
        self.assertEqual(name, "Reliquary-1.0.1-win-x64.zip")
        self.assertIn("Reliquary-1.0.1-win-x64.zip", url)
        self.assertTrue(sums.endswith("/SHA256SUMS"))

    def test_release_metadata_rejects_non_github_or_unbounded_assets(self):
        with self.assertRaises(ValueError):
            _parse_release({"tag_name": "v1", "assets": [
                {"name": "Reliquary-1-win-x64.zip", "browser_download_url": "https://evil.example/x.zip", "size": 10},
                {"name": "SHA256SUMS", "browser_download_url": "https://github.com/x/SHA256SUMS", "size": 10},
            ]})

    def test_expected_checksum_matches_only_exact_asset_filename(self):
        digest = "a" * 64
        self.assertEqual(_expected_sha256(f"{digest}  other.zip\n{digest} *Reliquary-win-x64.zip\n", "Reliquary-win-x64.zip"), digest)
        with self.assertRaises(ValueError):
            _expected_sha256(f"{digest}  not-it.zip\n", "Reliquary-win-x64.zip")

    def test_safe_extract_creates_release_tree(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive_path = root / "runtime.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("Reliquary/Reliquary.exe", b"exe")
                archive.writestr("Reliquary/app/reliquary.jar", b"jar")
            output = root / "out"
            _safe_extract(archive_path, output)
            self.assertEqual((output / "Reliquary" / "Reliquary.exe").read_bytes(), b"exe")

    def test_safe_extract_rejects_parent_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive_path = root / "unsafe.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("../escape.txt", b"no")
            with self.assertRaises(ValueError):
                _safe_extract(archive_path, root / "out")
            self.assertFalse((root / "escape.txt").exists())

    def test_find_app_root_requires_complete_portable_app_image(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Reliquary"
            (root / "runtime" / "bin").mkdir(parents=True)
            (root / "app").mkdir()
            (root / "Reliquary.exe").write_bytes(b"exe")
            (root / "runtime" / "bin" / "java.exe").write_bytes(b"java")
            self.assertIsNone(_find_app_root(root))
            (root / "app" / "reliquary.jar").write_bytes(b"jar")
            found = _find_app_root(root)
            self.assertIsNotNone(found)
            self.assertEqual(found[0], root)

    def test_sha256_is_streamed_and_matches_hashlib(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "payload.bin"
            payload = b"steam-build-content" * 5000
            path.write_bytes(payload)
            import hashlib
            self.assertEqual(_sha256_file(path), hashlib.sha256(payload).hexdigest())

    def test_build_comparison_identifies_upgrade_downgrade_and_equal_versions(self):
        self.assertEqual(compare_build_versions("1.5.97", "1.6.1170"), -1)
        self.assertEqual(compare_build_versions("1.7.104", "1.6.1170"), 1)
        self.assertEqual(compare_build_versions("1.6.1170.0", "1.6.1170"), 0)
        self.assertIsNone(compare_build_versions("unknown", "1.6.1170"))

    def test_runtime_environment_isolated_and_command_uses_bundled_java(self):
        runtime = ReliquaryRuntime(
            "v1", Path("root"), Path("Reliquary.exe"), Path("java.exe"), Path("reliquary.jar"),
            Path("driver"), Path("config"), Path("data"),
        )
        env = runtime.environment()
        self.assertEqual(env["XDG_CONFIG_HOME"], "config")
        self.assertEqual(env["XDG_DATA_HOME"], "data")
        command = runtime.command("identify", "C:/Skyrim")
        self.assertEqual(command[0], "java.exe")
        self.assertEqual(command[-2:], ["identify", "C:/Skyrim"])
        self.assertIn("mvtb.reliquary.driver", command)

    def test_catalog_refresh_can_fall_back_to_reliquary_bundled_catalog(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = ReliquaryRuntime(
                "v1", Path(temp), Path("Reliquary.exe"), Path("java.exe"), Path("reliquary.jar"),
                Path(temp) / "driver", Path(temp) / "config", Path(temp) / "data",
            )
            progress: list[str] = []
            with patch("mo2_vortex_bridge.skyrim_version_manager._read_url", side_effect=OSError("offline")):
                _refresh_catalog(runtime, progress.append)
            self.assertTrue(any("bundled version catalog" in value for value in progress))

    def test_driver_uses_reliquary_hash_detection_and_prewrite_plan_confirmation(self):
        self.assertIn("local/catalog-candidates", RELIQUARY_DRIVER_SOURCE)
        self.assertIn("local/hash-paths", RELIQUARY_DRIVER_SOURCE)
        self.assertIn("switch/run!", RELIQUARY_DRIVER_SOURCE)
        self.assertIn("(defn do-download [destination target-id]", RELIQUARY_DRIVER_SOURCE)
        self.assertIn(":from nil", RELIQUARY_DRIVER_SOURCE)
        self.assertIn('"download" (do-download (second args) (nth args 2 nil))', RELIQUARY_DRIVER_SOURCE)
        self.assertIn('(emit "PLAN"', RELIQUARY_DRIVER_SOURCE)
        self.assertIn("(read-line)", RELIQUARY_DRIVER_SOURCE)
        self.assertIn("(shutdown-agents)", RELIQUARY_DRIVER_SOURCE)
        # Catch malformed embedded Clojure before shipping: Python compileall
        # cannot validate the source string passed to clojure.main.
        stack = []
        pairs = {")": "(", "]": "[", "}": "{"}
        in_string = False
        escaped = False
        in_comment = False
        for char in RELIQUARY_DRIVER_SOURCE:
            if char == "\n":
                in_comment = False
                continue
            if in_comment:
                continue
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == ";":
                in_comment = True
            elif char == '"':
                in_string = True
            elif char in "([{":
                stack.append(char)
            elif char in ")]}":
                self.assertTrue(stack, f"unexpected {char} in embedded Clojure source")
                self.assertEqual(stack.pop(), pairs[char])
        self.assertFalse(in_string, "unterminated string in embedded Clojure source")
        self.assertEqual(stack, [], "unbalanced delimiters in embedded Clojure source")

    def test_driver_protocol_decodes_version_fields(self):
        raw = [base64.b64encode(value.encode()).decode() for value in ("1.6.1170", "Steam Build")]
        self.assertEqual(_decode_fields(raw), ["1.6.1170", "Steam Build"])
        self.assertEqual(_version_sort_key("1.7.104"), (1, 7, 104))


if __name__ == "__main__":
    unittest.main()
