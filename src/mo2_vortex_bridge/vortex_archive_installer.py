"""Vortex-native archive installation queue used by Profile Transfer and Collections.

The Toolkit stages a queue in the selected Vortex --user-data root. A small
Vortex user extension consumes it through Vortex's public Downloads and
``start-install-download`` events so all archives use Vortex's own
InstallManager, profile targeting and native FOMOD workflow.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET

from .archive_queue_control import (
    abandon_unfinished_queue,
    clear_queue_cancellation, queue_cancellation_requested, report_close_progress,
    request_queue_cancellation,
)
from .fomod_xml import parse_fomod_xml_bytes
from .worker_runtime import OperationCancelled
import zipfile
from typing import Any, Callable

EXTENSION_ID = "mvtb-archive-installer"
EXTENSION_SOURCE = Path(__file__).parent / "data" / "vortex_plugin" / EXTENSION_ID
QUEUE_FOLDER = "mvtb-archive-installer"


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def read_vortex_archive_queue(queue_path: str | Path) -> dict[str, Any]:
    path = Path(queue_path).expanduser().resolve()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError(f"Could not read the Vortex native archive queue: {path}: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema") != 1 or not isinstance(payload.get("jobs"), list):
        raise RuntimeError(f"The Vortex native archive queue has an invalid structure: {path}")
    return payload


def install_vortex_archive_extension(
    user_data_root: str | Path,
    logger: logging.Logger | None = None,
) -> Path:
    """Install/update the Toolkit-owned native Vortex extension into userData/plugins."""
    root = Path(user_data_root).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Vortex user-data folder does not exist: {root}")
    if not EXTENSION_SOURCE.is_dir():
        raise FileNotFoundError(f"Bundled Vortex archive extension is missing: {EXTENSION_SOURCE}")
    for required in ("info.json", "index.js"):
        if not (EXTENSION_SOURCE / required).is_file():
            raise FileNotFoundError(f"Bundled Vortex archive extension file is missing: {required}")

    plugins_root = root / "plugins"
    plugins_root.mkdir(parents=True, exist_ok=True)
    destination = plugins_root / EXTENSION_ID
    staging = plugins_root / f"{EXTENSION_ID}.installing"
    backup = plugins_root / f"{EXTENSION_ID}.bak-mvtb"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=False)
    try:
        for source in EXTENSION_SOURCE.iterdir():
            if source.is_file() and source.suffix.casefold() in {".json", ".js"}:
                shutil.copy2(source, staging / source.name)
        if destination.exists():
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
            os.replace(destination, backup)
        os.replace(staging, destination)
        shutil.rmtree(backup, ignore_errors=True)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        if backup.exists() and not destination.exists():
            try:
                os.replace(backup, destination)
            except OSError:
                pass
        raise
    if logger:
        logger.info("Installed/updated Toolkit native Vortex extension: %s", destination)
    return destination


_MAX_FOMOD_MODULE_CONFIG_BYTES = 8 * 1024 * 1024
_ARCHIVE_READER_TIMEOUT_SECONDS = 30


def _is_module_config_member(name: str) -> bool:
    normalized = str(name or "").replace("\\", "/").strip()
    if not normalized or normalized.endswith("/"):
        return False
    parts = [part for part in normalized.strip("/").split("/") if part]
    if len(parts) < 2 or parts[-1].casefold() != "moduleconfig.xml" or parts[-2].casefold() != "fomod":
        return False
    path = PurePosixPath(normalized)
    return not path.is_absolute() and all(part not in {".", ".."} for part in parts)


def _read_fomod_module_config(archive_path: Path) -> bytes:
    """Read exactly one FOMOD ModuleConfig.xml without extracting archive paths."""
    from .fomod_reconstruction import read_shared_module_config
    try:
        return read_shared_module_config(archive_path)
    except OperationCancelled:
        raise
    except RuntimeError:
        pass  # the common reader could not decide; read the archive directly
    suffix = archive_path.suffix.casefold()
    if suffix in {".zip", ".zipx"} or zipfile.is_zipfile(archive_path):
        with zipfile.ZipFile(archive_path, "r") as archive:
            matches = [item for item in archive.infolist() if _is_module_config_member(item.filename) and not item.is_dir()]
            if len(matches) != 1:
                raise ValueError("archive_has_no_unique_fomod_module_config")
            info = matches[0]
            if info.flag_bits & 0x1:
                raise ValueError("fomod_module_config_is_encrypted")
            if info.file_size < 1 or info.file_size > _MAX_FOMOD_MODULE_CONFIG_BYTES:
                raise ValueError("fomod_module_config_size_is_invalid")
            data = archive.read(info)
            if len(data) > _MAX_FOMOD_MODULE_CONFIG_BYTES:
                raise ValueError("fomod_module_config_exceeds_size_limit")
            return data

    if suffix not in {".7z", ".rar"}:
        raise ValueError(f"unsupported_fomod_archive_format:{suffix or 'none'}")

    from .vortex_files import (
        _archive_entry_is_fomod_module_config, _external_archive_readers,
        _parse_seven_zip_listing, _run_archive_reader,
    )

    last_error = "archive_reader_unavailable"
    for reader_name, executable in _external_archive_readers(suffix):
        try:
            if reader_name == "7zip":
                listing = _run_archive_reader(
                    [executable, "l", "-slt", "-sccUTF-8", str(archive_path)], capture_output=True,
                    text=True, encoding="utf-8", errors="replace", timeout=_ARCHIVE_READER_TIMEOUT_SECONDS, check=False,
                )
                if listing.returncode != 0:
                    last_error = f"archive_reader_list_failed:{listing.returncode}"
                    continue
                matches = [entry.get("Path", "") for entry in _parse_seven_zip_listing(listing.stdout)
                           if _archive_entry_is_fomod_module_config(entry.get("Path", ""),
                               is_directory=entry.get("Folder", "-").strip() == "+")]
            elif reader_name == "bsdtar":
                listing = _run_archive_reader(
                    [executable, "-tf", str(archive_path)], capture_output=True, text=True,
                    errors="replace", timeout=_ARCHIVE_READER_TIMEOUT_SECONDS, check=False,
                )
                if listing.returncode != 0:
                    last_error = f"archive_reader_list_failed:{listing.returncode}"
                    continue
                matches = [line.strip() for line in listing.stdout.splitlines()
                           if _archive_entry_is_fomod_module_config(line.strip())]
            else:
                listing = _run_archive_reader(
                    [executable, "lb", "-idq", "-p-", str(archive_path)], capture_output=True,
                    text=True, errors="replace", timeout=_ARCHIVE_READER_TIMEOUT_SECONDS, check=False,
                )
                if listing.returncode != 0:
                    last_error = f"archive_reader_list_failed:{listing.returncode}"
                    continue
                matches = [line.strip() for line in listing.stdout.splitlines()
                           if _archive_entry_is_fomod_module_config(line.strip())]

            if len(matches) != 1 or not _is_module_config_member(matches[0]):
                last_error = "archive_has_no_unique_fomod_module_config"
                continue
            member = matches[0]
            if reader_name == "7zip":
                args = [executable, "e", "-so", "-y", str(archive_path), member]
            elif reader_name == "bsdtar":
                args = [executable, "-xOf", str(archive_path), member]
            else:
                args = [executable, "p", "-inul", "-p-", str(archive_path), member]
            extracted = _run_archive_reader(
                args, capture_output=True, timeout=_ARCHIVE_READER_TIMEOUT_SECONDS, check=False,
            )
            if extracted.returncode != 0:
                last_error = f"archive_reader_extract_failed:{extracted.returncode}"
                continue
            data = extracted.stdout or b""
            if not data or len(data) > _MAX_FOMOD_MODULE_CONFIG_BYTES:
                raise ValueError("fomod_module_config_size_is_invalid")
            return data
        except subprocess.TimeoutExpired as exc:
            last_error = "archive_reader_timed_out"
        except (OSError, subprocess.SubprocessError) as exc:
            last_error = f"archive_reader_failed:{type(exc).__name__}"
    raise ValueError(last_error)


def _xml_local_name(tag: Any) -> str:
    return str(tag or "").rsplit("}", 1)[-1].casefold()


def _direct_child(element: ET.Element, name: str) -> ET.Element | None:
    return next((child for child in list(element) if _xml_local_name(child.tag) == name.casefold()), None)


def _saved_key_of_unnamed(saved: set[str], archive_names: list[str], word: str) -> str:
    """Find the saved entry which belongs to an empty step or group heading.

    MO2 and reconstructed records call it "Step N"/"Group N", but count in
    different orders. So accept only the single leftover generated name.
    """
    if "" in saved or archive_names.count("") != 1:
        return ""
    generated = [name for name in saved
                 if name not in archive_names and re.fullmatch(rf"{word} \d+", name)]
    return generated[0] if len(generated) == 1 else ""


def _validate_vortex_fomod_choices(value: Any) -> dict[str, Any] | None:
    """Validate the public Vortex {type:'fomod', options:IChoices} structure."""
    if not isinstance(value, dict) or value.get("type") != "fomod":
        return None
    options = value.get("options")
    if not isinstance(options, list) or not options:
        return None
    normalized_steps: list[dict[str, Any]] = []
    for step in options:
        if not isinstance(step, dict) or not isinstance(step.get("name"), str):
            return None
        groups = step.get("groups")
        if not isinstance(groups, list):
            return None
        normalized_groups: list[dict[str, Any]] = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("name"), str):
                return None
            choices = group.get("choices")
            if not isinstance(choices, list):
                return None
            normalized_choices: list[dict[str, Any]] = []
            seen_indices: set[int] = set()
            for choice in choices:
                if not isinstance(choice, dict):
                    return None
                name = choice.get("name")
                index = choice.get("idx")
                if not isinstance(name, str) or not name.strip() or isinstance(index, bool) or not isinstance(index, int) or index < 0:
                    return None
                if index in seen_indices:
                    return None
                seen_indices.add(index)
                normalized_choices.append({"name": name.strip(), "idx": index})
            normalized_groups.append({"name": group["name"].strip(), "choices": normalized_choices})
        normalized_steps.append({"name": step["name"].strip(), "groups": normalized_groups})
    return {"type": "fomod", "options": normalized_steps}


def build_vortex_native_fomod_choices(
    fomod_record: Any, archive_path: str | Path, logger: logging.Logger | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Map saved source FOMOD choices to Vortex native installer choices.

    Vortex-origin choices are revalidated by name against the queued archive.
    MO2-origin selections are resolved by exact step/group/plugin names against
    the queued archive's ModuleConfig.xml. Unknown/partial mappings fail closed
    and let Vortex display its normal interactive installer instead.
    """
    if not isinstance(fomod_record, dict):
        return None, "source_fomod_metadata_unavailable"
    if str(fomod_record.get("selectionState") or "").casefold() not in {"known", "complete"}:
        return None, "source_fomod_selection_not_complete"
    # Vortex's persisted indices are meaningful only for the exact archive
    # ModuleConfig.xml they were recorded against. Convert both Vortex and MO2
    # records through archive plugin names, then rederive indices from the
    # selected archive rather than trusting stale positions.
    raw_vortex = _validate_vortex_fomod_choices(fomod_record.get("rawVortexChoices"))
    selection_records: list[dict[str, Any]] = []
    if raw_vortex is not None:
        for step in raw_vortex["options"]:
            for group in step["groups"]:
                selection_records.append({
                    "stepName": step["name"],
                    "groupName": group["name"],
                    "selectedPlugins": [choice["name"] for choice in group["choices"]],
                })
    else:
        source_selections = fomod_record.get("selections")
        if not isinstance(source_selections, list) or not source_selections:
            return None, "source_fomod_selections_unavailable"
        selection_records = source_selections

    if any(not isinstance(item, dict) for item in selection_records):
        return None, "source_fomod_selection_record_invalid"
    from .fomod_matching import group_occurrences
    # Page heading, group heading, running number of equal headings
    selection_map: dict[tuple[str, str, int], list[str]] = {}
    for item, occurrence in zip(selection_records, group_occurrences(selection_records)):
        step_name = item.get("stepName")
        group_name = item.get("groupName")
        names = item.get("selectedPlugins")
        # An empty heading is valid; a missing one is not.
        if not isinstance(step_name, str) or not isinstance(group_name, str) or not isinstance(names, list):
            return None, "source_fomod_selection_record_incomplete"
        key = (step_name.strip().casefold(), group_name.strip().casefold(), occurrence)
        if key in selection_map:
            return None, "source_fomod_selection_records_ambiguous"
        if any(not isinstance(name, str) or not name.strip() for name in names):
            return None, "source_fomod_selected_plugin_name_invalid"
        selection_map[key] = [name.strip() for name in names]

    try:
        xml_bytes = _read_fomod_module_config(Path(archive_path).expanduser().resolve(strict=True))
        if re.search(rb"<!\s*(DOCTYPE|ENTITY)\b", xml_bytes, flags=re.IGNORECASE):
            return None, "fomod_module_config_contains_forbidden_xml_declaration"
        root = parse_fomod_xml_bytes(
            xml_bytes, logger=logging.getLogger(__name__),
            context=f"{Path(archive_path).name} ModuleConfig.xml",
        )
        install_steps = _direct_child(root, "installsteps")
        if install_steps is None:
            return None, "fomod_module_config_has_no_install_steps"
        from .fomod_reconstruction import _apply_selected_plugin_flags, step_was_hidden
        flags: dict[str, str] = {}
        result_steps: list[dict[str, Any]] = []
        matched_group_keys: set[tuple[str, str, int]] = set()
        archive_counts: dict[tuple[str, str], int] = {}
        archive_steps = [child for child in list(install_steps) if _xml_local_name(child.tag) == "installstep"]
        unnamed_step_key = _saved_key_of_unnamed(
            {step_key for step_key, _group_key, _number in selection_map},
            [str(child.attrib.get("name") or "").strip().casefold() for child in archive_steps], "step")
        for step in archive_steps:
            step_name = str(step.attrib.get("name") or "").strip()
            step_key = step_name.casefold() or unnamed_step_key
            group_list = _direct_child(step, "optionalfilegroups")
            result_groups: list[dict[str, Any]] = []
            if group_list is not None:
                archive_groups = [child for child in list(group_list) if _xml_local_name(child.tag) == "group"]
                unnamed_group_key = _saved_key_of_unnamed(
                    {group_key for saved_step, group_key, _number in selection_map if saved_step == step_key},
                    [str(child.attrib.get("name") or "").strip().casefold() for child in archive_groups], "group")
                page: list[tuple[ET.Element, str, tuple[str, str, int]]] = []
                for group in archive_groups:
                    group_name = str(group.attrib.get("name") or "").strip()
                    heading = (step_key, group_name.casefold() or unnamed_group_key)
                    archive_counts[heading] = archive_counts.get(heading, 0) + 1
                    page.append((group, group_name, (*heading, archive_counts[heading])))
                # Vortex saves a hidden page empty, FOMOD Plus with its default options.
                hidden = step_was_hidden(
                    step, flags, answered=any(selection_map.get(key) for _group, _name, key in page))
                for group, group_name, key in page:
                    if key not in selection_map or key in matched_group_keys:
                        return None, "source_fomod_does_not_cover_all_archive_groups"
                    selected_names = [] if hidden else selection_map[key]
                    plugins_node = _direct_child(group, "plugins")
                    plugin_nodes = ([] if plugins_node is None else [child for child in list(plugins_node) if _xml_local_name(child.tag) == "plugin"])
                    plugin_name_to_indices: dict[str, list[int]] = {}
                    for index, plugin in enumerate(plugin_nodes):
                        plugin_name = str(plugin.attrib.get("name") or "").strip()
                        if plugin_name:
                            plugin_name_to_indices.setdefault(plugin_name.casefold(), []).append(index)
                    chosen: list[dict[str, Any]] = []
                    chosen_indices: set[int] = set()
                    for selected_name in selected_names:
                        candidates = plugin_name_to_indices.get(selected_name.casefold(), [])
                        if len(candidates) != 1:
                            return None, "saved_fomod_plugin_cannot_be_resolved_uniquely"
                        index = candidates[0]
                        if index in chosen_indices:
                            return None, "saved_fomod_plugin_is_duplicated"
                        chosen_indices.add(index)
                        chosen.append({"name": selected_name, "idx": index})
                    group_type = str(group.attrib.get("type") or "").casefold()
                    if group_type == "selectexactlyone" and len(chosen) != 1 and not hidden:
                        return None, "saved_fomod_choice_violates_select_exactly_one"
                    if group_type == "selectatleastone" and len(chosen) < 1 and not hidden:
                        return None, "saved_fomod_choice_violates_select_at_least_one"
                    if group_type == "selectatmostone" and len(chosen) > 1:
                        return None, "saved_fomod_choice_violates_select_at_most_one"
                    result_groups.append({"name": group_name, "choices": chosen})
                    matched_group_keys.add(key)
                    _apply_selected_plugin_flags(plugin_nodes, [
                        str(plugin_nodes[index].attrib.get("name") or "").strip() for index in chosen_indices], flags, set())
            result_steps.append({"name": step_name, "groups": result_groups})
        if not result_steps or matched_group_keys != set(selection_map):
            return None, "saved_fomod_groups_do_not_match_archive_config"
        validated = _validate_vortex_fomod_choices({"type": "fomod", "options": result_steps})
        if validated is None:
            return None, "mapped_fomod_choices_failed_validation"
        return validated, None
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, ET.ParseError, subprocess.SubprocessError) as exc:
        reason = str(exc) or type(exc).__name__
        if logger:
            logger.warning("Could not convert saved FOMOD selections to Vortex native installer choices for %s: %s", archive_path, reason)
        return None, reason

