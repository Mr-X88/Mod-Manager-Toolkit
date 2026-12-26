"""The summary lists only what needs attention, not normal steps."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from mo2_vortex_bridge.companion import export_mo2
from mo2_vortex_bridge.transfer import rollback_created_mo2_mod_folders

LOGGER = logging.getLogger("test-log-warning-levels")


def _group(**names) -> dict:
    return {"steps": [{"name": "Main", "groups": [{"name": "Choice", "type": "SelectExactlyOne", **names}]}]}


@pytest.mark.parametrize("record, level", [
    (_group(plugins=["A"], deselected=["B"]), logging.INFO),  # complete: the missing plugin does not matter
    (_group(plugins=["A"]), logging.WARNING),
    (None, logging.WARNING),
])
def test_missing_fomod_plus_plugin_is_a_warning_only_without_complete_choices(
        tmp_path: Path, caplog, record, level) -> None:
    mod = tmp_path / "mods" / "Mod"
    mod.mkdir(parents=True)
    (mod / "a.esp").write_bytes(b"x")
    value = "" if record is None else "[Plugins]\nfomod%20plus\\fomod=" + json.dumps(record) + "\n"
    (mod / "meta.ini").write_text("[General]\nversion=1\n" + value, encoding="utf-8")
    profile = tmp_path / "profiles" / "P"
    profile.mkdir(parents=True)
    (profile / "modlist.txt").write_text("+Mod\n", encoding="utf-8")
    with caplog.at_level(logging.INFO):
        export_mo2(tmp_path / "mods", profile, "skyrimspecialedition", "P", None, tmp_path / "out.mvtb", LOGGER)
    found = [item for item in caplog.records if item.getMessage().startswith("MO2 FOMOD Plus availability")]
    assert [item.levelno for item in found] == [level]


def test_removing_new_folders_after_a_cancellation_is_no_warning(tmp_path: Path, caplog) -> None:
    (tmp_path / "ModOrganizer.ini").write_text("[General]\n", encoding="utf-8")
    new = tmp_path / "mods" / "New"
    new.mkdir(parents=True)
    with caplog.at_level(logging.INFO):
        rollback_created_mo2_mod_folders([str(new)], tmp_path, LOGGER)
    assert not new.exists()
    assert "Removed newly-created MO2 mod folder" in caplog.text
    assert not [item for item in caplog.records if item.levelno >= logging.WARNING]
