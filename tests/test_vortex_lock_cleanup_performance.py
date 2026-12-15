# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from types import SimpleNamespace

import pytest

from mo2_vortex_bridge.vortex_direct import (
    DirectVortexMigrationError,
    clear_stale_vortex_leveldb_lock,
)


def _runner_for_process_list(stdout: str, calls: list[str]):
    def run(command, **_kwargs):
        executable = str(command[0])
        calls.append(executable.casefold())
        if executable.casefold() == "tasklist":
            return SimpleNamespace(returncode=0, stdout=stdout)
        if executable.casefold() == "powershell.exe":
            return SimpleNamespace(returncode=0, stdout="")
        raise AssertionError(f"Unexpected process-query command: {command}")
    return run


def test_stale_lock_cleanup_uses_one_logical_process_enumeration(tmp_path):
    state_dir = tmp_path / "state.v2"
    state_dir.mkdir()
    lock = state_dir / "LOCK"
    lock.write_text("", encoding="utf-8")
    calls: list[str] = []
    runner = _runner_for_process_list(
        '"explorer.exe","1","Console","1","10 K"\n', calls,
    )

    removed = clear_stale_vortex_leveldb_lock(
        tmp_path, runner=runner, platform_name="nt",
    )

    assert removed is True
    assert not lock.exists()
    # tasklist plus a single CIM fallback is one logical manager enumeration.
    assert calls == ["tasklist", "powershell.exe"]


def test_stale_lock_cleanup_still_refuses_when_vortex_is_running(tmp_path):
    state_dir = tmp_path / "state.v2"
    state_dir.mkdir()
    lock = state_dir / "LOCK"
    lock.write_text("", encoding="utf-8")
    calls: list[str] = []
    runner = _runner_for_process_list(
        '"Vortex.exe","456","Console","1","42,000 K"\n', calls,
    )

    with pytest.raises(DirectVortexMigrationError, match="Vortex is still running"):
        clear_stale_vortex_leveldb_lock(
            tmp_path, runner=runner, platform_name="nt",
        )

    assert lock.exists()
    assert calls == ["tasklist"]
