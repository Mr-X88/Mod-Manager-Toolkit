# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge import desktop_export
from mo2_vortex_bridge.profile_data import validate_profile_payload_members as real_validate
from mo2_vortex_bridge.vortex_files import VortexStateFile


LOGGER = logging.getLogger("test.desktop-export-profile-payload")
LOGGER.addHandler(logging.NullHandler())


class DesktopExportProfilePayloadTests(unittest.TestCase):
    def test_vortex_profile_export_runs_profile_payload_validator_before_bundle_creation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            snapshot = VortexStateFile(
                path=root / "state.v2", root=root, kind="test",
                modified_at=datetime.now().astimezone(), age_seconds=0,
            )
            output = root / "profile.mvtb"
            export_data = {
                "mods": [],
                "game": {"id": "skyrimspecialedition", "name": "Skyrim Special Edition"},
                "profile": {"id": "profile", "name": "Active", "features": {}},
                "activeOnlyStats": {},
                "profileMembershipStats": {},
            }
            manifest = {
                "mods": [],
                "profiles": [{"mods": [], "extensions": {}}],
                "extensions": {},
                "package": {},
            }

            def write_bundle(path, _manifest, *, extra_files=None, logger=None):
                Path(path).write_bytes(b"test bundle")

            with (
                patch.object(desktop_export, "vortex_state_to_export", return_value=export_data),
                patch.object(desktop_export, "apply_export_selection", side_effect=lambda data, *_a, **_kw: data),
                patch.object(desktop_export, "vortex_export_to_manifest", return_value=(manifest, {})),
                patch.object(desktop_export, "capture_vortex_profile_payload", return_value=({}, {})),
                patch.object(desktop_export, "create_bundle", side_effect=write_bundle),
                patch.object(desktop_export, "inspect_bundle", return_value={"verified": True, "integrity": "verified"}),
                patch.object(desktop_export, "validate_profile_payload_members", wraps=real_validate) as validator,
            ):
                result = desktop_export.export_vortex_profile(
                    state={}, snapshot=snapshot, game_id="skyrimspecialedition",
                    profile_id="profile", output=output, selection={"fomod": False},
                    logger=LOGGER, readable_json=False,
                )

            validator.assert_called_once_with(manifest["profiles"][0], {}, {"fomod": False})
            self.assertTrue(output.is_file())
            self.assertTrue(result["verified"])


if __name__ == "__main__":
    unittest.main()
