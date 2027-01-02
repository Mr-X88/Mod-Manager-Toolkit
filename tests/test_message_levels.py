"""A problem MMT solves itself is information; ERROR means that something did not work."""
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import logging
import zipfile
from pathlib import Path

import pytest

from test_dependency_cycles_and_vortex_plugin_import import DEFAULT_ROWS, _manifest_mod
from test_wabbajack_builtin import _archive, _serve

from mo2_vortex_bridge import mod_file_copy, wabbajack, wabbajack_fetch
from mo2_vortex_bridge.mod_order import vortex_rules_to_mo2_order
from mo2_vortex_bridge.wabbajack_downloads import ManualDownloadsRequired

LOGGER = logging.getLogger("test.levels")


def _levels(caplog, text: str) -> list[int]:
    return [record.levelno for record in caplog.records if text in record.getMessage()]


def test_copying_without_robocopy_is_no_warning(tmp_path: Path, monkeypatch, caplog):
    def missing(*_args, **_kwargs):
        raise FileNotFoundError("robocopy")
    monkeypatch.setattr(mod_file_copy, "_robocopy_copy", missing)
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.txt").write_text("a", encoding="utf-8")
    with caplog.at_level(logging.INFO, LOGGER.name):
        mod_file_copy.copy_mod_file_inventory(
            source, tmp_path / "target", [(source / "a.txt", "a.txt", 1)], LOGGER, platform_name="nt")
    assert (tmp_path / "target" / "a.txt").read_text(encoding="utf-8") == "a"
    assert _levels(caplog, "Robocopy is unavailable") == [logging.INFO]


def test_only_the_last_failed_download_is_a_warning(tmp_path: Path, monkeypatch, caplog):
    _serve(monkeypatch, {"https://files.example/wrong.zip": b"wrOng"})
    with caplog.at_level(logging.INFO, LOGGER.name), pytest.raises(ManualDownloadsRequired):
        wabbajack_fetch.fetch_archives([_archive("wrong.zip", b"right")], tmp_path, LOGGER)
    levels = _levels(caplog, "Download failed")
    assert len(levels) > 1 and levels[-1] == logging.WARNING and set(levels[:-1]) == {logging.INFO}


def test_a_refused_download_is_a_warning_at_once(tmp_path: Path, monkeypatch, caplog):
    _serve(monkeypatch, {})
    with caplog.at_level(logging.INFO, LOGGER.name), pytest.raises(ManualDownloadsRequired):
        wabbajack_fetch.fetch_archives([_archive("gone.zip", b"gone")], tmp_path, LOGGER)
    assert _levels(caplog, "Download failed") == [logging.WARNING]


def test_rule_cycles_are_warnings_because_the_transfer_continues(caplog):
    records = {f"source-{name}": _manifest_mod(name.upper(), "1.0", f"{name}.7z", key=f"source-{name}", rules=[{
        "type": "after", "reference": {"id": f"source-{other}", "customFileName": other.upper(), "version": "1.0"}}])
        for name, other in (("a", "b"), ("b", "a"))}
    matched = [{"modRef": ref, "targetName": ref} for ref in records]
    with caplog.at_level(logging.INFO, LOGGER.name):
        vortex_rules_to_mo2_order(matched, records, LOGGER, matching_rows=DEFAULT_ROWS)
    assert set(_levels(caplog, "mod-rule cycle")) == {logging.WARNING}
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_an_unreadable_wabbajack_list_says_what_is_wrong(tmp_path: Path):
    path = tmp_path / "list.wabbajack"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("modlist", b"\xff\xfe\xff")
    with pytest.raises(ValueError, match="Could not read the embedded Wabbajack modlist metadata"):
        wabbajack.read_wabbajack_modlist_document(path)
