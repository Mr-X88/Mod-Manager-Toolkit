# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Undoing a run must work while another program uses the folder of the mod manager."""
import logging
from pathlib import Path

import pytest

from mo2_vortex_bridge import backup_manager
from mo2_vortex_bridge.user_notifications import UserNoteCollector, user_note

LOGGER = logging.getLogger("test.rollback-in-place")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _tree(root: Path) -> dict[str, str]:
    return {path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
            for path in root.rglob("*") if path.is_file()}


@pytest.fixture
def instance(tmp_path):
    root = tmp_path / "MO2"
    _write(root / "ModOrganizer.ini", "[General]\ngameName=Skyrim Special Edition\n")
    _write(root / "profiles/Default/modlist.txt", "+Mod\n")
    _write(root / "profiles/Default/plugins.txt", "*Mod.esp\n")
    _write(root / "mods/Mod/meta.ini", "[General]\nversion=1.0\n")
    _write(root / "mods/Mod/Mod.esp", "payload")
    _write(root / "logs/mo_interface.log", "log")
    _write(root / "webcache/nexus_cookies.dat", "cookies")
    _write(root / "plugins/__pycache__/tool.pyc", "cache")
    return root


def _backup(instance: Path) -> str:
    return backup_manager.create_manager_backup(
        "MO2", instance, output_path=instance.parent / "state.mvtbackup", include_mod_files=False,
        include_downloads=False, logger=LOGGER,
    )["path"]


def _change(instance: Path) -> None:
    _write(instance / "profiles/Default/modlist.txt", "-Mod\n")
    (instance / "profiles/Default/plugins.txt").unlink()
    _write(instance / "profiles/New/modlist.txt", "+Mod\n")
    (instance / "profiles/New/saves").mkdir()
    _write(instance / "mods/Mod/meta.ini", "[General]\nversion=2.0\n")


def _lock(monkeypatch, *locked: Path) -> None:
    """Behave like Windows for paths that another program uses."""
    rename = Path.rename

    def refuse(self, target):
        if self in locked:
            raise PermissionError(13, "in use", str(self))
        return rename(self, target)
    monkeypatch.setattr(Path, "rename", refuse)
    monkeypatch.setattr(backup_manager.time, "sleep", lambda _seconds: None)


@pytest.mark.parametrize("manual_restore", [False, True])
def test_locked_folder_is_restored_completely(instance, monkeypatch, manual_restore):
    backup, before = _backup(instance), _tree(instance)
    _change(instance)
    _lock(monkeypatch, instance)
    monkeypatch.setattr(backup_manager, "default_backup_directory", lambda: instance.parent / "backups")
    progress = []
    result = backup_manager.restore_manager_backup(
        backup, LOGGER, create_safety_backup=manual_restore,
        progress_callback=lambda current, total, *_rest: progress.append((current, total)),
    )
    assert _tree(instance) == before
    assert not (instance / "profiles/New").exists()
    assert progress[-1][0] == progress[-1][1]
    # Replaced files are kept beside the instance, never deleted.
    (previous,) = result["previous_roots"]
    assert _tree(Path(previous)) == {
        "profiles/Default/modlist.txt": "-Mod\n", "profiles/New/modlist.txt": "+Mod\n",
        "mods/Mod/meta.ini": "[General]\nversion=2.0\n",
    }
    assert not list(instance.parent.glob(".MO2.mvt-restore-*"))


def test_cancel_without_changes_leaves_no_extra_folder(instance):
    backup, before = _backup(instance), _tree(instance)
    result = backup_manager.restore_manager_backup(backup, LOGGER, create_safety_backup=False)
    assert _tree(instance) == before
    assert result["previous_roots"] == []
    assert sorted(path.name for path in instance.parent.iterdir()) == ["MO2", "state.mvtbackup"]


def test_locked_changed_file_changes_nothing(instance, monkeypatch):
    backup = _backup(instance)
    _change(instance)
    changed = _tree(instance)
    _lock(monkeypatch, instance / "profiles/Default/modlist.txt")
    with pytest.raises(PermissionError):
        backup_manager.restore_manager_backup(backup, LOGGER, create_safety_backup=False)
    assert _tree(instance) == changed


def test_vortex_database_is_exchanged_as_a_whole(tmp_path):
    target, stage, previous = tmp_path / "Vortex", tmp_path / "stage", tmp_path / "previous"
    _write(target / "state.v2/CURRENT", "new")
    _write(target / "state.v2/000009.ldb", "new")
    _write(target / "other.txt", "kept")
    _write(stage / "state.v2/CURRENT", "old")
    moves = []
    backup_manager._restore_root_in_place(
        {"kind": "vortex_user_data"}, target, stage, previous, {"manager": "Vortex"}, ["state.v2/CURRENT"], moves,
    )
    assert _tree(target) == {"state.v2/CURRENT": "old", "other.txt": "kept"}
    assert _tree(previous) == {"state.v2/CURRENT": "new", "state.v2/000009.ldb": "new"}
    assert len(moves) == 2


def test_user_is_told_about_an_incomplete_rollback_after_a_cancellation():
    collector = UserNoteCollector()
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "detail", (), None)
    record.__dict__.update(user_note("user_note_rollback_incomplete", backup="state.mvtbackup"))
    collector.emit(record)
    assert collector.notes(successful=False) == [
        ("user_note_rollback_incomplete", {"backup": "state.mvtbackup"}, [])]
