"""Find the current plugin lists of a Vortex profile.

While a profile is in use, Vortex keeps ``plugins.txt`` and ``loadorder.txt`` in
the game's folder below %LOCALAPPDATA%. It copies them into the profile folder
only when it starts the next time or changes the profile, so the copy in the
profile can be out of date after Vortex was closed.

All Vortex instances share the folder of the game. The log of an instance shows
whether it was this one, with this profile, that wrote the files last.

For the same reason new lists in the folder of the profile in use are not enough:
Vortex replaces them at its next start. They must also be in the game's folder.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from bisect import bisect_left
from datetime import datetime
from pathlib import Path
from typing import Any

PLUGIN_LISTS = ("plugins.txt", "loadorder.txt")
_SYNC_MARKERS = ("sync to profile {", "sync from profile {")
# The first lines of a start come before the line with the version.
_START_LINES = 3.0
# The last line of the log and the last written file can differ a little.
_AFTER_LAST_LINE = 3.0


def _timestamp(line: str) -> float | None:
    if len(line) < 24 or line[23] != "Z":
        return None
    try:
        return datetime.fromisoformat(line[:23] + "+00:00").timestamp()
    except ValueError:
        return None


def _sessions(user_data: Path) -> list[dict[str, Any]]:
    """Return start, end and the plugin synchronisations of every logged Vortex run."""
    times: list[float] = []
    sessions: list[dict[str, Any]] = []
    for name in ("vortex1.log", "vortex.log"):  # the older one first
        path = user_data / name
        if path.is_symlink() or not path.is_file():
            continue
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                moment = _timestamp(line)
                if moment is None:
                    continue
                times.append(moment)
                if " Vortex Version " in line[:80]:
                    if sessions:
                        index = bisect_left(times, moment - _START_LINES)
                        sessions[-1]["end"] = max(times[index - 1] if index else 0.0, sessions[-1]["start"])
                    sessions.append({"start": moment, "end": moment, "syncs": []})
                elif sessions and any(marker in line for marker in _SYNC_MARKERS):
                    try:
                        record = json.loads(line[line.index("{"):])
                        sources = [Path(str(item)) for item in record["sourceFiles"]]
                        folder = next(item.parent for item in sources if item.name.casefold() == "plugins.txt")
                        sessions[-1]["syncs"].append((moment, Path(str(record["profilePath"])), folder))
                    except (ValueError, KeyError, TypeError, StopIteration):
                        continue
    if sessions and times:
        sessions[-1]["end"] = times[-1]
    return sessions


def _last_use(user_data: Path, profile_dir: Path) -> tuple[dict[str, Any], Path] | None:
    """Return the Vortex run and the game's folder if this profile was the last one in use."""
    # Without a later run of this instance, its last synchronised profile is still the current one.
    used = [session for session in _sessions(user_data) if session["syncs"]]
    if not used:
        return None
    _moment, current, folder = used[-1]["syncs"][-1]
    return (used[-1], folder) if current.resolve() == profile_dir.resolve() else None


def _written_during(session: dict[str, Any], written: float) -> bool:
    return bool(session["start"] <= written <= session["end"] + _AFTER_LAST_LINE)


def current_plugin_folder(user_data: Path, profile_dir: Path, logger: logging.Logger | None = None) -> Path:
    """Return the folder with the current plugin lists of a profile, usually the profile itself."""
    try:
        last = _last_use(user_data, profile_dir)
        if last is None:
            return profile_dir
        session, folder = last
        live = folder / "plugins.txt"
        if any((folder / name).is_symlink() or not (folder / name).is_file() for name in PLUGIN_LISTS):
            return profile_dir
        written = live.stat().st_mtime
        copy = profile_dir / "plugins.txt"
        if copy.is_file() and copy.stat().st_mtime >= written:
            return profile_dir
        if not _written_during(session, written):
            if logger:
                logger.info("The plugin lists in the game's shared folder were not written by this Vortex profile; "
                            "the lists in the profile folder are used.")
            return profile_dir
    except (OSError, RuntimeError) as exc:
        if logger:
            logger.info("The current plugin lists of Vortex could not be checked: %s", exc)
        return profile_dir
    if logger:
        logger.info("Vortex has not copied its current plugin lists into the profile yet; they are read from %s", folder)
    return folder


def _entries(path: Path) -> list[bytes]:
    lines = [line.strip().lower() for line in path.read_bytes().splitlines()] if path.is_file() else []
    return [line for line in lines if line and not line.startswith(b"#")]


def replaceable_plugin_folder(user_data: Path, profile_dir: Path, logger: logging.Logger) -> Path | None:
    """Return the game's folder if its lists belong to this profile, which Vortex has in use.

    ``None`` means that another Vortex instance or program wrote the lists last,
    or that the folder is unknown. They must then not be replaced.
    """
    try:
        last = _last_use(user_data, profile_dir)
        if last is None:
            return None
        session, folder = last
        if not folder.is_dir() or any((folder / name).is_symlink() for name in PLUGIN_LISTS):
            return None
        live = folder / "plugins.txt"
        if (not live.exists() or _written_during(session, live.stat().st_mtime)
                or _entries(live) == _entries(profile_dir / "plugins.txt")):
            return folder
    except (OSError, RuntimeError) as exc:
        logger.info("The plugin lists in the game's folder could not be checked: %s", exc)
    return None


def _write(target: Path, content: bytes, modified_ns: int) -> None:
    handle, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
        os.utime(name, ns=(modified_ns, modified_ns))
        os.replace(name, target)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def replace_plugin_lists(folder: Path, profile_dir: Path, backup_dir: Path) -> dict[Path, tuple[bytes, int] | None]:
    """Copy the lists of the profile to the game's folder, as Vortex does, and return the old ones."""
    previous: dict[Path, tuple[bytes, int] | None] = {}
    try:
        for name in PLUGIN_LISTS:
            source, target = profile_dir / name, folder / name
            if not source.is_file():
                continue
            old = (target.read_bytes(), target.stat().st_mtime_ns) if target.is_file() else None
            if old is not None:
                backup_dir.mkdir(parents=True, exist_ok=True)
                (backup_dir / name).write_bytes(old[0])
            previous[target] = old
            _write(target, source.read_bytes(), source.stat().st_mtime_ns)
    except OSError:
        restore_plugin_lists(previous)
        raise
    return previous


def restore_plugin_lists(previous: dict[Path, tuple[bytes, int] | None]) -> None:
    for target, old in previous.items():
        if old is None:
            target.unlink(missing_ok=True)
        else:
            _write(target, *old)
