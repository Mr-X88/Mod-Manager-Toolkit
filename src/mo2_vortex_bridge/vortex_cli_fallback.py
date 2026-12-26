"""Emergency path of the CLI write method into ``state.v2`` itself.

The CLI method works through ``Vortex.exe`` alone. This module is the only place
where it may open the database, and only for two cases:

* ``read``: ``--get`` gave no usable answer, or its answer does not match. The
  database is copied first and only the copy is opened.
* ``repair``: ``--merge`` was repeated and the result is still incomplete.

Every use is logged with its reason and listed in the transfer report. The direct
database method does not need this module and must not import it.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterable

from .vortex_leveldb import VortexLevelDB, copy_leveldb_snapshot, write_vortex_leveldb_cleanup


class DatabaseFallback:
    """Guarded database access for one CLI transfer. ``uses`` goes into the report."""

    def __init__(
        self, target_root: Path, logger: logging.Logger, *,
        guard: Callable[[], None], db_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.target_root = target_root
        self.logger = logger
        self.guard = guard
        self.db_factory = db_factory
        self.uses: list[dict[str, Any]] = []

    @property
    def available(self) -> bool:
        """A file-backed ``state.v2`` cannot be opened by this program."""
        return (self.target_root / "state.v2").is_dir()

    def _begin(self, action: str, reason: str) -> dict[str, Any]:
        use = {"action": action, "reason": reason, "status": "failed"}
        self.uses.append(use)
        self.logger.warning("Vortex CLI method falls back to the database: action=%s reason=%s", action, reason)
        self.guard()
        return use

    def read(self, reason: str) -> dict[str, Any]:
        """Read the state from a private copy; the live database is not opened."""
        use = self._begin("read", reason)
        with tempfile.TemporaryDirectory(prefix="mvtb-vortex-state-") as temporary:
            copy = Path(temporary) / "state.v2"
            copy_leveldb_snapshot(self.target_root / "state.v2", copy)
            with VortexLevelDB(copy, db_factory=self.db_factory, logger=self.logger, read_only=True) as database:
                state = database.read_state()
        use["status"] = "completed"
        return state

    def repair(self, patch: dict[str, Any], delete: Iterable[tuple[str, ...]], reason: str) -> int:
        """Write exactly the records of this transfer. Nothing is guessed or added."""
        use = self._begin("repair", reason)
        rows = write_vortex_leveldb_cleanup(
            self.target_root, patch, ["###".join(path) for path in delete], self.logger, db_factory=self.db_factory,
        )
        use.update(status="completed", rows=rows)
        return rows