def write_vortex_archive_queue(
    user_data_root: str | Path,
    game_id: str,
    jobs: list[dict[str, Any]],
    logger: logging.Logger | None = None,
    *,
    target_profile_id: str | None = None,
    target_download_directory: str | Path | None = None,
) -> Path:
    """Stage verified local archives and authenticated Nexus-download jobs for Vortex."""
    root = Path(user_data_root).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Vortex user-data folder does not exist: {root}")
    if not game_id or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-" for ch in str(game_id)):
        raise ValueError(f"Invalid Vortex target game ID: {game_id!r}")
    folder = root / QUEUE_FOLDER
    queue_path = folder / "queue.json"
    if queue_path.is_file():
        try:
            old = read_vortex_archive_queue(queue_path)
        except RuntimeError as exc:
            raise FileExistsError(f"An existing Vortex archive queue is unreadable; refusing to overwrite it: {queue_path}") from exc
        # A cancelled queue whose manager was closed early is abandoned, not pending.
        if old.get("finished") is not True and not queue_cancellation_requested(queue_path):
            statuses = [str(job.get("status") or "queued").casefold() for job in old.get("jobs", []) if isinstance(job, dict)]
            if any(status not in {"completed", "failed", "cancelled"} for status in statuses):
                abandon_unfinished_queue(queue_path, "Vortex", logger)
    safe_jobs: list[dict[str, Any]] = []
    for index, raw in enumerate(jobs):
        if not isinstance(raw, dict):
            continue
        job = dict(raw)
        archive_value = str(job.get("archivePath") or "").strip()
        if archive_value:
            archive_candidate = Path(archive_value).expanduser()
            if archive_candidate.is_symlink():
                raise ValueError(f"Queued Vortex archive path is a symbolic link: {archive_candidate}")
            archive = archive_candidate.resolve(strict=True)
            if not archive.is_file():
                raise FileNotFoundError(f"Queued Vortex archive is missing or is not a regular file: {archive}")
            job["archivePath"] = str(archive)
            job["downloadRequired"] = False
        else:
            try:
                nexus_mod_id = int(job.get("nexusModId") or 0)
                nexus_file_id = int(job.get("nexusFileId") or 0)
            except (TypeError, ValueError):
                nexus_mod_id = nexus_file_id = 0
            if nexus_mod_id <= 0 or nexus_file_id <= 0:
                raise ValueError(
                    f"Vortex queue job {index + 1} has neither a verified local archive nor a valid Nexus mod/file ID pair"
                )
            job["archivePath"] = None
            job["nexusModId"] = nexus_mod_id
            job["nexusFileId"] = nexus_file_id
            job["downloadSource"] = "nexus"
            job["downloadRequired"] = True
        job.update({
            "jobId": str(job.get("jobId") or f"mvtb-{index + 1:04d}"),
            "status": "queued",
            "attempts": 0,
        })
        safe_jobs.append(job)
    if not safe_jobs:
        raise ValueError("The Vortex native archive queue contains no valid jobs.")
    payload = {
        "schema": 1,
        "createdBy": "Mod Manager Toolkit",
        "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "targetGameId": str(game_id),
        "targetUserDataRoot": str(root),
        "targetProfileId": str(target_profile_id).strip() if target_profile_id else None,
        "targetDownloadDirectory": str(Path(target_download_directory).expanduser().resolve()) if target_download_directory else None,
        "phase": "downloading",
        "downloadsPrepared": False,
        "finished": False,
        "jobs": safe_jobs,
    }
    clear_queue_cancellation(queue_path)
    _atomic_json(queue_path, payload)
    if logger:
        logger.info("Staged Vortex native archive queue: jobs=%d game=%s path=%s", len(safe_jobs), game_id, queue_path)
    return queue_path


