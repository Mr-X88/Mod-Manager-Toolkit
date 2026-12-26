"""MO2-side queue runner and safe FOMOD preset installer.

The plugin intentionally delegates archive unpacking, metadata creation,
conflict handling, and final mod registration to MO2.  It only supplies the
selected file tree when it can prove that the queued preset is compatible
with a simple XML FOMOD. Unsupported/conditional installers fall through to
MO2's regular FOMOD installer instead of silently installing the wrong files.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import mobase
from PyQt6.QtCore import QTimer

# Must equal PLUGIN_FOLDER in the Toolkit's mo2_archive_installer.py: both sides
# derive the shared queue location from it. This file runs inside MO2 and cannot
# import the Toolkit package.
PLUGIN_FOLDER = "MVTBArchiveInstaller"
PLUGIN_NAME = "MVTB Archive Installer"
RUNNER_NAME = "MVTB Archive Queue Runner"


def _clean(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def _profile_queue_namespace(organizer) -> str:
    """Mirror the Bridge's path-derived queue namespace for the active MO2 profile."""
    profile_path = str(organizer.profilePath() or "")
    normalized = os.path.normcase(os.path.abspath(profile_path)).casefold()
    return hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()[:20]


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def _entry_full_path(parent_path: str, entry) -> str:
    try:
        value = str(entry.path())
        if value:
            return value.replace("/", "\\").strip("\\")
    except Exception:
        pass
    try:
        name = str(entry.name())
    except Exception:
        name = ""
    return (str(parent_path).strip("\\/") + "\\" + name).strip("\\")


def _find_module_config(tree):
    found = []

    def visit(parent_path, entry):
        try:
            if not entry.isFile():
                return mobase.IFileTree.WalkReturn.CONTINUE
            full = _entry_full_path(parent_path, entry)
            parts = [part for part in full.replace("/", "\\").split("\\") if part]
            if len(parts) >= 2 and parts[-2].casefold() == "fomod" and parts[-1].casefold() == "moduleconfig.xml":
                found.append((full, entry))
        except Exception:
            return mobase.IFileTree.WalkReturn.CONTINUE
        return mobase.IFileTree.WalkReturn.CONTINUE

    tree.walk(visit, "\\")
    if len(found) != 1:
        return None
    full, entry = found[0]
    parts = full.split("\\")
    fomod_index = next((i for i, part in enumerate(parts) if part.casefold() == "fomod"), -1)
    root_prefix = "\\".join(parts[:fomod_index]) if fomod_index > 0 else ""
    return full, root_prefix, entry


def _selected_lookup(fomod: dict) -> dict[tuple[str, str], set[str]] | None:
    if not isinstance(fomod, dict) or str(fomod.get("selectionState") or "").casefold() != "known":
        return None
    entries = fomod.get("selections")
    if not isinstance(entries, list):
        return None
    result: dict[tuple[str, str], set[str]] = {}
    for item in entries:
        if not isinstance(item, dict):
            return None
        step = _clean(item.get("stepName") or item.get("step"))
        group = _clean(item.get("groupName") or item.get("group"))
        if not step or not group:
            return None
        raw = item.get("selectedPlugins", item.get("selected", item.get("choices", [])))
        if not isinstance(raw, list):
            return None
        values = set()
        for choice in raw:
            if isinstance(choice, dict):
                choice = choice.get("name") or choice.get("pluginName")
            if str(choice or "").strip():
                values.add(_clean(choice))
        result[(step, group)] = values
    return result


def _local_name(node) -> str:
    return node.tag.rsplit("}", 1)[-1].casefold()


def _children(node, name: str):
    return [child for child in list(node) if _local_name(child) == name.casefold()]


def _descendant(node, name: str):
    return [child for child in node.iter() if _local_name(child) == name.casefold()]


def _safe_relative(value: str) -> str | None:
    value = str(value or "").replace("/", "\\").strip()
    if not value:
        return ""
    parts = [part for part in value.split("\\") if part]
    if any(part in {".", ".."} for part in parts) or value.startswith("\\") or re.match(r"^[A-Za-z]:", value):
        return None
    return "\\".join(parts)


