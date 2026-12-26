"""MO2-native archive queue bridge.

This module deploys the optional MVTB MO2 Python plugin and stages archive jobs.
All archive/profile preparation is done by the Bridge; MO2 performs the actual
installation through its own IOrganizer.installMod() and installer pipeline.
"""
from __future__ import annotations

import configparser
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable, Iterable

from .archive_queue_control import (
    abandon_unfinished_queue,
    clear_queue_cancellation, queue_cancellation_requested, report_close_progress,
    request_queue_cancellation,
)
from .worker_runtime import OperationCancelled

PLUGIN_FOLDER = "MVTBArchiveInstaller"
PLUGIN_NAME = "MVTB Archive Installer"


def _norm_path(value: Any) -> str:
    try:
        return os.path.normcase(os.path.abspath(os.fspath(value))).casefold()
    except (TypeError, ValueError, OSError):
        return str(value or "").replace("/", "\\").casefold()


def mo2_profile_queue_namespace(profiles_dir: str | Path, profile_name: str) -> str:
    """Stable per-instance/profile namespace shared with the MO2-side plugin."""
    profile_path = Path(profiles_dir).expanduser() / str(profile_name or "")
    normalized = os.path.normcase(os.path.abspath(os.fspath(profile_path))).casefold()
    return hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()[:20]


