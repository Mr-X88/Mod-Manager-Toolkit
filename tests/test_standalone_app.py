# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""The program packed into one .exe file: own folders, no pip, own self-test."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from mo2_vortex_bridge import app_paths, backup_manager, dependency_setup, gui, root_injector, skyrim_patch_sources

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def standalone(monkeypatch, tmp_path):
    """Behave like the .exe in tmp_path/app, unpacked by Windows to tmp_path/unpacked."""
    (tmp_path / "app").mkdir()
    (tmp_path / "unpacked").mkdir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "unpacked"), raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "app" / "MMT.exe"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    app_paths._standalone_data_root.cache_clear()
    yield tmp_path
    app_paths._standalone_data_root.cache_clear()


def test_project_folder_is_used_without_an_exe():
    assert app_paths.resource_root() == app_paths.data_root() == ROOT


def test_data_lies_beside_the_exe_and_not_in_the_temporary_folder(standalone):
    assert app_paths.resource_root() == standalone / "unpacked"
    assert gui._project_root() == root_injector.project_root() == skyrim_patch_sources.patch_storage_root() == standalone / "app"
    assert backup_manager.default_backup_directory() == standalone / "app" / "backups"


def test_write_protected_folder_uses_the_user_folder(standalone, monkeypatch):
    monkeypatch.setattr(app_paths, "_is_writable", lambda _folder: False)
    assert app_paths.data_root() == standalone / "local" / "Mod Manager Toolkit"


def test_exe_never_starts_itself_as_pip(standalone):
    def run(*_arguments, **_options):
        raise AssertionError("The .exe is no Python interpreter")

    def missing(_name):
        raise ImportError("not packed")

    assert dependency_setup.ensure_plyvel_next_available(runner=run, importer=missing) == (False, "ImportError: not packed")
    assert dependency_setup.ensure_plyvel_next_available(runner=run, importer=lambda _name: json)[0]


def test_self_test_opens_the_program(tmp_path):
    result = tmp_path / "result.json"
    done = subprocess.run([sys.executable, str(ROOT / "Mod_Manager_Toolkit.pyw"), "--self-test", str(result)],
                          capture_output=True, text=True, timeout=180)
    report = json.loads(result.read_text("utf-8"))
    if "TclError" in report.get("error", ""):
        pytest.skip("no window available")
    assert done.returncode == 0 and report["ok"] and report["languages"] == 20 and report["modules"] > 90, report