def _copy_tree_entry(source_tree, destination_tree, source_path: str, destination_path: str) -> bool:
    source_path = _safe_relative(source_path)
    destination_path = _safe_relative(destination_path)
    if source_path is None or destination_path is None or not source_path:
        return False
    try:
        entry = source_tree.find(source_path)
    except Exception:
        entry = None
    if entry is None:
        return False
    try:
        if entry.isDir():
            target = destination_tree.addDirectory(destination_path or entry.name())
            for child in entry.astree():
                target.copy(child, "", mobase.IFileTree.InsertPolicy.MERGE)
        else:
            dest = destination_path
            if not dest or dest.endswith(("\\", "/")):
                dest = (dest.rstrip("\\/") + "\\" + str(entry.name())).strip("\\")
            destination_tree.copy(entry, dest, mobase.IFileTree.InsertPolicy.REPLACE)
        return True
    except Exception:
        return False


def _has_fomod_script(tree) -> bool:
    """Return True when the archive contains a FOMOD script we cannot safely replay."""
    found = False

    def visit(parent_path, entry):
        nonlocal found
        try:
            if entry.isFile():
                full = _entry_full_path(parent_path, entry)
                parts = [part.casefold() for part in full.replace("/", "\\").split("\\") if part]
                if "fomod" in parts[:-1] and parts[-1] in {"script.cs", "script.xml"}:
                    found = True
                    return mobase.IFileTree.WalkReturn.STOP
        except Exception:
            pass
        return mobase.IFileTree.WalkReturn.CONTINUE

    tree.walk(visit, "\\")
    return found


def _build_selected_tree(source_tree, module_root: str, root, selection: dict) -> object | None:
    """Apply required + user-selected file descriptors for uncomplicated FOMODs."""
    # Conditional install expressions, dependencies, and scripted installers
    # require MO2's complete FOMOD evaluator. If any are present, let MO2's
    # native installer show its normal wizard instead of approximating them.
    unsafe_constructs = (
        "conditionalInstalls", "dependencies", "dependencyType", "conditionFlags",
        "visible", "pattern",
    )
    if any(_descendant(root, name) for name in unsafe_constructs):
        return None
    selected_groups = _selected_lookup(selection)
    if selected_groups is None:
        return None

    install_steps = _descendant(root, "installSteps")
    if not install_steps:
        return None
    groups_seen: set[tuple[str, str]] = set()
    descriptors: list[tuple[str, str]] = []

    # Root-level requiredInstallFiles are independent of option selections.
    for required in _descendant(root, "requiredInstallFiles"):
        for item in list(required):
            kind = _local_name(item)
            if kind not in {"file", "folder"}:
                continue
            if item.attrib.get("installIfUsable", "false").casefold() == "true" or item.attrib.get("alwaysInstall", "false").casefold() == "true":
                return None
            if str(item.attrib.get("priority", "0")).strip() not in {"", "0"}:
                return None
            descriptors.append((item.attrib.get("source", ""), item.attrib.get("destination", "")))

    for step in _descendant(install_steps[0], "installStep"):
        step_name = _clean(step.attrib.get("name"))
        groups_containers = _children(step, "optionalFileGroups")
        if not groups_containers:
            continue
        for group in _children(groups_containers[0], "group"):
            group_name = _clean(group.attrib.get("name"))
            key = (step_name, group_name)
            groups_seen.add(key)
            if key not in selected_groups:
                return None
            selected = selected_groups[key]
            plugins_containers = _children(group, "plugins")
            if not plugins_containers:
                continue
            all_plugin_names = set()
            selected_count = 0
            for plugin in _children(plugins_containers[0], "plugin"):
                plugin_name = _clean(plugin.attrib.get("name"))
                if plugin_name:
                    all_plugin_names.add(plugin_name)
                if plugin_name not in selected:
                    continue
                selected_count += 1
                # Condition flags and dependency-based plugin types need MO2's
                # own evaluator; do not claim those archives.
                if _descendant(plugin, "conditionFlags") or _descendant(plugin, "dependencyType"):
                    return None
                for files_node in _children(plugin, "files"):
                    for item in list(files_node):
                        kind = _local_name(item)
                        if kind not in {"file", "folder"}:
                            continue
                        if item.attrib.get("installIfUsable", "false").casefold() == "true" or item.attrib.get("alwaysInstall", "false").casefold() == "true":
                            return None
                        if str(item.attrib.get("priority", "0")).strip() not in {"", "0"}:
                            return None
                        descriptors.append((item.attrib.get("source", ""), item.attrib.get("destination", "")))
            if selected - all_plugin_names:
                return None
            group_type = _clean(group.attrib.get("type"))
            # Keep the Bridge's automatic path deliberately conservative.  A
            # preset is replayed only when it satisfies the group's actual
            # cardinality rule; malformed or unfamiliar rules fall back to
            # MO2's complete native FOMOD evaluator.
            if group_type == "selectexactlyone" and selected_count != 1:
                return None
            if group_type == "selectatleastone" and selected_count < 1:
                return None
            if group_type == "selectatmostone" and selected_count > 1:
                return None
            if group_type == "selectall" and selected_count != len(all_plugin_names):
                return None
            if group_type not in {
                "selectexactlyone", "selectatleastone", "selectatmostone",
                "selectall", "selectany",
            }:
                return None

    # A recorded group absent from the current archive means that the preset
    # belongs to another FOMOD version; let the native installer ask instead.
    if set(selected_groups) - groups_seen:
        return None
    if not descriptors:
        return None

    result = source_tree.createOrphanTree()
    for source, destination in descriptors:
        prefixed_source = (module_root + "\\" + str(source or "")).strip("\\") if module_root else str(source or "")
        if not _copy_tree_entry(source_tree, result, prefixed_source, str(destination or "")):
            return None
    return result