def _md5(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_sidecar(archive: Path) -> dict[str, str]:
    meta = archive.with_name(archive.name + ".meta")
    if not meta.is_file():
        return {}
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(meta, encoding="utf-8-sig")
    except (OSError, configparser.Error, UnicodeError):
        return {}
    if parser.has_section("General"):
        return {key.casefold(): str(value).strip() for key, value in parser.items("General")}
    # MO2 .meta files are normally QSettings INI with unsectioned keys.
    raw: dict[str, str] = {}
    try:
        for line in meta.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            if "=" in line and not line.lstrip().startswith(("[", ";", "#")):
                key, value = line.split("=", 1)
                raw[key.strip().casefold()] = value.strip()
    except OSError:
        pass
    return raw


def find_mo2_download_archive(downloads_dir: str | Path, record: dict[str, Any],
                              logger: logging.Logger | None = None) -> Path | None:
    """Find one archive using source filename plus MO2 .meta IDs where available.

    Search is read-only. Ambiguous archives are rejected instead of guessing.
    """
    root = Path(downloads_dir).expanduser()
    if not root.is_dir() or not isinstance(record, dict):
        return None
    archive_data = record.get("archive") if isinstance(record.get("archive"), dict) else {}
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    wanted_name = str(archive_data.get("fileName") or "").strip()
    wanted_md5 = str(archive_data.get("fileMD5") or "").strip().casefold()
    wanted_mod = str(identifiers.get("nexusModId") or "").strip()
    wanted_file = str(identifiers.get("nexusFileId") or "").strip()
    wanted_version = str(record.get("version") or "").strip()
    if not wanted_name and not (wanted_mod and wanted_file):
        return None

    candidates: list[Path] = []
    try:
        iterator = root.rglob("*")
        for path in iterator:
            try:
                if path.is_file() and not path.name.casefold().endswith(".meta"):
                    if wanted_name and path.name.casefold() == Path(wanted_name).name.casefold():
                        candidates.append(path)
            except OSError:
                continue
    except OSError:
        return None

    # The .meta identity is a stronger discriminator than a matching name.
    if wanted_mod or wanted_file:
        identity_matches: list[Path] = []
        for path in candidates:
            data = _read_sidecar(path)
            mod_id = str(data.get("modid") or data.get("nexusmodid") or "").strip()
            file_id = str(data.get("fileid") or data.get("nexusfileid") or "").strip()
            if wanted_mod and mod_id and wanted_mod != mod_id:
                continue
            if wanted_file and file_id and wanted_file != file_id:
                continue
            # A present sidecar which disagrees with either requested ID is not a match.
            if wanted_mod and mod_id != wanted_mod:
                continue
            if wanted_file and file_id != wanted_file:
                continue
            identity_matches.append(path)
        if identity_matches:
            candidates = identity_matches
        elif candidates and any(_read_sidecar(path) for path in candidates):
            candidates = []

    if wanted_md5 and candidates:
        hash_matches: list[Path] = []
        for path in candidates:
            try:
                if _md5(path) == wanted_md5:
                    hash_matches.append(path)
            except OSError:
                continue
        if hash_matches:
            candidates = hash_matches
        elif logger:
            logger.warning("MO2 archive filename matched but MD5 did not; retaining filename/ID validation only: %s", wanted_name)

    # If filename was not available, allow matching by sidecar IDs, but only if unique.
    if not candidates and wanted_mod and wanted_file:
        for path in root.rglob("*"):
            try:
                if path.is_file() and not path.name.casefold().endswith(".meta"):
                    data = _read_sidecar(path)
                    if str(data.get("modid") or "").strip() == wanted_mod and str(data.get("fileid") or "").strip() == wanted_file:
                        candidates.append(path)
            except OSError:
                continue

    unique = sorted({path.resolve() for path in candidates}, key=lambda item: str(item).casefold())
    if len(unique) == 1:
        if logger:
            logger.info("MO2 archive installer found archive: %s (version=%s)", unique[0], wanted_version or "unknown")
        return unique[0]
    if logger and len(unique) > 1:
        logger.warning("MO2 archive installer rejected ambiguous download match for %s: %d candidates", wanted_name or wanted_mod, len(unique))
    return None


def find_archives_for_records(downloads_dir: str | Path, records: Iterable[dict[str, Any]],
                              logger: logging.Logger | None = None) -> dict[str, Path]:
    """Parallelize the read-only archive preflight; MO2 installations remain serial."""
    items = [(str(record.get("id") or ""), record) for record in records if isinstance(record, dict)]
    if not items:
        return {}
    workers = min(8, max(1, (os.cpu_count() or 2)))
    found: dict[str, Path] = {}
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mvtb-archive-scan") as executor:
        futures = {
            executor.submit(find_mo2_download_archive, downloads_dir, record, logger): ref
            for ref, record in items if ref
        }
        for future, ref in [(future, ref) for future, ref in futures.items()]:
            try:
                path = future.result()
            except Exception as exc:  # no archive lookup failure should abort the entire transfer
                if logger:
                    logger.warning("Archive preflight failed for %s: %s", ref, exc)
                continue
            if path is not None:
                found[ref] = path
    return found


def _atomic_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def deploy_mo2_archive_installer(instance_root: str | Path,
                                 logger: logging.Logger | None = None) -> Path:
    """Install/update the bundled MO2 Python module without overwriting user files."""
    root = Path(instance_root).expanduser().resolve()
    paths = _mo2_paths(root)
    executable = paths.get("executable")
    if not executable or not Path(executable).is_file():
        raise FileNotFoundError(f"MO2 executable not found for instance: {root}")
    plugin_root = Path(executable).resolve().parent / "plugins" / PLUGIN_FOLDER
    source_root = Path(__file__).resolve().parent / "data" / "mo2_plugin" / PLUGIN_FOLDER
    if not (source_root / "__init__.py").is_file():
        raise FileNotFoundError(f"Bundled MO2 installer plugin is missing: {source_root}")
    plugin_root.mkdir(parents=True, exist_ok=True)
    for source in source_root.rglob("*"):
        if not source.is_file():
            continue
        relative = source.relative_to(source_root)
        destination = plugin_root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Only the Bridge-owned module folder is updated; other MO2 plugins are untouched.
        shutil.copy2(source, destination)
    if logger:
        logger.info("Deployed MVTB MO2 Python installer to %s", plugin_root)
    return plugin_root


def _mo2_paths(root: Path) -> dict[str, str]:
    # Avoid an import cycle at module initialization.
    from .mo2_instance import mo2_instance_paths
    return mo2_instance_paths(root)


def write_mo2_archive_queue(instance_root: str | Path, profile_name: str,
                            jobs: list[dict[str, Any]], logger: logging.Logger | None = None) -> Path:
    """Stage an MO2-native archive queue; installation is executed inside MO2."""
    root = Path(instance_root).expanduser().resolve()
    paths = _mo2_paths(root)
    executable = Path(paths["executable"]).resolve()
    profiles_dir = paths.get("profiles")
    if not profiles_dir:
        raise FileNotFoundError(f"MO2 profiles directory could not be resolved for instance: {root}")
    profile_dir = Path(profiles_dir).expanduser() / str(profile_name or "")
    if not profile_dir.is_dir():
        raise FileNotFoundError(f"MO2 target profile directory not found: {profile_dir}")
    namespace = mo2_profile_queue_namespace(profiles_dir, profile_name)
    plugin_data = executable.parent / "plugins" / "data" / PLUGIN_FOLDER / namespace
    queue_file = plugin_data / "queue.json"
    if queue_file.exists():
        try:
            old = json.loads(queue_file.read_text(encoding="utf-8"))
            # A cancelled queue whose manager was closed early is abandoned, not pending.
            if (not queue_cancellation_requested(queue_file)
                    and any(str(job.get("status")) not in {"completed", "failed", "cancelled"} for job in old.get("jobs", []))):
                abandon_unfinished_queue(queue_file, "MO2", logger)
        except json.JSONDecodeError:
            raise FileExistsError(f"Existing MVTB MO2 queue is unreadable; refusing to overwrite: {queue_file}")
    safe_jobs: list[dict[str, Any]] = []
    for index, raw in enumerate(jobs):
        if not isinstance(raw, dict):
            raise ValueError(f"MO2 archive queue job {index + 1} is not an object")
        job = dict(raw)
        archive_value = str(job.get("archivePath") or "").strip()
        if archive_value:
            archive_candidate = Path(archive_value).expanduser()
            if archive_candidate.is_symlink():
                raise ValueError(f"Queued MO2 archive path is a symbolic link: {archive_candidate}")
            archive = archive_candidate.resolve(strict=True)
            if not archive.is_file():
                raise FileNotFoundError(f"Queued MO2 archive is missing or unsafe: {archive}")
            job["archivePath"] = str(archive)
            job["downloadSource"] = None
        else:
            try:
                nexus_mod_id = int(job.get("nexusModId") or 0)
                nexus_file_id = int(job.get("nexusFileId") or 0)
            except (TypeError, ValueError):
                nexus_mod_id = nexus_file_id = 0
            if nexus_mod_id <= 0 or nexus_file_id <= 0:
                raise ValueError(
                    f"MO2 queue job {index + 1} has neither a verified local archive nor a valid Nexus mod/file ID pair"
                )
            job["archivePath"] = None
            job["nexusModId"] = nexus_mod_id
            job["nexusFileId"] = nexus_file_id
            job["downloadSource"] = "nexus"
            job["downloadRequired"] = True
        job.update({
            "jobId": str(job.get("jobId") or f"mvtb-{index + 1:04d}"),
            "status": "queued",
            "attempts": int(job.get("attempts") or 0),
        })
        safe_jobs.append(job)
    payload = {
        "schema": 1,
        "createdBy": "Mod Manager Toolkit",
        "targetProfile": str(profile_name),
        "targetProfilePath": str(profile_dir.absolute()),
        "queueNamespace": namespace,
        "autoStart": True,
        "phase": "downloading",
        "downloadsPrepared": False,
        "jobs": safe_jobs,
    }
    clear_queue_cancellation(queue_file)
    _atomic_json(queue_file, payload)
    if logger:
        logger.info("Staged native MO2 archive queue: jobs=%d path=%s", len(safe_jobs), queue_file)
    return queue_file



def read_mo2_archive_queue(queue_path: str | Path) -> dict[str, Any]:
    """Read a queue snapshot without treating malformed/incomplete data as success."""
    path = Path(queue_path).expanduser().resolve()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError(f"Could not read the MO2 archive queue: {path}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        raise RuntimeError(f"The MO2 archive queue has an invalid structure: {path}")
    return payload


def wait_for_mo2_archive_queue(
    queue_path: str | Path,
    process: subprocess.Popen[Any] | None = None,
    logger: logging.Logger | None = None,
    *,
    cancel_check: Callable[[], None] | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
    poll_interval: float = 1.0,
    process_exit_grace: float = 3.0,
) -> dict[str, Any]:
    """Wait for MO2's native installer queue to reach a terminal state.

    A closed MO2 process before ``finished`` is not success. Completed jobs are
    still returned so the caller can apply metadata only to those confirmed
    installations; queued/installing jobs remain unresolved and are excluded.
    """
    terminal = {"completed", "failed", "cancelled"}
    path = Path(queue_path).expanduser().resolve()
    last_signature = None
    exited_at: float | None = None
    cancellation_requested = False
    while True:
        if cancel_check is not None and not cancellation_requested:
            try:
                cancel_check()
            except Exception as exc:
                # MO2 owns the active install operation. Request cancellation of
                # subsequent jobs and wait until the current native install has
                # reached a terminal state before allowing the caller to roll back.
                if not isinstance(exc, OperationCancelled):
                    raise
                request_queue_cancellation(path)
                cancellation_requested = True
                if logger:
                    logger.info("Cancellation requested; the active MO2 native install will finish, and remaining queued jobs will be cancelled")
        payload = read_mo2_archive_queue(path)
        jobs = [job for job in payload.get("jobs", []) if isinstance(job, dict)]
        statuses = [str(job.get("status") or "queued").casefold() for job in jobs]
        finished = payload.get("finished") is True and all(status in terminal for status in statuses)
        completed = sum(status == "completed" for status in statuses)
        if progress_callback is not None:
            try:
                progress_callback(completed, len(jobs), str(payload.get("currentMod") or ""))
            except OperationCancelled:
                # The active native install must still finish before a rollback.
                if not cancellation_requested:
                    request_queue_cancellation(path)
                    cancellation_requested = True
        signature = (tuple(statuses), finished)
        if signature != last_signature and logger is not None:
            logger.info(
                "MO2 native archive queue progress: completed=%d/%d failed=%d cancelled=%d finished=%s",
                completed, len(jobs), statuses.count("failed"), statuses.count("cancelled"), finished,
            )
            last_signature = signature
        if finished:
            payload["bridgeWaitStatus"] = "completed"
            return payload
        if process is not None and process.poll() is not None:
            if exited_at is None:
                exited_at = time.monotonic()
            elif time.monotonic() - exited_at >= max(0.0, process_exit_grace):
                payload["bridgeWaitStatus"] = "mo2_closed_before_queue_finished"
                payload["finished"] = False
                if logger is not None:
                    logger.warning(
                        "MO2 closed before its native archive queue finished: completed=%d/%d statuses=%s",
                        completed, len(jobs), statuses,
                    )
                return payload
        time.sleep(max(0.1, float(poll_interval)))

def launch_mo2_archive_queue(instance_root: str | Path, profile_name: str,
                             logger: logging.Logger | None = None) -> subprocess.Popen[Any] | None:
    """Launch MO2 on the newly imported profile so its native queue plugin can run."""
    root = Path(instance_root).expanduser().resolve()
    paths = _mo2_paths(root)
    executable = Path(paths["executable"]).resolve()
    if not executable.is_file():
        raise FileNotFoundError(executable)
    # Global instances share one MO2 executable, so pass the instance directory
    # name explicitly. Portable instances are selected by their executable folder
    # and must not be passed as a global instance name.
    args = [str(executable)]
    ini_path = paths.get("ini")
    if ini_path:
        ini_parent = Path(ini_path).resolve().parent
        if os.path.normcase(str(ini_parent)) != os.path.normcase(str(executable.parent)):
            args.extend(["--instance", root.name])
    args.extend(["--profile", str(profile_name)])
    process = subprocess.Popen(
        args,
        cwd=str(executable.parent),
        close_fds=True,
    )
    if logger:
        logger.info("Started MO2 archive queue runner: pid=%s profile=%s", process.pid, profile_name)
    return process


def wait_for_mo2_to_close(
    process: subprocess.Popen[Any] | None = None,
    logger: logging.Logger | None = None,
    *,
    cancel_check: Callable[[], None] | None = None,
    progress_callback: Callable[[str], None] | None = None,
    poll_interval: float = 1.0,
) -> None:
    """Wait for MO2 to close before editing its mod metadata from the Bridge."""
    last_notice = 0.0
    cancel_warned = False
    while True:
        if cancel_check is not None:
            cancel_check()
        try:
            from .vortex_direct import find_running_mod_managers
            running = "MO2" in find_running_mod_managers()
        except Exception as exc:
            raise RuntimeError(f"Could not verify whether MO2 has closed: {exc}") from exc
        process_alive = process is not None and process.poll() is None
        if not running and not process_alive:
            if logger:
                logger.info("MO2 is closed; continuing with Phase 4 metadata transfer")
            return
        now = time.monotonic()
        if progress_callback is not None and now - last_notice >= 4.0:
            cancel_warned = report_close_progress(
                progress_callback, "Close MO2 to continue with metadata transfer and final verification.",
                "MO2", logger, cancel_warned,
            )
            last_notice = now
        time.sleep(max(0.2, float(poll_interval)))