def launch_vortex_archive_queue(
    user_data_root: str | Path,
    vortex_executable: str | Path,
    logger: logging.Logger | None = None,
) -> subprocess.Popen[Any]:
    root = Path(user_data_root).expanduser().resolve()
    executable = Path(vortex_executable).expanduser().resolve()
    if not executable.is_file():
        raise FileNotFoundError(f"Vortex executable does not exist: {executable}")
    process = subprocess.Popen(
        [str(executable), "--user-data", str(root)],
        cwd=str(executable.parent), close_fds=True,
    )
    if logger:
        logger.info("Started Vortex for native Toolkit archive queue: pid=%s user_data=%s", process.pid, root)
    return process


def _vortex_is_running(logger: logging.Logger | None = None) -> bool:
    try:
        from .vortex_direct import find_running_mod_managers
        return "Vortex" in find_running_mod_managers()
    except Exception:
        if logger:
            logger.debug("Could not inspect Vortex process state while waiting for archive queue", exc_info=True)
        return True  # fail closed: do not infer completion from an unverified process query


def wait_for_vortex_archive_queue(
    queue_path: str | Path,
    process: subprocess.Popen[Any] | None = None,
    logger: logging.Logger | None = None,
    *,
    cancel_check: Callable[[], None] | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
    poll_interval: float = 1.0,
    startup_grace: float = 45.0,
    extension_load_timeout: float = 180.0,
    closed_grace: float = 5.0,
) -> dict[str, Any]:
    """Wait for all native Vortex installer callbacks; incomplete is never success."""
    terminal = {"completed", "failed", "cancelled"}
    path = Path(queue_path).expanduser().resolve()
    started = time.monotonic()
    inactive_since: float | None = None
    last_signature: tuple[Any, ...] | None = None
    cancellation_requested = False
    while True:
        if cancel_check is not None and not cancellation_requested:
            try:
                cancel_check()
            except Exception as exc:
                if not isinstance(exc, OperationCancelled):
                    raise
                request_queue_cancellation(path)
                cancellation_requested = True
                if logger:
                    logger.info("Cancellation requested; the active Vortex native install will finish and queued jobs will be cancelled")
        payload = read_vortex_archive_queue(path)
        jobs = [job for job in payload.get("jobs", []) if isinstance(job, dict)]
        statuses = [str(job.get("status") or "queued").casefold() for job in jobs]
        finished = payload.get("finished") is True and all(status in terminal for status in statuses)
        completed = statuses.count("completed")
        if progress_callback is not None:
            label = str(payload.get("currentMod") or "")
            if payload.get("waitingForGame"):
                label = f"Waiting for Vortex game selection: {payload.get('waitingForGame')}"
            elif not payload.get("extensionLoadedAt"):
                label = "Waiting for the Toolkit Vortex extension to load"
            try:
                progress_callback(completed, len(jobs), label)
            except OperationCancelled:
                # The active native install must still finish before a rollback.
                if not cancellation_requested:
                    request_queue_cancellation(path)
                    cancellation_requested = True
        signature = (tuple(statuses), finished, payload.get("waitingForGame"))
        if signature != last_signature and logger:
            logger.info(
                "Vortex native archive queue progress: completed=%d/%d failed=%d cancelled=%d finished=%s waiting_game=%s",
                completed, len(jobs), statuses.count("failed"), statuses.count("cancelled"),
                finished, payload.get("waitingForGame"),
            )
            last_signature = signature
        if finished:
            payload["bridgeWaitStatus"] = "completed"
            return payload
        if not payload.get("extensionLoadedAt") and time.monotonic() - started >= extension_load_timeout:
            payload["bridgeWaitStatus"] = "vortex_extension_not_loaded"
            payload["finished"] = False
            if logger:
                logger.error("Vortex did not acknowledge loading the Toolkit native archive extension within %.0f seconds", extension_load_timeout)
            return payload
        running = _vortex_is_running(logger)
        if not running:
            if inactive_since is None:
                inactive_since = time.monotonic()
            elif time.monotonic() - inactive_since >= closed_grace and time.monotonic() - started >= startup_grace:
                payload["bridgeWaitStatus"] = "vortex_closed_before_queue_finished"
                payload["finished"] = False
                return payload
        else:
            inactive_since = None
        time.sleep(max(0.2, float(poll_interval)))


def wait_for_vortex_to_close(
    logger: logging.Logger | None = None,
    *,
    cancel_check: Callable[[], None] | None = None,
    progress_callback: Callable[[str], None] | None = None,
    poll_interval: float = 1.0,
) -> None:
    """Wait until the user closes Vortex so direct LevelDB writes are safe."""
    last_notice = 0.0
    cancel_warned = False
    while True:
        if cancel_check is not None:
            cancel_check()
        if not _vortex_is_running(logger):
            if logger:
                logger.info("Vortex is closed; continuing with state.v2 read-back and metadata/profile finalization")
            return
        now = time.monotonic()
        if progress_callback is not None and now - last_notice >= 4.0:
            cancel_warned = report_close_progress(
                progress_callback, "Close Vortex to continue with metadata transfer and final verification.",
                "Vortex", logger, cancel_warned,
            )
            last_notice = now
        time.sleep(max(0.2, float(poll_interval)))
