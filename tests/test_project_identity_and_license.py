from __future__ import annotations

import json
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge import APP_NAME, APP_VERSION, app_display_name
import mo2_vortex_bridge.version as version_module


class ProjectIdentityAndLicenseTests(unittest.TestCase):
    def test_application_name_and_requested_version(self) -> None:
        self.assertEqual(APP_NAME, "Mod Manager Toolkit")
        # This working source tree is based on the audited v0.152 baseline.
        # Implementation work and concept-document revisions do not imply a release bump.
        self.assertEqual(APP_VERSION, "0.152")
        self.assertEqual(app_display_name(), "Mod Manager Toolkit")

    def test_fork_label_is_reflected_in_application_display_name(self) -> None:
        with patch.object(
            version_module,
            "APP_MODIFICATION_LABEL",
            "Modified version by Example Maintainer — 2026-12-13",
        ):
            self.assertEqual(
                app_display_name(),
                "Mod Manager Toolkit — Modified version by Example Maintainer — 2026-12-13",
            )

    def test_python_package_metadata_uses_new_project_name_and_license(self) -> None:
        data = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["name"], "mod-manager-toolkit")
        self.assertEqual(data["project"]["license"], "GPL-3.0-or-later")
        self.assertIn("NOTICE.md", data["project"]["license-files"])
        self.assertIn("mmt", data["project"]["scripts"])
        self.assertIn("mvtb", data["project"]["scripts"])

    def test_license_and_attribution_documents_are_present(self) -> None:
        self.assertIn("GNU GENERAL PUBLIC LICENSE", Path("LICENSE").read_text(encoding="utf-8"))
        notice = Path("NOTICE.md").read_text(encoding="utf-8")
        self.assertIn("sections 7(b) and 7(c)", notice)
        self.assertIn("modified / unofficial version", notice)
        self.assertTrue(Path("FORKING.md").is_file())
        self.assertTrue(Path("UPSTREAM_REPOSITORY_URL.txt").is_file())

    def test_launcher_was_renamed_without_removing_internal_package_namespace(self) -> None:
        self.assertTrue(Path("Mod_Manager_Toolkit.pyw").is_file())
        self.assertFalse(Path("MO2_Vortex_Transfer_Bridge.pyw").exists())
        self.assertTrue(Path("src/mo2_vortex_bridge").is_dir())

    def test_all_language_catalogues_use_new_product_brand(self) -> None:
        for path in sorted(Path("languages").glob("*.json")):
            with self.subTest(language=path.name):
                data = json.loads(path.read_text(encoding="utf-8"))
                translations = data.get("translations", {})
                for key in ("window_title", "app_title", "error_title"):
                    self.assertEqual(translations.get(key), APP_NAME)

    def test_legacy_user_data_and_transfer_formats_remain_stable(self) -> None:
        text = "\n".join(
            p.read_text(encoding="utf-8")
            for p in Path("src/mo2_vortex_bridge").glob("*.py")
        )
        self.assertIn("MO2VortexTransferBridge", text)
        self.assertIn("mo2-vortex-transfer-backup", text)
        self.assertIn("mo2-vortex-transfer-bundle", text)


if __name__ == "__main__":
    unittest.main()
