# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Vortex keeps one download row per file; more rows show a version several times."""
from __future__ import annotations

from copy import deepcopy
import logging
from pathlib import Path

import pytest

from mo2_vortex_bridge import vortex_direct

LOG = logging.getLogger("test.shared-download-rows")
NAME = "Alt 1.0-1-1.zip"


def _record(ref: str) -> dict:
    return {"id": ref, "name": ref, "version": "1.0", "archive": {"fileName": NAME},
            "identifiers": {"nexusModId": 1, "nexusFileId": 2}, "source": {"kind": "nexus"},
            "extensions": {"mo2": {"sourceFolderName": ref}}}


def _run(tmp_path: Path, rows: dict, refs=("Mod",), mods: dict | None = None, content: bytes = b"archive"):
    """Transfer the mods from MO2; both managers use the same downloads folder."""
    downloads = tmp_path / "downloads" / "skyrimse"
    downloads.mkdir(parents=True, exist_ok=True)
    (downloads / NAME).write_bytes(content)
    for ref in refs:
        folder = tmp_path / "MO2" / "mods" / ref
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "file.txt").write_text(ref, encoding="utf-8")
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    state = {"settings": {"downloads": {"path": str(tmp_path / "downloads")}}, "persistent": {
        "mods": {"skyrimse": deepcopy(mods or {})}, "profiles": {}, "downloads": {"files": deepcopy(rows)}}}
    patch, report, _folders, new_mods = vortex_direct._prepare_mod_entries(
        manifest={"source": {"manager": "mo2"}, "game": {"domain": "skyrimse"}, "mods": [_record(ref) for ref in refs],
                  "profiles": [{"name": "Main", "mods": [
                      {"modRef": ref, "enabled": True, "priority": number} for number, ref in enumerate(refs)]}],
                  "extensions": {"transferSelection": {"profile_membership": True}}},
        source_root=tmp_path / "MO2", target_state=state, game_id="skyrimse", staging_root=staging,
        target_profile_name="Imported", use_hardlinks=False, logger=LOG, include_mod_rules=False,
        include_mod_files=True, defer_profile_activation=True, target_user_data_root=tmp_path,
        source_download_directory=downloads, matching_rows=[["name", "version"]])
    written = patch["persistent"].get("downloads", {}).get("files", {})
    return written, new_mods, {**rows, **written}, report


def _row(owner: str | None = None, **values) -> dict:
    row = {"game": ["skyrimse"], "localPath": NAME, "state": "finished", "size": 7, "received": 7, "urls": []}
    if owner:
        row["installed"] = {"gameId": "skyrimse", "modId": owner}
    return {**row, **values}


@pytest.mark.parametrize("owner", [None, "removed mod"])
def test_a_removed_mod_reuses_the_row_of_its_archive(tmp_path: Path, owner):
    written, new_mods, rows, _report = _run(tmp_path, {"old": _row(owner)})
    (key, mod), = new_mods.items()
    assert list(rows) == ["old"] and mod["archiveId"] == "old"
    assert written["old"]["installed"] == {"gameId": "skyrimse", "modId": key}
    # A row which Vortex made by itself knows nothing about the mod page.
    assert written["old"]["modInfo"]["nexus"]["ids"] == {
        "fileId": 2, "gameId": "skyrimspecialedition", "modId": 1}


def test_repeated_transfers_after_a_cleanup_do_not_add_rows(tmp_path: Path):
    _written, _mods, rows, _report = _run(tmp_path / "1", {})
    assert len(rows) == 1
    for number in "23":
        _written, _mods, again, _report = _run(tmp_path / number, rows)
        assert set(again) == set(rows)


def test_variants_share_one_row(tmp_path: Path):
    _written, new_mods, rows, _report = _run(tmp_path, {}, refs=("Mod", "Mod second"))
    assert len(new_mods) == 2 and len(rows) == 1
    assert {mod["archiveId"] for mod in new_mods.values()} == set(rows)


def test_a_variant_named_only_by_its_archive_id_is_no_problem(tmp_path: Path):
    mods = {"Mod": {"id": "Mod", "state": "installed", "installationPath": "Mod", "archiveId": "old",
                    "attributes": {"name": "Mod", "customFileName": "Mod", "version": "1.0"}}}
    (tmp_path / "staging" / "Mod").mkdir(parents=True)
    written, new_mods, rows, _report = _run(tmp_path, {"old": _row("Mod+variant", fileMD5="0" * 32)}, mods=mods)
    assert list(rows) == ["old"] and new_mods["Mod"]["archiveId"] == "old"
    assert "already" not in str(written)


def test_the_row_with_a_file_id_is_preferred_and_the_rest_stays(tmp_path: Path):
    rows = {"a": _row("gone"), "b": _row("gone", modInfo={"nexus": {"ids": {"fileId": 2}}}), "c": _row("gone")}
    written, new_mods, _rows, _report = _run(tmp_path, rows)
    assert list(written) == ["b"] and next(iter(new_mods.values()))["archiveId"] == "b"


@pytest.mark.parametrize("other", [{"localPath": "Other.zip"}, {"game": ["fallout4", "skyrimse"]}, {"game": []}])
def test_rows_of_other_files_are_not_used(tmp_path: Path, other):
    written, _mods, rows, _report = _run(tmp_path, {"old": _row(**other)})
    assert "old" not in written and len(rows) == 2


def test_a_queued_row_is_shared_only_with_a_queued_row():
    queued = _row(state="queued")
    find = vortex_direct._row_of_same_download
    assert find({"done": _row()}, "Mod", "skyrimse", queued) is None
    assert find({"waiting": queued}, "Mod", "skyrimse", queued) == "waiting"
    assert find({"waiting": queued}, "Mod", "skyrimse", _row()) == "waiting"