class MVTBArchiveInstaller(mobase.IPluginInstallerSimple):
    def __init__(self):
        super().__init__()
        self._organizer = None
        self._current_job = None
        self._active_selection = None
        self._applied = False
        self._queue_runner = None

    def name(self) -> str:
        return PLUGIN_NAME

    def author(self) -> str:
        return "Mod Manager Toolkit"

    def description(self) -> str:
        return "Applies compatible stored FOMOD selections for Bridge archive jobs; unsupported installers fall back to MO2."

    def version(self):
        return mobase.VersionInfo(0, 1, 0, mobase.ReleaseType.BETA)

    def settings(self):
        # Required by MO2's IPlugin interface; the Bridge controls presets
        # through its queue JSON, so there are no user-editable plugin settings.
        return []

    def enabledByDefault(self) -> bool:
        return True

    def init(self, organizer) -> bool:
        self._organizer = organizer
        # MO2's Python plugin entry point below returns one plugin object only.
        # The queue runner used to be a second class in this module but was not
        # returned by createPlugin(), so MO2 never initialized it. Keep the
        # runner alive as a child of the registered installer and initialize it
        # against the same organizer; it then receives the normal UI/profile
        # lifecycle callbacks and remains resident for the session.
        try:
            self._queue_runner = MVTBArchiveQueueRunner()
            if not self._queue_runner.init(organizer):
                self._queue_runner = None
                return False
        except Exception:
            self._queue_runner = None
            return False
        return True

    def priority(self) -> int:
        # Prefer this plugin only when a Bridge queue job provides a compatible preset.
        return 120

    def isManualInstaller(self) -> bool:
        return False

    def onInstallationStart(self, archive: str, reinstallation: bool, current_mod) -> None:
        self._current_job = None
        self._active_selection = None
        self._applied = False
        self._supported_config = None
        data_root = Path(self._organizer.pluginDataPath()) / PLUGIN_FOLDER / _profile_queue_namespace(self._organizer)
        active = _read_json(data_root / "active.json", {})
        if isinstance(active, dict) and os.path.normcase(os.path.abspath(archive)).casefold() == os.path.normcase(os.path.abspath(str(active.get("archivePath") or ""))).casefold():
            self._current_job = active
            self._active_selection = active.get("fomod") if isinstance(active.get("fomod"), dict) else None

    def isArchiveSupported(self, tree) -> bool:
        if not self._current_job or not self._current_job.get("fomodArchiveInstallerMode"):
            return False
        if not isinstance(self._active_selection, dict) or self._active_selection.get("selectionState") != "known":
            return False
        located = _find_module_config(tree)
        if located is None or _has_fomod_script(tree):
            return False
        try:
            temp_path = self._manager().extractFile(located[2], True)
            if not temp_path:
                return False
            root = ET.parse(str(temp_path)).getroot()
            selected_tree = _build_selected_tree(tree, located[1], root, self._active_selection)
            # Keep only a boolean; install() regenerates the selected tree.
            self._supported_config = located
            return selected_tree is not None
        except Exception:
            return False

    def install(self, name, tree, version: str, nexus_id: int):
        if not self._current_job or not self._active_selection or not getattr(self, "_supported_config", None):
            return mobase.InstallResult.NOT_ATTEMPTED
        try:
            temp_path = self._manager().extractFile(self._supported_config[2], True)
            root = ET.parse(str(temp_path)).getroot()
            selected_tree = _build_selected_tree(tree, self._supported_config[1], root, self._active_selection)
            if selected_tree is None:
                return mobase.InstallResult.NOT_ATTEMPTED
            # MO2's XML FOMOD installer reads fomod/info.xml for the package's
            # canonical version and Nexus mod ID. Preserve that native metadata
            # behaviour while keeping the Bridge's explicit variant name.
            result_version = version
            result_nexus_id = nexus_id
            config_path = str(self._supported_config[0]).replace("/", "\\")
            info_path = config_path.rsplit("\\", 1)[0] + "\\info.xml"
            info_entry = tree.find(info_path)
            if info_entry is not None:
                info_temp = self._manager().extractFile(info_entry, True)
                if info_temp:
                    info_root = ET.parse(str(info_temp)).getroot()
                    for node in info_root.iter():
                        tag = _local_name(node)
                        value = str(node.text or "").strip()
                        if not value:
                            continue
                        if tag == "version":
                            result_version = value
                        elif tag == "id":
                            try:
                                parsed_id = int(value)
                                if parsed_id > 0:
                                    result_nexus_id = parsed_id
                            except ValueError:
                                pass
            # Persist the original Bridge choice payload unchanged.  Normalized
            # comparison views are built only by the Bridge when it compares
            # candidates later; the installer's output tree stays native MO2 data.
            self._applied = True
            return (mobase.InstallResult.SUCCESS, selected_tree, result_version, result_nexus_id)
        except Exception:
            self._applied = False
            return mobase.InstallResult.NOT_ATTEMPTED

    def onInstallationEnd(self, result, new_mod) -> None:
        job = self._current_job
        if job and new_mod is not None:
            profile = str(job.get("sourceProfile") or "").strip()
            if profile:
                tag = "{transfer:" + profile.replace("{", "").replace("}", "") + "}"
                comments = str(new_mod.comments() or "")
                if tag.casefold() not in comments.casefold():
                    new_mod.setComments((comments.rstrip() + " " + tag).strip())
            if self._applied and isinstance(self._active_selection, dict):
                new_mod.setPluginSetting(self.name(), "fomodSelectionsJson", json.dumps(self._active_selection, ensure_ascii=False, separators=(",", ":")))
            self._organizer.modDataChanged(new_mod)
        self._current_job = None
        self._active_selection = None
        self._applied = False
        self._supported_config = None


