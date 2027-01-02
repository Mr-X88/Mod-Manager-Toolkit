# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Install mods from their archives without starting MO2 or Vortex.

All questions come first, then the archives are unpacked. Every mod is built in a
temporary folder beside the target and renamed when it is complete, so an
interrupted run leaves no half installed mod. Existing mods are never changed.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
import zipfile
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path, PurePosixPath
from threading import Event, Lock
from typing import Any

from . import fomod_reconstruction as fomod
from .vortex_files import add_uploader_link, public_mod_credits
from .archive_layout import (
    CannotInstall, InstallPlan, SkippedByUser, plan_fomod_archive, plan_installed_files, plan_plain_archive,
    plugin_context, with_plugin_files, read_installer,
)
from .fomod_wizard import FomodWizard, vortex_choices
from .mod_file_copy import _remove_folder
from .worker_runtime import OperationCancelled

SKIP_ALL = "skip_all"
_WORKERS = 3
_COPY_BYTES = 1024 * 1024
_LARGE_ZIP_BYTES = 32 * 1024 * 1024

# Gets the job and the wizard; returns the answers, None to skip the mod, or SKIP_ALL.
AskFomod = Callable[[dict[str, Any], FomodWizard], Any]


def _saved_answers(job: dict[str, Any], record: dict[str, Any], archive: Path,
                   logger: logging.Logger) -> dict[str, Any] | None:
    """Return the saved choice of the source if it fits this archive completely."""
    from .fomod_conversion import convert_vortex_choices_to_mo2_fomod_plus
    from .vortex_archive_installer import build_vortex_native_fomod_choices

    if not job.get("fomodArchiveInstallerMode"):
        return None
    choices, reason = build_vortex_native_fomod_choices(record.get("fomod") or job.get("fomod"), archive, logger)
    if choices is not None:
        answers, report = convert_vortex_choices_to_mo2_fomod_plus(choices, archive, logger)
        if answers is not None:
            return answers
        reason = report.get("reason")
    logger.info("The saved FOMOD choice cannot be used: mod=%s reason=%s", job.get("modName"), reason)
    return None


def _plan(job: dict[str, Any], record: dict[str, Any], target: Any, context: dict[str, Any],
          ask: AskFomod | None, logger: logging.Logger) -> InstallPlan:
    path = Path(str(job["archivePath"]))
    if path.is_symlink() or not path.is_file():
        raise CannotInstall("the archive file no longer exists")
    path = path.resolve()
    archive, config, root = read_installer(path)
    if root is None:
        return plan_plain_archive(archive, target.manager, target.game_id, root_mod=target.is_root_mod(record),
                                  source_manager=target.source_manager)
    wizard = FomodWizard(root, context, record.get("fomod") or job.get("fomod"))
    if not wizard.needs_answers:
        answers = wizard.answers()
    else:
        answers = _saved_answers(job, record, path, logger)
        if answers is None:
            if ask is None:
                raise CannotInstall("no complete FOMOD choice is saved for this mod")
            answers = ask(job, wizard)
            if answers == SKIP_ALL:
                raise _SkipAll
            if answers is None:
                raise SkippedByUser("skipped in the FOMOD selection")
    plan = plan_fomod_archive(archive, str(config), root, answers, target.manager, target.game_id, context)
    job["installerChoices"] = vortex_choices(root, answers)
    return plan


def _plan_like_source(job: dict[str, Any], record: dict[str, Any], folder: Path | None, target: Any,
                      logger: logging.Logger, reason: CannotInstall) -> InstallPlan | None:
    """Use the installed files of the source if the archive alone has no certain result."""
    path = Path(str(job["archivePath"]))
    if folder is None or not path.is_file() or target.is_root_mod(record):
        return None
    try:
        plan = plan_installed_files(fomod.shared_archive_reader(path.resolve()), folder)
    except Exception as exc:  # the first reason is the one that helps the user
        logger.info("The installed files of the source could not be compared: mod=%s reason=%s", job.get("modName"), exc)
        return None
    if plan is not None:
        logger.info("The archive is installed with the files that the source has: mod=%s files=%d reason=%s",
                    job.get("modName"), len(plan.files), reason)
    return plan


class _SkipAll(Exception):
    pass


