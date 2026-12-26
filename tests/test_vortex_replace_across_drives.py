# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Backups on another drive than the Vortex mods, and versions that differ only in their text."""
from __future__ import annotations

import errno
import logging
import os
import stat
from pathlib import Path

import pytest

from mo2_vortex_bridge import mod_file_copy, vortex_direct

LOGGER = logging.getLogger("test.across-drives")
KEY = "Mod-1"


@pytest.fixture
def two_drives(tmp_path: Path, monkeypatch):
    """Treat ``tmp_path/C`` and ``tmp_path/D`` as two drives: renaming between them fails."""
    real = os.replace

    def replace(source, target):
        if Path(source).relative_to(tmp_path).parts[0] != Path(target).relative_to(tmp_path).parts[0]:
            raise OSError(errno.EXDEV, "other drive", str(source), None, str(target))
        real(source, target)

    monkeypatch.setattr(os, "replace", replace)
    return tmp_path / "C", tmp_path / "D"


def _tree(folder: Path) -> dict[str, str]:
    return {path.relative_to(folder).as_posix(): path.read_text(encoding="utf-8")
            for path in folder.rglob("*") if path.is_file()}


def _staged(drive: Path) -> tuple[Path, Path, dict]:
    staging = drive / "mods"
    (staging / KEY / "sub").mkdir(parents=True)
    (staging / KEY / "sub" / "old.txt").write_text("old", encoding="utf-8")
    (staging / KEY / "sub" / "old.txt").chmod(stat.S_IREAD)
    temporary = staging / ".mvtb-stage-1"
    temporary.mkdir()
    (temporary / "new.txt").write_text("new", encoding="utf-8")
    return staging, temporary, {"stageDestinationByTemporary": {str(temporary): str(staging / KEY)},
                                "stageReplaceExistingByTemporary": {str(temporary): True}}


def test_replace_and_rollback_work_with_the_backup_on_another_drive(two_drives):
    drive_c, drive_d = two_drives
    staging, temporary, report = _staged(drive_d)
    created, replaced = vortex_direct._commit_staged_mod_folders(
        [temporary], report, staging, drive_c / "backup", LOGGER)
    assert _tree(staging) == {f"{KEY}/new.txt": "new"}
    assert _tree(replaced[0][0]) == {"sub/old.txt": "old"}

    vortex_direct._rollback_staged_mod_folders(created, replaced, LOGGER)
    assert _tree(staging) == {f"{KEY}/sub/old.txt": "old"}
    assert [folder.name for folder in staging.iterdir()] == [KEY]


def test_failed_copy_to_another_drive_leaves_the_source_complete(two_drives, monkeypatch):
    drive_c, drive_d = two_drives
    staging, _temporary, _report = _staged(drive_d)
    drive_c.mkdir()

    def full(source, target, **_options):
        Path(target).mkdir()
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(mod_file_copy.shutil, "copytree", full)
    with pytest.raises(OSError, match="disk full"):
        mod_file_copy.move_folder(staging / KEY, drive_c / KEY)
    assert _tree(staging / KEY) == {"sub/old.txt": "old"} and not list(drive_c.iterdir())


def test_other_errors_do_not_trigger_a_copy(tmp_path: Path, monkeypatch):
    def locked(*_arguments):
        raise PermissionError(errno.EACCES, "locked")

    monkeypatch.setattr(os, "replace", locked)
    (tmp_path / "source").mkdir()
    with pytest.raises(PermissionError):
        mod_file_copy.move_folder(tmp_path / "source", tmp_path / "target")
    assert not (tmp_path / "target").exists()


def _prepare(tmp_path: Path, vortex_text: str):
    source, staging = tmp_path / "MO2" / "mods" / "Mod", tmp_path / "staging"
    source.mkdir(parents=True)
    (staging / KEY).mkdir(parents=True)
    (source / "file.txt").write_text("same", encoding="utf-8")
    (source / "meta.ini").write_text("[General]", encoding="utf-8")
    (source / "meta.ini.backup-20261225-071006-733854-2c492994").write_text("[General]", encoding="utf-8")
    (staging / KEY / "file.txt").write_text(vortex_text, encoding="utf-8")
    state = {"settings": {}, "persistent": {"profiles": {}, "mods": {"skyrimse": {KEY: {
        "id": KEY, "state": "installed", "installationPath": KEY,
        "attributes": {"name": KEY, "customFileName": "Mod", "version": "6.11"}}}}}}
    return vortex_direct._prepare_mod_entries(
        manifest={
            "source": {"manager": "mo2"}, "game": {"domain": "skyrimse"},
            "mods": [{"id": "ref", "name": "Mod", "version": "5.2SE", "archive": {"fileName": "mod.zip"},
                      "extensions": {"mo2": {"sourceFolderName": "Mod"}}}],
            "profiles": [{"name": "Main", "mods": [{"modRef": "ref", "enabled": True, "priority": 0}]}],
            "extensions": {"transferSelection": {"profile_membership": True, "version": True}}},
        source_root=tmp_path / "MO2", target_state=state, game_id="skyrimse", staging_root=staging,
        target_profile_name="Imported", use_hardlinks=False, logger=LOGGER, include_mod_rules=False,
        include_mod_files=True, defer_profile_activation=True, matching_rows=[["name"]])


def test_identical_files_are_not_replaced_when_only_the_version_text_differs(tmp_path: Path):
    _patch, report, folders, new_mods = _prepare(tmp_path, "same")
    assert folders == [] and report["filesCopied"] == 0
    assert new_mods[KEY]["attributes"]["version"] == "6.11"


def test_different_files_are_still_replaced_but_without_metadata_backups(tmp_path: Path):
    # Same size, so only the content tells them apart.
    _patch, report, folders, new_mods = _prepare(tmp_path, "diff")
    assert new_mods[KEY]["attributes"]["version"] == "5.2SE"
    assert [_tree(folder) for folder in folders] == [{"file.txt": "same"}] and report["filesCopied"] == 1