class MVTBArchiveQueueRunner(mobase.IPlugin):
    def __init__(self):
        super().__init__()
        self._organizer = None
        self._window = None
        self._running = False
        self._download_manager = None
        self._download_complete_ids: set[int] = set()
        self._download_failed_ids: set[int] = set()
        # Only IDs started by this runner instance are safe to await. A queue
        # recovered after an MO2 restart must not assume that old callbacks
        # will still arrive or silently install an unverified partial file.
        self._active_download_ids: set[int] = set()

    def name(self) -> str:
        return RUNNER_NAME

    def author(self) -> str:
        return "Mod Manager Toolkit"

    def description(self) -> str:
        return "Processes Bridge archive installation jobs through MO2's native installer queue."

    def version(self):
        return mobase.VersionInfo(0, 1, 0, mobase.ReleaseType.BETA)

    def enabledByDefault(self) -> bool:
        return True

    def master(self) -> str:
        return PLUGIN_NAME

    def settings(self):
        return []

    def init(self, organizer) -> bool:
        self._organizer = organizer
        # MO2 owns authentication, Nexus API access, transfer, and download
        # storage. The Bridge only supplies the exact (mod ID, file ID) pair.
        try:
            self._download_manager = organizer.downloadManager()
            if self._download_manager is not None:
                self._download_manager.onDownloadComplete(self._on_download_complete)
                self._download_manager.onDownloadFailed(self._on_download_failed)
        except Exception:
            self._download_manager = None
        organizer.onUserInterfaceInitialized(self._on_ui_ready)
        try:
            organizer.onProfileChanged(self._on_profile_changed)
        except Exception:
            pass
        return True

    def _queue_paths(self):
        root = Path(self._organizer.pluginDataPath()) / PLUGIN_FOLDER / _profile_queue_namespace(self._organizer)
        return root, root / "queue.json", root / "active.json"

    def _on_ui_ready(self, window) -> None:
        self._window = window
        QTimer.singleShot(900, self._process_next)

    def _on_profile_changed(self, _old_profile, _new_profile) -> None:
        # A user may open MO2 manually with another profile while a queue is
        # waiting. Resume only after the configured destination profile loads.
        QTimer.singleShot(500, self._process_next)

    def _save_queue(self, queue_file: Path, payload: dict) -> None:
        _write_json(queue_file, payload)

    def _on_download_complete(self, download_id) -> None:
        try:
            normalized_id = int(download_id)
            self._download_complete_ids.add(normalized_id)
            self._active_download_ids.discard(normalized_id)
        except (TypeError, ValueError):
            return
        QTimer.singleShot(0, self._process_next)

    def _on_download_failed(self, download_id) -> None:
        try:
            normalized_id = int(download_id)
            self._download_failed_ids.add(normalized_id)
            self._active_download_ids.discard(normalized_id)
        except (TypeError, ValueError):
            return
        QTimer.singleShot(0, self._process_next)

    def _verify_downloaded_archive(self, job: dict, download_id: int) -> Path:
        if self._download_manager is None:
            raise RuntimeError("MO2 native download manager is unavailable")
        archive_candidate = Path(str(self._download_manager.downloadPath(int(download_id)) or "")).expanduser()
        if archive_candidate.is_symlink():
            raise RuntimeError("MO2 reported a symbolic link as the downloaded archive")
        archive = archive_candidate.resolve(strict=True)
        if not archive.is_file():
            raise RuntimeError("MO2 reported download completion but the resulting archive is not a regular file")
        expected_name = str(job.get("expectedArchiveFileName") or "").strip()
        if expected_name and archive.name.casefold() != Path(expected_name).name.casefold():
            raise RuntimeError(f"Downloaded archive filename does not match the source metadata: {archive.name!r}")
        expected_size = job.get("expectedFileSize")
        if expected_size not in (None, ""):
            try:
                expected_size = int(expected_size)
            except (TypeError, ValueError):
                expected_size = 0
            if expected_size > 0 and archive.stat().st_size != expected_size:
                raise RuntimeError("Downloaded archive size does not match the source metadata")
        expected_md5 = str(job.get("expectedFileMD5") or "").strip().casefold()
        if expected_md5:
            digest = hashlib.md5()
            with archive.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest().casefold() != expected_md5:
                raise RuntimeError("Downloaded archive MD5 does not match the source metadata")
        # The file was requested from MO2's authenticated Nexus manager using
        # this job's exact ID pair. If MO2 wrote a sidecar, reject contradictory
        # IDs; absence of a sidecar does not erase the request provenance.
        sidecar = archive.with_name(archive.name + ".meta")
        if sidecar.is_file():
            raw_meta = {}
            try:
                for line in sidecar.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                    if "=" in line and not line.lstrip().startswith(("[", ";", "#")):
                        key, value = line.split("=", 1)
                        raw_meta[key.strip().casefold()] = value.strip()
            except OSError:
                raw_meta = {}
            expected_mod = str(job.get("nexusModId") or "").strip()
            expected_file = str(job.get("nexusFileId") or "").strip()
            side_mod = str(raw_meta.get("modid") or raw_meta.get("nexusmodid") or "").strip()
            side_file = str(raw_meta.get("fileid") or raw_meta.get("nexusfileid") or "").strip()
            if side_mod and side_mod != expected_mod:
                raise RuntimeError("MO2 download sidecar contains a different Nexus mod ID")
            if side_file and side_file != expected_file:
                raise RuntimeError("MO2 download sidecar contains a different Nexus file ID")
        return archive

    def _process_active_download(self, queue_file: Path, payload: dict, jobs: list) -> bool:
        active = payload.get("activeDownload")
        if not isinstance(active, dict):
            return False
        try:
            download_id = int(active.get("downloadId"))
        except (TypeError, ValueError):
            job = next((item for item in jobs if isinstance(item, dict) and str(item.get("jobId")) == str(active.get("jobId"))), None)
            if job is not None and job.get("status") == "downloading":
                job["status"] = "failed"
                job["error"] = "MO2's saved active download record was malformed; the archive was not installed."
            payload.pop("activeDownload", None)
            self._save_queue(queue_file, payload)
            QTimer.singleShot(150, self._process_next)
            return True
        job = next((item for item in jobs if isinstance(item, dict) and str(item.get("jobId")) == str(active.get("jobId"))), None)
        if job is None:
            payload.pop("activeDownload", None)
            self._save_queue(queue_file, payload)
            QTimer.singleShot(150, self._process_next)
            return True
        if download_id in self._download_failed_ids:
            self._download_failed_ids.discard(download_id)
            self._active_download_ids.discard(download_id)
            job["status"] = "failed"
            job["error"] = "MO2's native download manager reported that the Nexus download failed."
        elif download_id in self._download_complete_ids:
            self._download_complete_ids.discard(download_id)
            self._active_download_ids.discard(download_id)
            try:
                archive = self._verify_downloaded_archive(job, download_id)
                if payload.get("cancelRequested") is True:
                    job["status"] = "cancelled"
                    job["error"] = "Cancelled by the Mod Manager Toolkit user after the active download completed."
                else:
                    job["archivePath"] = str(archive)
                    job["downloadRequired"] = False
                    job["downloadVerified"] = True
                    job["downloadId"] = download_id
                    job["status"] = "queued"
            except Exception as exc:
                job["status"] = "failed"
                job["error"] = "Downloaded archive failed identity verification: " + str(exc)
        elif download_id not in self._active_download_ids:
            # The activeDownload record survived an MO2 restart, but this
            # process never started it and cannot receive the old callback.
            job["status"] = "failed"
            job["error"] = (
                "MO2 was restarted while the native Nexus download was active. "
                "Verify the archive manually; the Toolkit will not start a duplicate download."
            )
        else:
            QTimer.singleShot(1000, self._process_next)
            return True
        job["finishedAt"] = __import__("datetime").datetime.now().isoformat(timespec="seconds")
        payload.pop("activeDownload", None)
        self._save_queue(queue_file, payload)
        QTimer.singleShot(250, self._process_next)
        return True

    def _process_next(self) -> None:
        if self._running or self._organizer is None:
            return
        self._running = True
        try:
            root, queue_file, active_file = self._queue_paths()
            payload = _read_json(queue_file, None)
            if not isinstance(payload, dict) or payload.get("autoStart") is not True:
                return
            # The Toolkit requests cancellation with a separate file because this
            # runner rewrites queue.json when a blocking installMod() returns.
            if queue_file.with_name("cancel.json").exists():
                payload["cancelRequested"] = True
            target_profile = str(payload.get("targetProfile") or "").strip()
            current_profile = str(self._organizer.profileName() or "").strip()
            if target_profile and current_profile.casefold() != target_profile.casefold():
                payload["waitingForTargetProfile"] = target_profile
                self._save_queue(queue_file, payload)
                return
            payload.pop("waitingForTargetProfile", None)
            jobs = payload.get("jobs") if isinstance(payload.get("jobs"), list) else []
            if self._process_active_download(queue_file, payload, jobs):
                return
            if payload.get("cancelRequested") is True:
                for pending in jobs:
                    if isinstance(pending, dict) and pending.get("status") in {"queued", "retry", "downloading"}:
                        pending["status"] = "cancelled"
                        pending["error"] = "Cancelled by the Mod Manager Toolkit user."
                payload.pop("activeDownload", None)
                payload["finished"] = True
                payload["cancelledByBridge"] = True
                self._save_queue(queue_file, payload)
                return
            # Phase 1: complete and verify every authenticated native download
            # before MO2 starts installing any archive from this batch.
            if payload.get("downloadsPrepared") is not True:
                download_index = next((
                    i for i, item in enumerate(jobs)
                    if isinstance(item, dict)
                    and item.get("status") in {"queued", "retry"}
                    and item.get("downloadRequired") is True
                    and not str(item.get("archivePath") or "").strip()
                ), None)
                if download_index is None:
                    payload["downloadsPrepared"] = True
                    payload["phase"] = "installing"
                    payload["downloadsPreparedAt"] = __import__("datetime").datetime.now().isoformat(timespec="seconds")
                    self._save_queue(queue_file, payload)
                    QTimer.singleShot(150, self._process_next)
                    return
                job = jobs[download_index]
                try:
                    nexus_mod_id = int(job.get("nexusModId") or 0)
                    nexus_file_id = int(job.get("nexusFileId") or 0)
                except (TypeError, ValueError):
                    nexus_mod_id = nexus_file_id = 0
                manager = self._download_manager
                if manager is None or nexus_mod_id <= 0 or nexus_file_id <= 0:
                    job["status"] = "failed"
                    job["error"] = "A local archive is unavailable and MO2 could not start a verified Nexus download."
                    self._save_queue(queue_file, payload)
                    QTimer.singleShot(250, self._process_next)
                    return
                try:
                    download_id = int(manager.startDownloadNexusFile(nexus_mod_id, nexus_file_id))
                    self._active_download_ids.add(download_id)
                    job["status"] = "downloading"
                    job["downloadId"] = download_id
                    job["downloadStartedAt"] = __import__("datetime").datetime.now().isoformat(timespec="seconds")
                    payload["phase"] = "downloading"
                    payload["activeDownload"] = {"jobId": job.get("jobId"), "downloadId": download_id, "nexusModId": nexus_mod_id, "nexusFileId": nexus_file_id}
                    self._save_queue(queue_file, payload)
                    QTimer.singleShot(1000, self._process_next)
                except Exception as exc:
                    job["status"] = "failed"
                    job["error"] = "MO2 native Nexus download could not be started: " + str(exc)
                    self._save_queue(queue_file, payload)
                    QTimer.singleShot(250, self._process_next)
                return

            payload["phase"] = "installing"
            index = next((
                i for i, item in enumerate(jobs)
                if isinstance(item, dict) and item.get("status") in {"queued", "retry"}
                and str(item.get("archivePath") or "").strip()
            ), None)
            if index is None:
                # Any queued job without a verified local archive at this point
                # is a malformed/manual job, not something MO2 may guess.
                for pending in jobs:
                    if isinstance(pending, dict) and pending.get("status") in {"queued", "retry"}:
                        pending["status"] = "failed"
                        pending["error"] = "No verified local archive is available after the download phase."
                payload["finished"] = True
                payload["phase"] = "finished"
                self._save_queue(queue_file, payload)
                return
            job = jobs[index]
            archive_value = str(job.get("archivePath") or "").strip()
            # Selection above guarantees an archive path in the install phase.
            archive = Path(archive_value).expanduser().resolve()
            if not archive.is_file() or archive.is_symlink():
                job["status"] = "failed"
                job["error"] = "Archive no longer exists or is unsafe"
                self._save_queue(queue_file, payload)
                QTimer.singleShot(250, self._process_next)
                return
            job["status"] = "installing"
            job["attempts"] = int(job.get("attempts") or 0) + 1
            self._save_queue(queue_file, payload)
            _write_json(active_file, job)
            try:
                installed = self._organizer.installMod(str(archive), str(job.get("modName") or archive.stem))
                job["status"] = "completed" if installed is not None else "cancelled"
                job["installedMod"] = str(installed.name()) if installed is not None else None
                if installed is not None:
                    # The target profile is selected before the queue starts.  A
                    # newly created mod is explicitly enabled there after MO2
                    # has completed its own installation/registration path.
                    try:
                        enabled = bool(self._organizer.modList().setActive(installed.name(), True))
                        job["enabledInTargetProfile"] = enabled
                        if not enabled:
                            job["warning"] = "Installed successfully, but MO2 could not enable the mod in the target profile."
                    except Exception as enable_error:
                        job["enabledInTargetProfile"] = False
                        job["warning"] = "Installed successfully, but enabling the mod failed: " + str(enable_error)
                    # Even when the saved preset was not usable, keep a provenance tag.
                    profile = str(job.get("sourceProfile") or "").strip()
                    if profile:
                        tag = "{transfer:" + profile.replace("{", "").replace("}", "") + "}"
                        comments = str(installed.comments() or "")
                        if tag.casefold() not in comments.casefold():
                            installed.setComments((comments.rstrip() + " " + tag).strip())
                    self._organizer.modDataChanged(installed)
            except Exception as exc:
                job["status"] = "failed"
                job["error"] = str(exc)
            finally:
                try:
                    active_file.unlink(missing_ok=True)
                except OSError:
                    pass
                self._save_queue(queue_file, payload)
            # Actual MO2 installArchive is stateful; each native install finishes
            # before the next one starts. Archive discovery / comparison in the
            # Bridge is parallelized separately.
            QTimer.singleShot(300, self._process_next)
        finally:
            self._running = False


def createPlugin() -> mobase.IPlugin:
    return MVTBArchiveInstaller()