def _seven_zip_for_zip(path: Path, wanted: list[str], size: int) -> str | None:
    """Return 7-Zip if it unpacks these members of a ZIP faster than Python and finds them by the same names."""
    if size < _LARGE_ZIP_BYTES or not all(name.isascii() for name in wanted):
        return None
    with zipfile.ZipFile(path) as source:
        names = set(source.namelist())
    if not names.issuperset(wanted):
        return None
    from .vortex_files import _find_seven_zip_executable

    return _find_seven_zip_executable()


def _unpack(path: Path, members: Iterable[str], folder: Path, stop: Event) -> dict[str, Path]:
    """Unpack the members into ``folder``; checks the size and checksum of each one."""
    archive = fomod.shared_archive_reader(path)
    sizes = archive.list_files()
    wanted = sorted(set(members))
    result = {name: folder.joinpath(*name.split("/")) for name in wanted}
    if archive._is_zip_archive:
        program = _seven_zip_for_zip(path, wanted, sum(sizes[name] for name in wanted))
    else:
        program = archive._reader_path if archive._reader_name == "7zip" else None
        if not program:
            raise CannotInstall(f"7-Zip is needed to unpack {path.suffix} archives")
    if not program:
        with zipfile.ZipFile(path) as source:
            infos = {fomod._safe_relative(info.filename): info for info in source.infolist() if not info.is_dir()}
            for name, output in result.items():
                output.parent.mkdir(parents=True, exist_ok=True)
                with source.open(infos[name]) as reader, output.open("wb") as writer:
                    while chunk := reader.read(_COPY_BYTES):
                        if stop.is_set():
                            raise OperationCancelled("Operation cancelled by user.")
                        writer.write(chunk)
                changed = time.mktime((*infos[name].date_time, 0, 0, -1)) if infos[name].date_time[0] > 1980 else None
                if changed:
                    os.utime(output, (changed, changed))
    else:
        from .vortex_files import _archive_subprocess_kwargs

        folder.mkdir(parents=True, exist_ok=True)
        names = folder.with_name(folder.name + ".txt")
        names.write_text("\n".join(wanted) + "\n", encoding="utf-8", newline="\n")
        errors = folder.with_name(folder.name + ".log")
        with errors.open("wb") as log:
            process = subprocess.Popen(
                [str(program), "x", "-y", "-bd", "-bb0", "-spd", "-aoa", "-scsUTF-8", f"-o{folder}",
                 str(path), f"@{names}"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                **_archive_subprocess_kwargs(background=True))
            try:
                while process.poll() is None:
                    if stop.wait(0.05):
                        raise OperationCancelled("Operation cancelled by user.")
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
        if process.returncode:
            text = errors.read_text(encoding="utf-8", errors="replace").strip()[-300:]
            raise CannotInstall(f"7-Zip reported error {process.returncode} while unpacking: {text}")
    for name, output in result.items():
        if not output.is_file() or output.stat().st_size != sizes[name]:
            raise CannotInstall(f"a file could not be unpacked completely: {name}")
    return result


def _build_and_store(job: dict[str, Any], record: dict[str, Any], plan: InstallPlan, workspace: Path,
                     target: Any, stop: Event) -> tuple[Path, int]:
    """Build the mod; then its archive is worth a copy in the downloads of the manager."""
    built = _build(Path(str(job["archivePath"])).resolve(), plan, workspace, stop)
    if stop.is_set():
        raise OperationCancelled("Operation cancelled by user.")
    target.store_archive(job, record)
    return built


def _build(path: Path, plan: InstallPlan, workspace: Path, stop: Event) -> tuple[Path, int]:
    """Unpack an archive and arrange its files as in the finished mod."""
    unpacked = _unpack(path, plan.files.values(), workspace / "a", stop)
    uses = Counter(plan.files.values())
    mod = workspace / "m"
    mod.mkdir()
    size = 0
    for target, member in plan.files.items():
        output = mod.joinpath(*PurePosixPath(target).parts)
        output.parent.mkdir(parents=True, exist_ok=True)
        uses[member] -= 1
        if uses[member]:
            shutil.copy2(unpacked[member], output)
        else:
            os.replace(unpacked[member], output)
        size += output.stat().st_size
    return mod, size


class _StoresArchives:
    """Copies archives from the Windows Downloads folder into the downloads of the mod manager."""
    logger: logging.Logger
    root_mod_ids: set[str] | None = None  # the user's list of root mods, read when it is needed

    def __init__(self) -> None:
        self._store_lock = Lock()  # several mods can share one archive
        self._stored_files: list[Path] = []

    def _download_folder(self) -> Path | None:
        """Return the download folder of the game, or None to leave the archives where they are."""
        raise NotImplementedError

    def store_archive(self, job: dict[str, Any], record: dict[str, Any]) -> None:
        """Copy the archive of a finished job; runs in a worker thread."""
        from .vortex_direct import _materialize_source_archive_for_vortex

        folder = self._download_folder() if job.get("foundInDownloadsFolder") else None
        if folder is None:
            return
        path = Path(str(job["archivePath"]))
        known = record.get("archive") if isinstance(record.get("archive"), dict) else {}
        with self._store_lock:
            # The name of the source, not "Mod (1).7z" of the browser.
            stored = _materialize_source_archive_for_vortex(
                path.parent, folder.parent, folder.name,
                {**known, "fileName": known.get("fileName") or path.name}, self.logger, source_path=path)
            if stored.get("targetPath"):
                job["storedArchive"] = stored
                if not stored.get("targetFileReused"):
                    self._stored_files.append(Path(stored["targetPath"]))

    def rollback(self) -> None:
        """Remove the copies of this run; the originals are still in the Downloads folder."""
        for path in self._stored_files:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                self.logger.warning("Could not remove a copied archive during rollback: %s (%s)", path, exc)
        self._stored_files.clear()


def _has_mo2_root_folder(record: dict[str, Any]) -> bool:
    extension = (record.get("extensions") or {}).get("mo2")
    return isinstance(extension, dict) and extension.get("hasRootFolder") is True


def _belongs_beside_game_exe(target: Any, record: dict[str, Any]) -> bool:
    """Detect a root mod such as SKSE itself.

    The option "Auto Root Injector" marks these mods only when mod files are copied.
    """
    from .root_injector import load_root_mod_ids, root_mod_reasons, user_root_mod_list_root

    if target.root_mod_ids is None:
        target.root_mod_ids = load_root_mod_ids(user_root_mod_list_root(), target.logger)
    return bool(root_mod_reasons(record, target.root_mod_ids))


class Mo2Target(_StoresArchives):
    """Puts mods into the mods folder of an MO2 instance."""
    manager = "MO2"
    result_key = "installedMod"
    manager_version = None
    source_manager = ""

    def __init__(self, instance: str | Path, manifest: dict[str, Any], logger: logging.Logger):
        from .mo2_instance import mo2_instance_paths, resolve_mo2_instance

        super().__init__()
        self.logger = logger
        paths = mo2_instance_paths(resolve_mo2_instance(instance))
        self.folder = Path(paths["mods"]).resolve()
        self._downloads = Path(paths["downloads"]).resolve() if paths.get("downloads") else None
        profile = (manifest.get("profiles") or [{}])[0]
        self.game_id = profile.get("gameDomain") or (manifest.get("game") or {}).get("domain")
        self.source_manager = str((manifest.get("source") or {}).get("manager") or "")
        if paths.get("executable"):
            old_queues = Path(paths["executable"]).parent / "plugins" / "data" / "MVTBArchiveInstaller"
            for queue_file in old_queues.glob("*/queue.json"):
                retire_manager_queue(queue_file, logger)

    def is_root_mod(self, record: dict[str, Any]) -> bool:
        return _belongs_beside_game_exe(self, record)

    def name(self, job: dict[str, Any], _record: dict[str, Any]) -> str:
        return str(job["modName"])  # checked against the mods folder when it was queued

    def arrange(self, plan: InstallPlan, record: dict[str, Any]) -> InstallPlan:
        """Leave out a foreign meta.ini and use the folders of Root Builder for root mods."""
        from .root_injector import mo2_root_layout

        files = plan.files
        if self.is_root_mod(record):
            layout = mo2_root_layout(files, from_mo2=_has_mo2_root_folder(record))
            files = {layout[target]: member for target, member in files.items()}
        files = {target: member for target, member in files.items() if target and target.casefold() != "meta.ini"}
        return InstallPlan(files, plan.fomod_steps)

    def _archive_reference(self, archive: Path) -> str:
        """Return the name MO2 saves: with the full path for an archive outside of its downloads."""
        if self._downloads is None or archive.resolve().parent == self._downloads:
            return archive.name
        return archive.resolve().as_posix()

    def register(self, folder: Path, name: str, job: dict[str, Any], record: dict[str, Any],
                 plan: InstallPlan, _size: int) -> None:
        """Write the meta.ini MO2 creates; the metadata step adds the rest later."""
        from .companion import FOMOD_PLUS_KEY, _patch_ini_sections

        archive = Path(str((job.get("storedArchive") or {}).get("targetPath") or job["archivePath"]))
        mod_id, file_id = int(job.get("nexusModId") or 0), int(job.get("nexusFileId") or 0)
        sections = {
            "General": {**self._mod_game(mod_id, record),
                        "modid": str(mod_id), "version": str(record.get("version") or ""),
                        "installationFile": self._archive_reference(archive), "repository": "Nexus"},
            "installedFiles": {"1\\modid": str(mod_id), "1\\fileid": str(file_id), "size": "1"},
        }
        if plan.fomod_steps and plan.fomod_steps["steps"]:
            sections["Plugins"] = {FOMOD_PLUS_KEY: json.dumps(
                plan.fomod_steps, ensure_ascii=False, separators=(",", ":"))}
        (folder / "meta.ini").write_text(_patch_ini_sections("", sections), encoding="utf-8")
        if job.get("storedArchive"):
            self._write_download_info(archive, mod_id, file_id, record)

    def _mod_game(self, mod_id: int, record: dict[str, Any]) -> dict[str, str]:
        """Return the entry that tells MO2 that the mod ID belongs to another game."""
        from .game_identity import mo2_game_name, record_nexus_domain

        name = mo2_game_name(record_nexus_domain(record, self.game_id)) if mod_id else None
        return {"gameName": name} if name else {}

    def _write_download_info(self, archive: Path, mod_id: int, file_id: int, record: dict[str, Any]) -> None:
        """Write the file MO2 keeps beside a download, so that it shows the archive as installed."""
        from .companion import _patch_ini_sections

        info = archive.with_name(archive.name + ".meta")
        if info.exists():
            return
        values = {"installed": "true", "uninstalled": "false", "paused": "false", "removed": "false",
                  "version": str(record.get("version") or "")}
        if mod_id and file_id:
            values.update(self._mod_game(mod_id, record), modID=str(mod_id), fileID=str(file_id))
        info.write_text(_patch_ini_sections("", {"General": values}), encoding="utf-8")
        self._stored_files.append(info)

    def _download_folder(self) -> Path | None:
        return self._downloads

    def finish(self) -> None:
        """Nothing to do: the profile gets its mod list in the metadata step."""


class VortexTarget(_StoresArchives):
    """Puts mods into the staging folder of a closed Vortex and registers them.

    Vortex removes every download entry whose file is not in its own folder, and
    would then ask for the download again.
    """
    manager = "Vortex"
    result_key = "installedModId"
    source_manager = ""

    def __init__(self, user_data: str | Path, game_id: str, logger: logging.Logger,
                 selection: dict[str, Any] | None = None, *, db_factory: Any = None, lock: Any = None):
        from . import vortex_direct as vortex

        super().__init__()
        self._vortex, self.user_data, self.game_id = vortex, Path(user_data).resolve(), str(game_id)
        self.logger, self.selection, self._db_factory = logger, selection, db_factory
        self._lock = lock or nullcontext()
        with self._lock:
            self._check_closed()
            state = vortex.load_vortex_leveldb_state(self.user_data, logger, db_factory=db_factory)
        retire_manager_queue(self.user_data / "mvtb-archive-installer" / "queue.json", logger)
        self.folder = vortex._resolve_staging_folder(state, self.user_data, self.game_id)
        persistent = state.get("persistent") or {}
        self._mods = dict((persistent.get("mods") or {}).get(self.game_id) or {})
        self._downloads = {
            Path(str(row.get("localPath") or "").replace("\\", "/")).name.casefold(): row
            for row in ((persistent.get("downloads") or {}).get("files") or {}).values() if isinstance(row, dict)}
        self._download_rows = dict((persistent.get("downloads") or {}).get("files") or {})
        self._download_root = vortex._resolve_vortex_download_root(state, self.user_data, logger)
        self._new_downloads: dict[str, dict[str, Any]] = {}
        self._changed_downloads: dict[str, dict[str, Any]] = {}
        self._names = {item.name for item in self.folder.iterdir()} if self.folder.is_dir() else set()
        self._new: dict[str, dict[str, Any]] = {}
        self.manager_version = (state.get("app") or {}).get("appVersion")

    def _check_closed(self) -> None:
        self._vortex.ensure_mod_managers_closed(manager_names=("Vortex",))
        if self._db_factory is None:
            self._vortex.clear_stale_vortex_leveldb_lock(self.user_data, self.logger)

    def is_root_mod(self, record: dict[str, Any]) -> bool:
        from .vortex_direct import _vortex_mod_type_id
        return _vortex_mod_type_id(record).casefold() == "dinput" or _belongs_beside_game_exe(self, record)

    def name(self, job: dict[str, Any], record: dict[str, Any]) -> str:
        vortex = self._vortex
        base = vortex._vortex_safe_install_name(Path(str(job["archivePath"])).stem)
        key, _fingerprint = vortex._allocate_vortex_mod_storage_key(record, base, self._mods, {}, self._names)
        self._names.add(key)
        return key

    def arrange(self, plan: InstallPlan, record: dict[str, Any]) -> InstallPlan:
        """Put the files of a mod with a Root folder in MO2 where Vortex deploys them from."""
        from .root_injector import mo2_relative_to_vortex, mo2_root_layout

        if not (_has_mo2_root_folder(record) and self.is_root_mod(record)):
            return plan
        layout = mo2_root_layout(plan.files, from_mo2=True)
        files = {mo2_relative_to_vortex(layout[target], True): member for target, member in plan.files.items()}
        return InstallPlan({target: member for target, member in files.items() if target}, plan.fomod_steps)

    def register(self, _folder: Path, name: str, job: dict[str, Any], record: dict[str, Any],
                 _plan: InstallPlan, size: int) -> None:
        entry = self._vortex._build_new_vortex_mod_record(
            record, name, self.game_id, int(time.time() * 1000), size, self.selection)
        if self.is_root_mod(record):
            entry["type"] = "dinput"  # Vortex deploys it into the game folder instead of Data
        # Like Vortex, take the author and uploader that the package lacks from the download.
        download = self._downloads.get(Path(str(job["archivePath"])).name.casefold())
        entry["attributes"].update(public_mod_credits(entry["attributes"], download))
        add_uploader_link(entry["attributes"])
        if job.get("installerChoices"):
            entry["attributes"]["installerChoices"] = job["installerChoices"]
        if job.get("storedArchive"):
            self._link_archive(entry, name, job["storedArchive"], record)
        self._new[name] = entry

    def _download_folder(self) -> Path | None:
        from .selection import normalize_selection

        if self._download_root is None or not normalize_selection(self.selection).get("archive", True):
            return None
        return self._download_root / self.game_id

    def _link_archive(self, entry: dict[str, Any], name: str, stored: dict[str, Any], record: dict[str, Any]) -> None:
        """Add the download entry of a copied archive and link the mod to it."""
        source = deepcopy(record)
        source.pop("archiveId", None)  # IDs of the source mean nothing here
        extension = (source.get("extensions") or {}).get("vortex")
        if isinstance(extension, dict):
            extension.pop("archiveId", None)
        source["archive"] = {**(source.get("archive") or {}), "fileName": stored["localFileName"]}
        archive_id = self._vortex._attach_download_metadata(
            source, name, self.game_id, int(time.time() * 1000), self._download_rows, self._new_downloads,
            set(self._download_rows) | set(self._new_downloads), self.logger, transfer_selection=self.selection,
            updated_downloads=self._changed_downloads, archive_materialization=stored)
        if archive_id:
            entry["archiveId"] = archive_id
            entry["attributes"].update(fileMD5=stored["fileMD5"], fileSize=stored["sizeBytes"])

    def finish(self) -> None:
        """Register all new mods in one database write."""
        if not self._new:
            return
        with self._lock:
            self._check_closed()
            persistent: dict[str, Any] = {"mods": {self.game_id: self._new}}
            downloads = {**self._changed_downloads, **self._new_downloads}
            if downloads:
                persistent["downloads"] = {"files": downloads}
            self._vortex.write_vortex_leveldb_patch(
                self.user_data, {"persistent": persistent}, self.logger, db_factory=self._db_factory)


def remove_installed_folders(folders: Iterable[str | Path], logger: logging.Logger) -> None:
    """Undo an installation; the caller restores the database or the profile."""
    for folder in map(Path, folders):
        if folder.is_dir() and not folder.is_symlink():
            _remove_folder(folder)
            logger.info("Removed a newly installed mod folder during rollback: %s", folder)


def install_archives(jobs: list[dict[str, Any]], target: Mo2Target | VortexTarget, manifest: dict[str, Any],
                     logger: logging.Logger, *, ask_fomod: AskFomod | None = None,
                     created_folders: list[str] | None = None, cancel_check: Callable[[], None] | None = None,
                     progress_callback: Callable[[int, int, str], None] | None = None,
                     package_files: dict[str, bytes] | None = None,
                     source_mods_root: str | Path | None = None) -> dict[str, Any]:
    """Install every job and return the jobs with ``status`` and, if it failed, ``error``.

    ``package_files`` are the files beside the manifest, with the plugin lists of the profile.
    ``source_mods_root`` is the folder with the installed mods of the source, if it is on this computer.
    The finished folders are added to ``created_folders`` for a later rollback.
    """
    from .root_injector import source_folder_for_record

    jobs = [dict(job) for job in jobs]
    source_manager = str((manifest.get("source") or {}).get("manager") or "")
    created = created_folders if created_folders is not None else []
    first_created = len(created)
    records = {str(item.get("id")): item for item in manifest.get("mods") or [] if isinstance(item, dict)}
    profiles = manifest.get("profiles") or [{}]
    context = plugin_context(with_plugin_files(profiles[0], package_files), target.manager, target.manager_version, target.game_id)
    check = cancel_check or (lambda: None)
    report = progress_callback or (lambda _current, _total, _name: None)
    started = time.monotonic()

    def fail(job: dict[str, Any], exc: Exception, status: str = "failed") -> None:
        job.update(status=status, error=str(exc) or type(exc).__name__)

    plans: list[tuple[dict[str, Any], dict[str, Any], InstallPlan]] = []
    skip_all = False
    for number, job in enumerate(jobs):
        check()
        report(0, len(jobs), str(job.get("modName") or ""))
        record = records.get(str(job.get("sourceModRef")), {})
        if not job.get("archivePath"):
            fail(job, CannotInstall("the archive is not on this computer and must be downloaded first"), "download_required")
            continue
        try:
            try:
                plan = _plan(job, record, target, context, (lambda *_args: None) if skip_all else ask_fomod, logger)
            except SkippedByUser:
                raise
            except CannotInstall as exc:
                plan = _plan_like_source(
                    job, record, source_folder_for_record(record, source_manager, source_mods_root), target, logger, exc)
                if plan is None:
                    raise
            plans.append((job, record, target.arrange(plan, record)))
        except _SkipAll:
            skip_all = True
            fail(job, CannotInstall("skipped in the FOMOD selection"))
        except OperationCancelled:
            raise
        except Exception as exc:  # one unusual archive must not stop the other mods
            if not isinstance(exc, CannotInstall):
                logger.exception("Could not read the installer of an archive: mod=%s", job.get("modName"))
            fail(job, exc)

    stop = Event()
    workspaces: list[Path] = []
    pool = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="mmt-archive-install")
    try:
        target.folder.mkdir(parents=True, exist_ok=True)
        waiting = list(reversed(plans))
        running: dict[Any, tuple[dict[str, Any], dict[str, Any], InstallPlan, Path]] = {}
        done = 0
        while waiting or running:
            check()
            while waiting and len(running) < _WORKERS:
                job, record, plan = waiting.pop()
                workspace = Path(tempfile.mkdtemp(prefix=".mvtb-", dir=target.folder))
                workspaces.append(workspace)
                future = pool.submit(_build_and_store, job, record, plan, workspace, target, stop)
                running[future] = (job, record, plan, workspace)
                report(done, len(plans), str(job.get("modName") or ""))
            finished, _open = wait(running, timeout=0.2, return_when=FIRST_COMPLETED)
            for future in finished:
                job, record, plan, workspace = running.pop(future)
                done += 1
                try:
                    folder, size = future.result()
                    name = target.name(job, record)
                    destination = target.folder / name
                    if os.path.lexists(destination):
                        raise CannotInstall(f"the target folder already exists: {name}")
                    target.register(folder, name, job, record, plan, size)
                    os.rename(folder, destination)
                    created.append(str(destination))
                    job.update(status="completed", files=len(plan.files), sizeBytes=size, **{target.result_key: name})
                    logger.info("Installed from archive: mod=%s folder=%s files=%d bytes=%d fomod=%s",
                                job.get("modName"), name, len(plan.files), size, plan.fomod_steps is not None)
                except OperationCancelled:
                    raise
                except Exception as exc:
                    if not isinstance(exc, CannotInstall):
                        logger.exception("Could not install an archive: mod=%s", job.get("modName"))
                    fail(job, exc)
                finally:
                    _remove_folder(workspace)
                report(done, len(plans), str(job.get("modName") or ""))
        check()
        target.finish()
    except BaseException:
        stop.set()
        pool.shutdown(wait=True)
        remove_installed_folders(created[first_created:], logger)
        del created[first_created:]
        target.rollback()
        raise
    finally:
        pool.shutdown(wait=True)
        for workspace in workspaces:
            _remove_folder(workspace)
    _log_result(jobs, target.manager, time.monotonic() - started, logger)
    return {"finished": True, "bridgeWaitStatus": "completed", "installedBy": "Mod Manager Toolkit", "jobs": jobs}


