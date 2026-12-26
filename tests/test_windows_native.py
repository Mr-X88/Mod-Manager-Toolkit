# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Real Windows calls; nothing here is mocked except where stated."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from mo2_vortex_bridge import vortex_direct, windows_native
from mo2_vortex_bridge.vortex_instance import _create_windows_shortcut, find_vortex_instance_shortcut

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows API")
SOURCE = Path(windows_native.__file__).parent


def test_process_list_contains_this_process_and_follows_start_and_exit():
    processes = windows_native.list_processes()
    assert os.getpid() in {pid for _name, pid in processes}
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        assert child.pid in {pid for _name, pid in windows_native.list_processes()}
    finally:
        child.communicate(b"\n")
    assert child.pid not in {pid for _name, pid in windows_native.list_processes()}


@pytest.mark.parametrize("name", ["Instance2", "Inst ä ü ß", "Инстанс 2", "Bob's $data & (x)"])
def test_shortcut_round_trip_keeps_every_character(tmp_path, name):
    folder = tmp_path / f"Ordner {name}"
    folder.mkdir()
    executable = folder / "Vortex.exe"
    executable.write_bytes(b"x")
    link = folder / f"Vortex {name}.lnk"
    for _attempt in range(2):  # the second call replaces the existing link
        _create_windows_shortcut(link, executable, folder / name)
    target, arguments = windows_native.read_shortcut(link)
    assert Path(target).resolve() == executable.resolve()
    assert arguments == f'--user-data "{folder / name}"'
    assert find_vortex_instance_shortcut([folder], folder / name) == link.resolve()
    assert find_vortex_instance_shortcut([folder], folder / "Instance9") is None


def test_shortcut_works_in_threads_with_either_com_mode(tmp_path):
    import ctypes

    results: list[object] = []

    def work(mode: int) -> None:
        ole32 = ctypes.WinDLL("ole32")
        ole32.CoInitializeEx(None, mode)
        try:
            link = tmp_path / f"{mode}.lnk"
            windows_native.create_shortcut(link, tmp_path / "Vortex.exe", arguments="a b")
            results.append(windows_native.read_shortcut(link)[1])
        except Exception as exc:
            results.append(exc)
        finally:
            ole32.CoUninitialize()

    for mode in (0x0, 0x2):
        thread = threading.Thread(target=work, args=(mode,))
        thread.start()
        thread.join(30)
    assert results == ["a b", "a b"]


def test_damaged_or_unwritable_shortcuts_raise_oserror(tmp_path):
    damaged = tmp_path / "damaged.lnk"
    damaged.write_bytes(b"not a shortcut")
    with pytest.raises(OSError):
        windows_native.read_shortcut(damaged)
    with pytest.raises(OSError):
        windows_native.create_shortcut(tmp_path / "missing folder" / "a.lnk", tmp_path / "Vortex.exe")


def test_manager_check_and_shortcuts_start_no_other_program(tmp_path):
    executable = tmp_path / "Vortex.exe"
    executable.write_bytes(b"x")
    with patch("subprocess.Popen", side_effect=AssertionError("no process may be started")):
        vortex_direct.find_running_mod_managers()
        _create_windows_shortcut(tmp_path / "a.lnk", executable, tmp_path / "Instance2")
        assert find_vortex_instance_shortcut([tmp_path], tmp_path / "Instance2")


def test_program_source_starts_no_command_shell():
    for path in SOURCE.rglob("*.py"):
        text = path.read_text(encoding="utf-8").casefold()
        for word in ("powershell.exe", "encodedcommand", '"tasklist"', "cmd.exe", "comspec", "shell=true"):
            assert word not in text, f"{word} in {path.name}"
