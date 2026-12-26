# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Every program start selects the direct Vortex database."""
import json

import pytest

from mo2_vortex_bridge import transfer_gui


@pytest.mark.parametrize(("available", "expected"), [("1", "direct_db"), ("0", "cli_merge")])
def test_a_choice_saved_by_an_older_version_is_ignored(tmp_path, monkeypatch, available, expected):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"vortex_write_method": "cli_merge", "mo2_matching_rows": [["name"]]}), "utf-8")
    monkeypatch.setattr(transfer_gui, "_user_settings_path", lambda: settings)
    monkeypatch.setenv("MVTB_PLYVEL_NEXT_AVAILABLE", available)
    assert transfer_gui._default_vortex_write_method() == expected
    transfer_gui._write_user_settings({"collections_matching_rows": [["version"]]})
    assert json.loads(settings.read_text("utf-8")) == {
        "mo2_matching_rows": [["name"]], "collections_matching_rows": [["version"]]}