def _log_result(jobs: list[dict[str, Any]], manager: str, seconds: float, logger: logging.Logger) -> None:
    from .logging_setup import mod_issue_group_extra
    from .user_notifications import user_note

    installed = sum(job.get("status") == "completed" for job in jobs)
    logger.info("Archive installation by the Toolkit finished: target=%s installed=%d not_installed=%d elapsed=%.1fs",
                manager, installed, len(jobs) - installed, seconds,
                extra={"mvtb_archive_jobs": [str(job.get("sourceModName") or job.get("modName")) for job in jobs]})
    for status, title, key in (("download_required", "Archives must be downloaded first", "user_note_download_first"),
                               ("failed", "Archives could not be installed", "user_note_archive_failed")):
        rows = [job for job in jobs if job.get("status") == status]
        if rows:
            logger.info(
                "%s: %d mod(s) were not installed:\n%s", title, len(rows),
                "\n".join(f"  {job.get('sourceModName') or job.get('modName')}: {job.get('error')}" for job in rows),
                extra={**user_note(key, [job.get("sourceModName") or job.get("modName") for job in rows]), **mod_issue_group_extra(
                    title, [{"name": str(job.get("sourceModName") or job.get("modName")),
                             "file": Path(str(job.get("archivePath") or job.get("sourceArchiveFileName")
                                              or job.get("expectedArchiveFileName") or "")).name,
                             "details": str(job.get("error"))} for job in rows],
                    issue="These mods were selected but not installed from their archives.",
                    details="Correct the cause and run the transfer again; mods that are already installed are kept.")})


def retire_manager_queue(queue_file: Path, logger: logging.Logger) -> None:
    """End a job list that an older Toolkit version left for its plugin in the manager.

    Otherwise the manager would install those archives at its next start.
    """
    try:
        payload = json.loads(queue_file.read_text(encoding="utf-8"))
        jobs = [job for job in payload.get("jobs") or [] if isinstance(job, dict)]
        if payload.get("createdBy") != "Mod Manager Toolkit" or payload.get("finished") is True:
            return
        for job in jobs:
            if job.get("status") not in {"completed", "failed", "cancelled"}:
                job.update(status="cancelled", error="Replaced by the installation in the Mod Manager Toolkit.")
        payload.update(finished=True, autoStart=False)
        temporary = queue_file.with_name(queue_file.name + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, queue_file)
        logger.info("Ended an unfinished job list of an earlier Toolkit version: %s", queue_file)
    except FileNotFoundError:
        return
    except (OSError, ValueError, AttributeError) as exc:
        logger.warning("An old job list could not be ended: %s (%s)", queue_file, exc)
