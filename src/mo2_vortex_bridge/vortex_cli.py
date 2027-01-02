"""Write method "Vortex CLI merge": read and write Vortex through ``Vortex.exe``.

* ``--get`` reads records and is used for the check after the write.
* ``--del`` removes single branches, for example one profile before it is replaced.
* ``--merge`` adds the records of this transfer. Everything else stays as it is.

Vortex's database is only read to plan a transfer, from a private copy. All other
access to it goes through ``vortex_cli_fallback`` and is a last resort. This module
must not import the direct database method.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Iterable

from . import vortex_direct as shared
from .version import APP_VERSION, app_display_name
from .vortex_cli_fallback import DatabaseFallback
from .vortex_direct import DirectVortexMigrationError, DirectVortexPreflight
from .vortex_leveldb import VortexLevelDBError
from .vortex_transfer_steps import Verification, VortexTransfer
from .worker_runtime import OperationCancelled

StatePath = tuple[str, ...]


# -- text format of Vortex's command line ------------------------------------

def cli_path(path: StatePath) -> str:
    """Join a state path for ``--get``/``--del``. Vortex reads ``\\.`` as a literal dot."""
    return ".".join(part.replace(".", "\\.") for part in path)


def parse_cli_rows(output: str, paths: Iterable[StatePath]) -> dict[str, Any]:
    """Return the ``path = <json>`` rows below ``paths`` and ignore all other output.

    Vortex prints start-up messages into the same stream and does not escape dots
    in the printed path.
    """
    wanted = [".".join(path) for path in paths]
    rows: dict[str, Any] = {}
    # Only real line feeds end a row; str.splitlines() would also split at U+2028.
    for line in re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output).split("\n"):
        line = line.rstrip("\r")
        if not any(line.startswith((prefix + ".", prefix + " = ")) for prefix in wanted):
            continue
        # A mod folder name may itself contain " = ". The value is valid JSON.
        position = line.find(" = ")
        while position >= 0:
            try:
                rows[line[:position]] = json.loads(line[position + 3:])
                break
            except json.JSONDecodeError:
                position = line.find(" = ", position + 1)
    return rows


def build_cli_state(rows: dict[str, Any], mod_keys: Iterable[str] = ()) -> dict[str, Any]:
    """Turn printed rows into nested dictionaries.

    Mod keys such as ``SkyUI v5.2-12604`` contain dots, so splitting at every dot
    would invent wrong records. Vortex stores the key again in the record's ``id``;
    those values and ``mod_keys`` tell where a key ends.
    """
    known = set(mod_keys)
    for path, value in rows.items():
        if isinstance(value, str) and path.startswith("persistent.mods.") and path.endswith(f".{value}.id"):
            known.add(value)

    def split(path: str) -> list[str]:
        parts = path.split(".")
        if path.startswith("persistent.mods.") and len(parts) > 4:
            for end in range(len(parts) - 1, 3, -1):
                key = ".".join(parts[3:end])
                if key in known:
                    return [*parts[:3], key, *parts[end:]]
        elif path.startswith("persistent.profiles.") and len(parts) > 5 and parts[3] == "modState":
            # Below a mod key there is exactly one more level (enabled, enabledTime).
            return [*parts[:4], ".".join(parts[4:-1]), parts[-1]]
        return parts

    state: dict[str, Any] = {}
    for path, value in rows.items():
        parts = split(path)
        node = state
        for part in parts[:-1]:
            if not isinstance(node.get(part), dict):
                node[part] = {}
            node = node[part]
        node[parts[-1]] = value
    return state


def vortex_command(executable: Path, target_root: Path, *arguments: str) -> list[str]:
    """Build a command without a redundant ``--user-data`` for Vortex's default folder."""
    def is_folder(variable: str) -> bool:
        base = os.environ.get(variable)
        if not base:
            return False
        folder = Path(base) / "Vortex"
        try:
            return target_root.resolve().samefile(folder.resolve())
        except OSError:
            return os.path.normcase(str(target_root.resolve())) == os.path.normcase(str(folder.resolve()))

    if is_folder("PROGRAMDATA"):
        # --shared selects the machine-wide state; --user-data is for custom folders.
        return [str(executable), "--shared", *arguments]
    if is_folder("APPDATA"):
        return [str(executable), *arguments]
    return [str(executable), "--user-data", str(target_root), *arguments]


