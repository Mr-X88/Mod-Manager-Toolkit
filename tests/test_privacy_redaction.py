# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mo2_vortex_bridge.privacy import (
    redact_sensitive_text, sanitize_diagnostic_value, sanitize_collection_value,
)


class PrivacyRedactionTests(unittest.TestCase):
    def test_redacts_custom_windows_and_unc_paths(self):
        sample = (
            r"destination=D:\Private Install\MO2 Profile status=ready" + "\n"
            + r'Traceback file "C:\Users\Sample Person\AppData\Local\Bridge\main.py"' + "\n"
            + r"share=\\PRIVATE-SERVER\Users\SampleUser\Documents\profile.json"
        )
        cleaned = redact_sensitive_text(sample)
        self.assertNotIn("Private Install", cleaned)
        self.assertNotIn("Sample Person", cleaned)
        self.assertNotIn("PRIVATE-SERVER", cleaned)
        self.assertGreaterEqual(cleaned.count("<local-path>"), 3)
        self.assertIn("status=ready", cleaned)

    def test_redacts_account_secrets_email_and_url_queries(self):
        source = json.dumps({
            "username": "SampleUser",
            "email": "person@example.invalid",
            "api_key": "API-SECRET-123",
            "url": "https://example.invalid/account?token=TOPSECRET",
        })
        cleaned = redact_sensitive_text(source)
        parsed = json.loads(cleaned)
        self.assertEqual(parsed["username"], "<redacted>")
        self.assertEqual(parsed["email"], "<redacted>")
        self.assertEqual(parsed["api_key"], "<redacted>")
        self.assertEqual(parsed["url"], "https://example.invalid/account?<query-redacted>")
        self.assertNotIn("TOPSECRET", cleaned)
        self.assertEqual(
            redact_sensitive_text("Browser URL: https://private-user:private-pass@example.invalid/page"),
            "Browser URL: https://<redacted>@example.invalid/page",
        )
        self.assertIn("<local-path>", redact_sensitive_text("Source file /mnt/private-user/bridge/app.py"))

    def test_sanitizes_structured_diagnostic_reports_without_losing_transfer_details(self):
        value = {
            "modName": "Example Mod",
            "gameId": "skyrimse",
            "sourceProfileName": "My Private Profile",
            "sourceProfileId": "profile-guid-123",
            "vortexProfileGuid": "another-profile-guid",
            "targetFolderPath": r"D:\Games\MO2\mods\Example Mod",
            "username": "SampleUser",
            "author": "Uploader Name",
            "notes": r"Read from C:\Users\SampleUser\AppData\Roaming\state.v2",
        }
        cleaned = sanitize_diagnostic_value(value)
        self.assertEqual(cleaned["modName"], "Example Mod")
        self.assertEqual(cleaned["gameId"], "skyrimse")
        self.assertEqual(cleaned["sourceProfileName"], "<profile>")
        self.assertEqual(cleaned["sourceProfileId"], "<redacted>")
        self.assertEqual(cleaned["vortexProfileGuid"], "<redacted>")
        self.assertEqual(cleaned["targetFolderPath"], "<local-path>")
        self.assertEqual(cleaned["username"], "<redacted>")
        self.assertEqual(cleaned["author"], "Anonymous")
        self.assertNotIn("SampleUser", json.dumps(cleaned))

    def test_collection_payload_keeps_portable_semantics_and_drops_absolute_local_paths(self):
        value = {
            "author": "Uploader Name",
            "localPath": r"D:\Downloads\Example.7z",
            "relativePath": r"meshes\actor\example.nif",
            "password": "do-not-export",
        }
        cleaned = sanitize_collection_value(value)
        self.assertEqual(cleaned["author"], "Anonymous")
        self.assertEqual(cleaned["localPath"], "Example.7z")
        self.assertEqual(cleaned["relativePath"], r"meshes\actor\example.nif")
        self.assertNotIn("password", cleaned)

    def test_user_folders_are_resolved_once_but_follow_environment_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            first, second = Path(folder).resolve() / "first", Path(folder).resolve() / "second"
            for root in (first, second):
                with mock.patch.dict(os.environ, {"APPDATA": str(root)}):
                    redact_sensitive_text(f"note {root}")
                    with mock.patch.object(Path, "resolve", side_effect=AssertionError("resolved again")):
                        self.assertEqual(redact_sensitive_text(f"note {root}"), "note %APPDATA%")

    def test_plain_text_is_unchanged_and_bearer_needs_no_separator(self):
        self.assertEqual(redact_sensitive_text("Mod 001-101 [ok]\r\n"), "Mod 001-101 [ok]\r\n")
        self.assertEqual(redact_sensitive_text("sent BEARER abc123"), "sent Bearer <redacted>")


if __name__ == "__main__":
    unittest.main()
