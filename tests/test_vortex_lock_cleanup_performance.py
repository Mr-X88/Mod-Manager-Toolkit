# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from unittest.mock import patch

import pytest

from mo2_vortex_bridge import windows_native
from mo2_vortex_bridge.vortex_direct import (
    DirectVortexMigrationError,
    clear_stale_vortex_leveldb_lock,
)


def _lock(tmp_path):
    lock = tmp_path / "state.v2" / "LOCK"
    lock.parent.mkdir()
    lock.write_text("", encoding="utf-8")
    return lock


def test_stale_lock_cleanup_uses_one_process_enumeration(tmp_path):
    lock = _lock(tmp_path)
    with patch.object(windows_native, "list_processes", return_value=[("explorer.exe", 1)]) as listing:
        assert clear_stale_vortex_leveldb_lock(tmp_path, platform_name="nt") is True
    assert not lock.exists()
    listing.assert_called_once_with()


def test_stale_lock_cleanup_still_refuses_when_vortex_is_running(tmp_path):
    lock = _lock(tmp_path)
    with patch.object(windows_native, "list_processes", return_value=[("Vortex.exe", 456)]):
        with pytest.raises(DirectVortexMigrationError, match="Vortex is still running"):
            clear_stale_vortex_leveldb_lock(tmp_path, platform_name="nt")
    assert lock.exists()


def test_stale_lock_is_kept_when_windows_cannot_list_processes(tmp_path):
    lock = _lock(tmp_path)
    with patch.object(windows_native, "list_processes", side_effect=OSError("denied")):
        with pytest.raises(DirectVortexMigrationError, match="Could not query"):
            clear_stale_vortex_leveldb_lock(tmp_path, platform_name="nt")
    assert lock.exists()