class VortexCli:
    """Runs ``Vortex.exe`` for one user-data folder while Vortex is closed."""

    def __init__(
        self, executable: Path, target_root: Path, logger: logging.Logger, *,
        runner: Callable[..., Any] = subprocess.run, launcher: Callable[..., Any] = subprocess.Popen,
        platform_name: str | None = None, managers: Iterable[str] = ("vortex",),
        cancel_check: Callable[[], None] | None = None,
    ) -> None:
        self.executable = executable
        self.target_root = target_root
        self.logger = logger
        self.runner = runner
        self.launcher = launcher
        self.platform = platform_name or os.name
        self.managers = tuple(managers)
        self.cancel_check = cancel_check
        self.help_text = ""
        # An injected runner is a test or an embedding program that has no real processes.
        self.real_process = runner is subprocess.run and self.platform == "nt"

    def guard(self) -> None:
        """Refuse to continue while a manager runs, and clear a leftover LOCK file."""
        if self.real_process:
            shared.ensure_mod_managers_closed(platform_name=self.platform, manager_names=self.managers)
            shared.clear_stale_vortex_leveldb_lock(self.target_root, self.logger, platform_name=self.platform)

    def _run(self, command: list[str], timeout: float) -> Any:
        self.guard()
        try:
            # Vortex prints UTF-8. Without an encoding Windows would garble umlauts.
            result = self.runner(
                command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise DirectVortexMigrationError(f"The Vortex command line did not answer: {exc}") from exc
        if self.real_process:
            _vortex_keeps_running(self.platform)  # helper processes outlive the call by a moment
        self.guard()
        return result

    def require_options(self, *options: str) -> None:
        """Stop before any change when the installed Vortex lacks a needed option."""
        result = self._run([str(self.executable), "--help"], 30)
        self.help_text = f"{getattr(result, 'stdout', '')}\n{getattr(result, 'stderr', '')}"
        missing = [option for option in options if option not in self.help_text]
        if int(getattr(result, "returncode", 1)) != 0 or missing:
            raise DirectVortexMigrationError(
                "The installed Vortex CLI did not confirm support for: " + ", ".join(missing or options)
                + ". No mod files or Vortex data were changed."
            )

    def get(self, *paths: StatePath, mod_keys: Iterable[str] = (), timeout: float = 180) -> dict[str, Any]:
        """Read several branches with one Vortex start. A missing branch is simply absent."""
        arguments = [item for path in paths for item in ("--get", cli_path(path))]
        result = self._run(vortex_command(self.executable, self.target_root, *arguments), timeout)
        output = f"{getattr(result, 'stdout', '') or ''}\n{getattr(result, 'stderr', '') or ''}"
        code = int(getattr(result, "returncode", 1))
        rows = parse_cli_rows(output, paths) if code == 0 else {}
        self.logger.info(
            "Vortex --get: branches=%s exit=%d rows=%d output_chars=%d",
            [".".join(path) for path in paths], code, len(rows), len(output),
        )
        if not rows:
            raise DirectVortexMigrationError(
                f"Vortex --get returned no state rows (exit={code}, output={output.strip()[:300]!r})"
            )
        return build_cli_state(rows, mod_keys)

    def delete(self, paths: Iterable[StatePath], timeout: float = 180) -> None:
        """Remove complete branches. Vortex reports no error for a branch that does not exist."""
        paths = list(paths)
        arguments = [item for path in paths for item in ("--del", cli_path(path))]
        result = self._run(vortex_command(self.executable, self.target_root, *arguments), timeout)
        code = int(getattr(result, "returncode", 1))
        self.logger.info("Vortex --del: branches=%s exit=%d", [".".join(path) for path in paths], code)
        if code != 0:
            raise DirectVortexMigrationError(
                f"Vortex --del failed with exit code {code}: {str(getattr(result, 'stderr', '')).strip()[:600]}"
            )

    def merge(self, document: Path) -> None:
        """Import ``document``. Vortex starts normally afterwards and is closed again."""
        command = [str(self.executable), "--merge", str(document), "--user-data", str(self.target_root)]
        self.guard()
        started = time.perf_counter()
        if not self.real_process:
            result = self._run(command, 240)
            if int(getattr(result, "returncode", 1)) != 0:
                raise DirectVortexMigrationError(
                    f"Vortex --merge failed with exit code {getattr(result, 'returncode', 'unknown')}: "
                    f"{str(getattr(result, 'stderr', '') or getattr(result, 'stdout', '')).strip()[:1200]}"
                )
        else:
            _run_vortex_merge_cli(
                command, self.target_root / "state.v2", self.executable, self.logger,
                process_factory=self.launcher, start_minimized="--start-minimized" in self.help_text,
                cancel_check=self.cancel_check,
            )
            # Vortex was closed before, so any Vortex process now belongs to this merge.
            if _vortex_keeps_running(self.platform):
                raise _VortexMergeProcessError(
                    "The Vortex merge window closed, but a Vortex background process is still running. "
                    "It may be minimized in the system tray. Choose the Vortex tray icon > Exit/Quit, then retry. "
                    "Read-back and rollback are blocked until Vortex is fully closed.",
                    process_stopped=False,
                )
            shared.clear_stale_vortex_leveldb_lock(self.target_root, self.logger, platform_name=self.platform)
        self.logger.info("Vortex CLI --merge completed: elapsed=%.3fs", time.perf_counter() - started)


# -- reading a complete state ------------------------------------------------

def read_vortex_state_via_cli(
    target_user_data: str | Path,
    logger: logging.Logger,
    *,
    executable: str | Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Read the current Vortex state with ``--get``. Works for every database format."""
    target_root = shared.resolve_vortex_user_data_folder(target_user_data)
    cli = VortexCli(shared.discover_vortex_executable(executable), target_root, logger, runner=runner)
    state = cli.get(("persistent",), ("settings",), ("session",), ("app",))
    persistent = state.setdefault("persistent", {})
    for branch in ("mods", "profiles"):  # both are absent in a new Vortex
        persistent.setdefault(branch, {})
        if not isinstance(persistent[branch], dict):
            raise DirectVortexMigrationError(f"Vortex --get returned an invalid persistent.{branch} structure.")
    if not isinstance(state.get("settings"), dict):
        raise DirectVortexMigrationError("Vortex --get returned no settings. No database was changed.")
    logger.info(
        "Vortex state read through the CLI: user-data=%s games=%d profiles=%d",
        target_root, len(persistent["mods"]), len(persistent["profiles"]),
    )
    return state


def create_bridge_vortex_cli_merge_preflight(
    target_user_data: str | Path,
    snapshot_directory: str | Path,
    logger: logging.Logger,
    *,
    db_factory: Callable[..., Any] | None = None,
    vortex_executable: str | Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> DirectVortexPreflight | None:
    """Save the current state of a closed Vortex as JSON, for planning and as a backup.

    The database copy is preferred because it is exact and fast. If it cannot be
    read, for example without plyvel-next, Vortex itself exports the state. An older
    JSON backup is never used instead.
    """
    target_root = shared.resolve_vortex_user_data_folder(target_user_data)
    if (target_root / "state.v2").is_dir():
        preflight = shared.create_vortex_database_snapshot(
            target_root, snapshot_directory, logger, db_factory=db_factory)
        if preflight is not None:
            return preflight
        logger.info("The database copy could not be read; asking Vortex for its state through --get instead.")
    elif not (target_root / "state.v2").is_file():
        logger.error("No Vortex state.v2 database exists in %s", target_root)
        return None
    try:
        state = read_vortex_state_via_cli(target_root, logger, executable=vortex_executable, runner=runner)
    except (DirectVortexMigrationError, OSError) as exc:
        logger.error("Vortex could not export its state through --get; no older JSON backup is used: %s", exc)
        return None
    return shared.write_vortex_state_snapshot(
        state, target_root, snapshot_directory, "bridge-generated-vortex-cli-json", logger)


# -- the merge process -------------------------------------------------------

def _write_compact_merge_document(path: Path, document: dict[str, Any]) -> int:
    """Stream one compact Vortex --merge JSON payload to disk.

    ``json.dump`` avoids creating a second full-size serialized string in
    memory, while compact separators reduce disk I/O for large profiles.
    Whitespace is insignificant to Vortex' JSON parser.
    """
    with Path(path).open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(document, handle, ensure_ascii=False, separators=(",", ":"))
        handle.write("\n")
    return Path(path).stat().st_size


class _VortexMergeProcessError(DirectVortexMigrationError):
    """A merge failure that records whether it is safe to touch the live database."""

    def __init__(self, message: str, *, process_stopped: bool) -> None:
        super().__init__(message)
        self.process_stopped = bool(process_stopped)


def _leveldb_file_fingerprint(
    db_dir: Path, *, include_numbered_wal: bool,
) -> tuple[tuple[str, int, int], ...]:
    """Return LevelDB file metadata, optionally including numbered write-ahead logs."""
    rows: list[tuple[str, int, int]] = []
    ignored = {"lock", "log", "log.old"}
    try:
        if db_dir.is_file():
            # Current Vortex builds persist state.v2 as DuckDB. Its WAL is
            # authoritative while present and must participate in stability
            # monitoring; a transient .tmp is activity-only.
            candidates = [db_dir, Path(str(db_dir) + ".wal")]
            if include_numbered_wal:
                candidates.append(Path(str(db_dir) + ".tmp"))
            for path in candidates:
                try:
                    if path.is_file():
                        stat_result = path.stat()
                        rows.append((path.name, stat_result.st_size, stat_result.st_mtime_ns))
                except OSError:
                    continue
            return tuple(sorted(rows))
        for path in db_dir.rglob("*"):
            try:
                if not path.is_file() or path.name.casefold() in ignored:
                    continue
                # Files such as 000123.log are append-only LevelDB WAL files.
                # They are useful as activity indicators, but their frequent
                # appends/rotation must not reset persistent-state stability.
                if not include_numbered_wal and re.fullmatch(r"\d+\.log", path.name, re.IGNORECASE):
                    continue
                stat_result = path.stat()
                rows.append((str(path.relative_to(db_dir)), stat_result.st_size, stat_result.st_mtime_ns))
            except OSError:
                continue
    except OSError:
        pass
    return tuple(sorted(rows))


def _leveldb_fingerprint(db_dir: Path) -> tuple[tuple[str, int, int], ...]:
    """Fingerprint durable LevelDB files, excluding LOCK, diagnostic logs and numbered WALs."""
    return _leveldb_file_fingerprint(db_dir, include_numbered_wal=False)


def _leveldb_activity_fingerprint(db_dir: Path) -> tuple[tuple[str, int, int], ...]:
    """Fingerprint WAL plus durable files for progress reporting only, never stability gating."""
    return _leveldb_file_fingerprint(db_dir, include_numbered_wal=True)


def _post_windows_close(pid: int, logger: logging.Logger) -> int:
    """Ask all top-level windows owned by one Vortex process to close gracefully."""
    return shared._post_windows_close_to_pids({int(pid)}, logger)


def _request_vortex_process_close(
    process: Any,
    logger: logging.Logger,
    *,
    wait_timeout: float = 30.0,
) -> bool:
    """Close only the Vortex process spawned by this migration, never force-kill it."""
    try:
        if process.poll() is not None:
            return True
    except Exception:
        logger.exception("Could not query the Vortex merge process state")
        return False

    pid = int(getattr(process, "pid", 0) or 0)
    if os.name == "nt" and pid:
        posted_windows = _post_windows_close(pid, logger)
        if posted_windows <= 0:
            logger.warning(
                "No top-level Vortex window accepted WM_CLOSE for PID=%s. The app may already be hidden in "
                "the system tray; if it does not exit, choose the Vortex tray menu > Exit/Quit manually.",
                pid,
            )
    else:
        try:
            process.terminate()
        except Exception:
            logger.exception("Could not request Vortex process shutdown")
            return False

    try:
        process.wait(timeout=wait_timeout)
        return process.poll() is not None
    except Exception:
        logger.error(
            "Vortex PID=%s did not close within %.0f seconds. It will not be force-killed and the live database "
            "must not be rolled back while the process is using it. If its window disappeared, check the system "
            "tray and choose Vortex > Exit/Quit.",
            pid or "unknown", wait_timeout,
        )
        return False


def _vortex_keeps_running(platform: str, seconds: float = 20.0) -> bool:
    """Give the helper processes of a closed Vortex window time to end."""
    deadline = time.monotonic() + seconds
    while "Vortex" in shared.find_running_mod_managers(platform_name=platform):
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.25)
    return False


def _request_close_safely(
    process: Any,
    close_requester: Callable[[Any, logging.Logger], bool],
    logger: logging.Logger,
) -> bool:
    try:
        return bool(close_requester(process, logger))
    except Exception:
        logger.exception("Graceful close request for the Vortex merge process failed")
        try:
            return process.poll() is not None
        except Exception:
            return False


def _run_vortex_merge_cli(
    command: list[str],
    db_dir: Path,
    executable: Path,
    logger: logging.Logger,
    *,
    process_factory: Callable[..., Any] = subprocess.Popen,
    close_requester: Callable[[Any, logging.Logger], bool] = _request_vortex_process_close,
    timeout: float = 600.0,
    stable_seconds: float = 8.0,
    minimum_after_change: float = 12.0,
    poll_interval: float = 1.0,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    start_minimized: bool = True,
    cancel_check: Callable[[], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run Vortex --merge, wait until the data is written, then close Vortex.

    Numbered LevelDB WAL files are observed only to explain ongoing activity; they
    never reset the durable-file stability window. Only CURRENT, MANIFEST and table
    files determine when persistent state has settled. A live Vortex process is
    never force-killed.
    """
    before = _leveldb_fingerprint(db_dir)
    if not before:
        raise _VortexMergeProcessError(
            f"Vortex state database is empty or unreadable: {db_dir}", process_stopped=True
        )

    log_dir = Path(tempfile.mkdtemp(prefix="mvtb-vortex-merge-logs-"))
    stdout_path = log_dir / "vortex-merge.stdout.log"
    stderr_path = log_dir / "vortex-merge.stderr.log"
    process = None
    started = monotonic()
    try:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        command_for_launch = list(command)
        if start_minimized and "--start-minimized" not in command_for_launch:
            command_for_launch.append("--start-minimized")
        with stdout_path.open("w+b") as stdout_handle, stderr_path.open("w+b") as stderr_handle:
            version_header = (
                f"{app_display_name()} | Version: {APP_VERSION}\n\n"
            ).encode("utf-8")
            stdout_handle.write(version_header)
            stdout_handle.flush()
            stderr_handle.write(version_header)
            stderr_handle.flush()
            try:
                process = process_factory(
                    command_for_launch,
                    stdout=stdout_handle,
                    stderr=stderr_handle,
                    cwd=str(executable.parent),
                    close_fds=True,
                    creationflags=creation_flags,
                )
            except Exception as exc:
                raise _VortexMergeProcessError(
                    f"Could not start Vortex --merge: {exc}", process_stopped=True
                ) from exc

            pid = getattr(process, "pid", "unknown")
            logger.info(
                "Phase 1/6: Started Vortex --merge minimized (PID=%s). Overall timeout=%.0fs.", pid, timeout,
            )
            logger.info(
                "Phase 2/6: Vortex is processing the profile payload. The Bridge monitors write-ahead activity "
                "for status only and persistent database files for completion."
            )
            previous = before
            previous_activity = _leveldb_activity_fingerprint(db_dir)
            stable_since: float | None = None
            changed = False
            first_activity_logged = False
            persistent_change_logged = False
            last_heartbeat = started
            while True:
                now = monotonic()
                if cancel_check is not None:
                    try:
                        cancel_check()
                    except OperationCancelled as cancel_exc:
                        logger.info(
                            "Cancellation requested while Vortex --merge was running; requesting a graceful shutdown.",
                        )
                        stopped = _request_close_safely(process, close_requester, logger)
                        if stopped and os.name == "nt":
                            # Vortex may leave an Electron/tray child behind after
                            # its merge window exits. Never restore LevelDB while
                            # any Vortex process still owns the selected user-data.
                            try:
                                remaining_vortex = _vortex_keeps_running("nt")
                            except Exception:
                                logger.exception(
                                    "Could not confirm all Vortex processes exited after cancellation; rollback is blocked."
                                )
                                remaining_vortex = True
                            if remaining_vortex:
                                stopped = False
                        setattr(cancel_exc, "process_stopped", bool(stopped))
                        if not stopped:
                            detail = (
                                "Vortex did not close safely after cancellation. The live state.v2 database was not "
                                "restored while Vortex may still be using it. Close Vortex completely, then restore "
                                "the preserved pre-transfer backup."
                            )
                            setattr(cancel_exc, "rollback_blocked", True)
                            setattr(cancel_exc, "rollback_error", detail)
                            logger.critical("%s", detail)
                        raise
                try:
                    return_code = process.poll()
                except Exception as exc:
                    stopped = _request_close_safely(process, close_requester, logger)
                    raise _VortexMergeProcessError(
                        f"Could not inspect Vortex --merge process: {exc}", process_stopped=stopped
                    ) from exc

                current_activity = _leveldb_activity_fingerprint(db_dir)
                if current_activity != previous_activity:
                    previous_activity = current_activity
                    wal_files = sum(1 for name, _size, _mtime in current_activity
                                    if re.fullmatch(r"\d+\.log", Path(name).name, re.IGNORECASE))
                    if not first_activity_logged:
                        logger.info(
                            "Vortex has begun processing profile data; LevelDB write activity detected "
                            "(numbered WAL files=%d). WAL activity is informational and does not reset stability.",
                            wal_files,
                        )
                        first_activity_logged = True

                current = _leveldb_fingerprint(db_dir)
                if current != before:
                    changed = True
                    if current != previous:
                        previous = current
                        stable_since = now
                        if not persistent_change_logged:
                            logger.info(
                                "Phase 3/6: Persistent state.v2 files changed (durable_files=%d). "
                                "Waiting for these files to settle for %.0fs; numbered WAL files are excluded.",
                                len(current), stable_seconds,
                            )
                            persistent_change_logged = True

                if return_code is not None:
                    stdout_handle.flush()
                    stderr_handle.flush()
                    stdout_handle.seek(0)
                    stderr_handle.seek(0)
                    stdout_text = stdout_handle.read().decode("utf-8", errors="replace")
                    stderr_text = stderr_handle.read().decode("utf-8", errors="replace")
                    if return_code != 0:
                        raise _VortexMergeProcessError(
                            f"Vortex --merge exited with code {return_code}: "
                            f"{(stderr_text or stdout_text).strip()[:1200]}", process_stopped=True
                        )
                    if not changed:
                        raise _VortexMergeProcessError(
                            "Vortex --merge exited successfully but state.v2 did not change. "
                            "No migration success will be assumed.", process_stopped=True
                        )
                    logger.info(
                        "Phase 3/6: Vortex --merge process exited after changing durable state.v2 files; "
                        "the merge process can no longer write to the database."
                    )
                    logger.info(
                        "Phase 4/6: Merge process exited normally (PID=%s). Checking for remaining Vortex "
                        "background/tray processes before read-back.", pid,
                    )
                    return subprocess.CompletedProcess(command_for_launch, return_code, stdout_text, stderr_text)

                if (changed and stable_since is not None
                        and now - started >= minimum_after_change
                        and now - stable_since >= stable_seconds):
                    logger.info(
                        "Phase 3/6: Durable state.v2 files have been unchanged for %.0fs (minimum elapsed %.0fs). "
                        "Database write phase is complete.", now - stable_since, minimum_after_change,
                    )
                    logger.info("Phase 4/6: Requesting graceful Vortex shutdown for merge PID=%s (WM_CLOSE; no force-kill).", pid)
                    stopped = _request_close_safely(process, close_requester, logger)
                    if not stopped:
                        raise _VortexMergeProcessError(
                            "Vortex applied data to state.v2 but the process started by the transfer could not be "
                            "closed safely. The database and staging folders were left untouched to prevent "
                            "corruption. If the Vortex window is hidden, open its system-tray menu and choose "
                            "Exit/Quit. The rollback backup is retained; do not restore it while Vortex is running.",
                            process_stopped=False,
                        )
                    stdout_handle.flush()
                    stderr_handle.flush()
                    stdout_handle.seek(0)
                    stderr_handle.seek(0)
                    stdout_text = stdout_handle.read().decode("utf-8", errors="replace")
                    stderr_text = stderr_handle.read().decode("utf-8", errors="replace")
                    after_close = _leveldb_fingerprint(db_dir)
                    if after_close == before:
                        raise _VortexMergeProcessError(
                            "Vortex closed, but no persistent LevelDB data change could be confirmed.",
                            process_stopped=True,
                        )
                    logger.info(
                        "Phase 4/6: Vortex merge process closed gracefully (PID=%s). Persistent files are ready "
                        "for independent read-back.", pid,
                    )
                    return subprocess.CompletedProcess(command_for_launch, 0, stdout_text, stderr_text)

                if now - started >= timeout:
                    stopped = _request_close_safely(process, close_requester, logger)
                    message = (
                        f"Vortex --merge did not reach a stable persistent state.v2 write within {timeout:.0f} seconds. "
                        "The migration is not considered successful."
                    )
                    if not stopped:
                        message += " Vortex could not be closed safely; live database rollback was skipped."
                    raise _VortexMergeProcessError(message, process_stopped=stopped)

                if now - last_heartbeat >= 20.0:
                    if changed and stable_since is not None:
                        logger.info(
                            "Merge status: waiting for durable LevelDB files to settle; last persistent change %.1fs ago, "
                            "stable target %.0fs, elapsed %.0fs.",
                            now - stable_since, stable_seconds, now - started,
                        )
                    elif first_activity_logged:
                        logger.info(
                            "Merge status: Vortex is still processing the profile payload; WAL activity is visible, "
                            "but no durable state-file change has been observed yet (elapsed %.0fs).",
                            now - started,
                        )
                    else:
                        logger.info(
                            "Merge status: waiting for Vortex to begin writing the profile payload (elapsed %.0fs).",
                            now - started,
                        )
                    last_heartbeat = now

                sleep(max(0.0, poll_interval))
        # The process should have been returned/raised from inside the managed handles.
        raise _VortexMergeProcessError("Vortex --merge monitoring ended unexpectedly.", process_stopped=True)
    except (_VortexMergeProcessError, OperationCancelled):
        raise
    except Exception as exc:
        stopped = True if process is None else _request_close_safely(process, close_requester, logger)
        raise _VortexMergeProcessError(
            f"Unexpected error while monitoring Vortex --merge: {exc}", process_stopped=stopped
        ) from exc
    finally:
        shutil.rmtree(log_dir, ignore_errors=True)


# -- the transfer ------------------------------------------------------------

def _limit_to_profile(patch: dict[str, Any], profile_id: str) -> tuple[dict[str, Any], str]:
    """Keep only the replaced profile; ``--merge`` leaves all others alone."""
    profiles = patch["persistent"]["profiles"]
    key = next(key for key, value in profiles.items()
               if key.casefold() == profile_id.casefold() or str(value.get("id") or "").casefold() == profile_id.casefold())
    result = deepcopy(patch)
    result["persistent"]["profiles"] = {key: deepcopy(profiles[key])}
    return result, key


def migrate_mo2_profile_to_vortex(
    bundle_path: str | Path,
    source_instance: str | Path,
    target_user_data: str | Path,
    target_profile_name: str,
    game_id: str,
    logger: logging.Logger,
    vortex_executable: str | Path | None = None,
    use_hardlinks: bool = False,
    launch_after: bool = False,
    *,
    runner: Callable[..., Any] = subprocess.run,
    launcher: Callable[..., Any] = subprocess.Popen,
    platform_name: str | None = None,
    now_ms: int | None = None,
    preflight: DirectVortexPreflight | None = None,
    include_mod_rules: bool = True,
    include_mod_files: bool = False,
    overwrite_existing_profile: bool = False,
    enable_profile_management: bool = False,
    progress_callback: Callable[[int, int, str, str], None] | None = None,
    source_mods_root: str | Path | None = None,
    matching_rows: list[list[str]] | None = None,
    bundle_data: tuple[dict[str, Any], dict[str, bytes]] | None = None,
    db_factory: Callable[..., Any] | None = None,
    source_download_directory: str | Path | None = None,
    include_mo2_file_conflict_rules: bool | None = None,
    required_managers: Iterable[str] | None = None,
    cancel_check: Callable[[], None] | None = None,
    fomod_version_matching: bool = True,
    order_rule_storage: str | None = None,
) -> dict[str, Any]:
    """Transfer one profile by letting ``Vortex.exe`` write the records.

    Vortex and MO2 must be closed. The database is backed up first, and a failed
    check restores it. ``enable_profile_management`` needs the user's approval.
    """
    transfer = VortexTransfer(
        source_instance, target_user_data, game_id, logger,
        source_mods_root=source_mods_root, required_managers=required_managers, platform_name=platform_name,
    )
    transfer.require_managers_closed()
    executable = shared.discover_vortex_executable(vortex_executable)
    logger.info("Using Vortex executable: %s", executable)
    cli = VortexCli(
        executable, transfer.target_root, logger, runner=runner, launcher=launcher,
        platform_name=transfer.platform, managers=transfer.managers | {"vortex"}, cancel_check=cancel_check,
    )
    cli.require_options("--merge", "--user-data", "--get", *(("--del",) if overwrite_existing_profile else ()))

    from .backup_manager import default_backup_directory
    if preflight is None:
        preflight = create_bridge_vortex_cli_merge_preflight(
            transfer.target_root, default_backup_directory(), logger,
            db_factory=db_factory, vortex_executable=executable, runner=runner,
        )
        if preflight is None:
            raise DirectVortexMigrationError("The current Vortex state could not be read. Nothing was changed.")
    elif preflight.target_root.resolve() != transfer.target_root:
        raise DirectVortexMigrationError(
            "The pre-checked Vortex backup belongs to a different Vortex user-data folder. "
            "Run the preflight again before transferring."
        )
    snapshot_path = preflight.snapshot.path
    if not snapshot_path.is_file() or snapshot_path.stat().st_mtime_ns != preflight.backup_mtime_ns:
        raise DirectVortexMigrationError(
            "The saved Vortex state changed or disappeared after its safety check. "
            "Reopen the transfer workflow and run the preflight again before transferring."
        )
    state = preflight.state
    if not isinstance(state.get("persistent"), dict) or not isinstance(state.get("settings"), dict):
        raise DirectVortexMigrationError("The saved Vortex state is missing its persistent/settings sections.")
    if not enable_profile_management:
        shared.ensure_vortex_profile_management_enabled(state)

    transfer.load(state, bundle_path, bundle_data, target_profile_name, executable)
    fallback = DatabaseFallback(transfer.target_root, logger, guard=cli.guard, db_factory=db_factory)
    document: Path | None = None
    try:
        transfer.prepare(
            use_hardlinks=use_hardlinks, now_ms=now_ms,
            include_mod_rules=include_mod_rules,
            include_mod_files=include_mod_files,
            progress_callback=progress_callback,
            overwrite_existing_profile=overwrite_existing_profile,
            matching_rows=matching_rows,
            source_download_directory=source_download_directory,
            include_mo2_file_conflict_rules=include_mo2_file_conflict_rules,
            cancel_check=cancel_check,
            fomod_version_matching=fomod_version_matching,
        )
        deletions: list[StatePath] = []
        if transfer.overwrites:
            # --merge only adds and changes values. The old profile must be removed
            # first, or its former mods would stay members.
            transfer.patch, profile_key = _limit_to_profile(
                shared._profile_overwrite_patch(state, transfer.patch, transfer.profile_id), transfer.profile_id)
            deletions.append(("persistent", "profiles", profile_key))
        if enable_profile_management:
            transfer.patch.setdefault("settings", {}).setdefault("interface", {})["profilesVisible"] = True

        try:
            backup_root = transfer.back_up_database("before_mo2_transfer")
            shutil.copy2(snapshot_path, backup_root / snapshot_path.name)
            transfer.write_files(
                overwrite_existing_profile=overwrite_existing_profile, order_rule_storage=order_rule_storage)
            document = transfer.target_root / "MO2_Vortex_Transfer_Temp" / f"mo2_profile_{transfer.stamp}.json"
            document.parent.mkdir(parents=True, exist_ok=True)
            size = _write_compact_merge_document(document, transfer.patch)
            logger.info(
                "Vortex CLI payload contains only this transfer: mods=%d profile=%s bytes=%d",
                transfer.report["modsInProfile"], transfer.profile_id, size,
            )

            verification, source, attempts = Verification(), "", 0
            for attempts in (1, 2):
                if deletions:
                    cli.delete(deletions)
                cli.merge(document)
                verification, source = _check_result(transfer, cli, fallback)
                if not verification.problems:
                    break
                # The second attempt or the database repair usually solves it; if not, the import fails below.
                logger.log(logging.INFO if attempts == 1 or fallback.available else logging.WARNING,
                           "Vortex --merge is incomplete after attempt %d: %s", attempts, verification.describe())
            repaired_rows = 0
            if verification.problems and fallback.available:
                reason = verification.describe()
                try:
                    repaired_rows = fallback.repair(transfer.patch, deletions, reason)
                except (VortexLevelDBError, OSError) as exc:
                    raise DirectVortexMigrationError(
                        f"Vortex --merge stayed incomplete ({reason}) and the database repair failed: {exc}") from exc
                verification, source = _check_result(transfer, cli, fallback)
            if not verification.ok:
                raise DirectVortexMigrationError(
                    "Vortex --merge finished, but the read-back found inconsistencies: "
                    f"{verification.describe()}. The database backup and staged folders will be restored."
                )
            details: dict[str, Any] = {
                "operation": "direct_mo2_to_vortex",
                "writeMethod": "vortex_cli_merge",
                "verificationSource": source,
                "cliMergeAttempts": attempts,
                "databaseFallbacks": fallback.uses,
                "databaseRowsRepaired": repaired_rows,
            }
            if repaired_rows:
                details["warnings"] = [
                    f"Vortex --merge stayed incomplete after {attempts} attempts. {repaired_rows} database rows of "
                    "this transfer were written directly as a last resort; the final check passed."
                ]
            return transfer.finish(
                verification, details,
                ("Vortex.exe --merge added only the records of this transfer. All other Vortex data was left alone.",),
                launch_after=launch_after, launcher=launcher, executable=executable,
            )
        except Exception as exc:
            if isinstance(exc, OperationCancelled):
                logger.info("Vortex CLI migration cancelled; starting rollback")
            else:
                logger.exception("Vortex CLI migration failed; starting rollback")
            transfer.roll_back(safe=_vortex_has_stopped(exc, cli))
            raise
    finally:
        transfer.discard_temporary_files()
        if document is not None:
            try:
                document.unlink(missing_ok=True)
                if not any(document.parent.iterdir()):
                    document.parent.rmdir()
            except OSError:
                logger.warning("Could not remove temporary Vortex merge document: %s", document)


def _check_result(
    transfer: VortexTransfer, cli: VortexCli, fallback: DatabaseFallback,
) -> tuple[Verification, str]:
    """Check through ``--get``; ask the database only when that gives no clean result."""
    verification: Verification | None = None
    tools = ("settings", "gameMode", "discovered", transfer.game_id, "tools")
    has_tools = "gameMode" in transfer.patch.get("settings", {})
    try:
        state = cli.get(
            ("persistent", "profiles", transfer.profile_id), ("persistent", "mods", transfer.game_id),
            ("persistent", "loadOrder", transfer.profile_id), ("persistent", "downloads", "files"),
            ("settings", "profiles"), ("settings", "gameMode", "current"), *((tools,) if has_tools else ()),
            mod_keys=transfer.report["modStorageKeyBySourceRef"].values(),
        )
        verification = transfer.verify(state, "Vortex CLI --get")
        if verification.ok:
            return verification, "Vortex CLI --get"
        reason = "--get differs from the transfer: " + verification.describe()
    except DirectVortexMigrationError as exc:
        if not fallback.available:
            raise
        reason = str(exc)
    if fallback.available:
        try:
            return transfer.verify(fallback.read(reason[:1000]), "state.v2 copy"), "state.v2 copy"
        except (VortexLevelDBError, OSError) as exc:
            transfer.logger.warning("The database copy could not be read either: %s", exc)
            if verification is None:
                raise DirectVortexMigrationError(
                    f"The transfer could not be checked. Vortex CLI: {reason}. Database: {exc}") from exc
    assert verification is not None
    return verification, "Vortex CLI --get"


def _vortex_has_stopped(error: Exception, cli: VortexCli) -> bool:
    """Return whether the database may be restored. When in doubt, it may not."""
    if not getattr(error, "process_stopped", True):
        return False
    if not cli.real_process:
        return True
    try:
        return not _vortex_keeps_running(cli.platform)
    except Exception:
        cli.logger.exception("Could not confirm that Vortex has closed")
        return False
