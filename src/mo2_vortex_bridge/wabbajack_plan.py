"""Check a Wabbajack list before anything is installed.

For every mod of the chosen profile MMT finds out whether it uses FOMOD,
whether the choices are known and whether the target already has it. MMT itself
installs the others from the finished temporary installation and links the archive
files; MO2 and Vortex are not opened for this.

FOMOD Plus stores nothing for a mod without FOMOD. That a mod has none is only
certain once its archive was looked at, on this computer or in the file list
that Nexus Mods publishes.

An installed mod is only used instead of the list's mod if its FOMOD choices are
the same, if it has no FOMOD, or if its files are exactly those of the list.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from .nexus_file_contents import ArchiveContents, fetch_archive_contents, nexus_file
from .wabbajack import read_wabbajack_modlist_document
from .wabbajack_downloads import (
    ManualDownloadPlan, _file_hash, manual_archives, required_archives, reuse_local_archives,
)

FOMOD_NONE, FOMOD_COMPLETE, FOMOD_MISSING, FOMOD_UNCHECKED = "none", "complete", "missing", "unknown"
# What the user sees: where the FOMOD choices of a mod come from.
FOMOD_PLUS, FOMOD_LIST, FOMOD_BOTH, FOMOD_DIFFERENT = "plus", "list", "both", "different"
FOMOD_STATES = (FOMOD_NONE, FOMOD_PLUS, FOMOD_LIST, FOMOD_BOTH, FOMOD_DIFFERENT, FOMOD_MISSING, FOMOD_UNCHECKED)
WAY_FILES, WAY_VARIANT, WAY_SKIP, WAY_NONE = "files", "variant", "skip", "none"
_TEMP_BSA = "temp_bsa_files"


@dataclass
class ModPlan:
    """What MMT knows about one mod of the list."""

    folder: str
    archives: list[dict[str, Any]] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)
    fomod: str = FOMOD_UNCHECKED
    changed: bool = False  # Wabbajack's files differ from what the archive installs
    selections: list[dict[str, Any]] = field(default_factory=list)  # FOMOD choices of the list
    target: str = ""  # name of the matching mod in the target manager
    target_key: str = ""  # its MO2 folder name or Vortex key
    target_folder: Path | None = None
    same_choice: bool | None = None  # FOMOD Version Matching against that mod
    identical: bool | None = None  # that mod holds exactly the files of the list
    recovered: bool = False  # MMT worked out the FOMOD choices from the list and the archive
    confirmed: bool = False  # the list proves the choices of its FOMOD Plus data
    unproven: bool = False  # its FOMOD choices are not comparable and its files differ
    supplied: bool = False  # not installed by Wabbajack: the target's files are used

    @property
    def fomod_state(self) -> str:
        """Return one of FOMOD_STATES."""
        if self.target and self.same_choice is False:
            return FOMOD_DIFFERENT
        if self.fomod != FOMOD_COMPLETE:
            return self.fomod
        return FOMOD_LIST if self.recovered else FOMOD_BOTH if self.confirmed else FOMOD_PLUS

    @property
    def choice_open(self) -> bool:
        """True if the FOMOD choice is not known and no installed mod has the same files."""
        return self.fomod in {FOMOD_MISSING, FOMOD_UNCHECKED} and not self.identical

    @property
    def archive_possible(self) -> bool:
        """True if the archive alone gives the files of the list, without a question."""
        return self.fomod in {FOMOD_NONE, FOMOD_COMPLETE} and not self.changed and len(self.archives) == 1

    @property
    def reusable(self) -> bool:
        """True if the target manager already has this mod as the list needs it."""
        return self.supplied or (bool(self.target) and self.same_choice is not False and not self.unproven)

    @property
    def missing(self) -> bool:
        return any(not item.get("path") for item in self.archives)


@dataclass
class WabbajackPlan(ManualDownloadPlan):
    """The checked list with the choices of the user."""

    mods: list[ModPlan] = field(default_factory=list)
    profile: str = ""
    include_files: bool = True  # the user wants the mod files of Wabbajack
    confirmed: bool = False  # the user chose to continue; otherwise MMT only checks again
    list_file: str = ""
    install_root: str = ""  # where the Wabbajack window installs, beside the manager's mods
    installed: bool = False  # Wabbajack has finished there
    game_folder: str = ""  # set in the target manager
    game_version: str = ""
    list_game_version: str = ""  # the list was made for this version
    game_files_absent: list[str] = field(default_factory=list)  # not there, or of another version

    def __repr__(self) -> str:  # keeps the run log short
        return f"<WabbajackPlan mods={len(self.mods)} missing={len(self.missing)} reused={self.reused}>"

    def way(self, mod: ModPlan) -> str:
        """Return how this mod reaches the target manager."""
        if mod.reusable:
            return WAY_SKIP
        if not self.include_files:
            return WAY_NONE
        return WAY_VARIANT if mod.target else WAY_FILES


def _parts(value: Any) -> list[str]:
    return [part for part in str(value or "").replace("\\", "/").split("/") if part not in {"", "."}]


def _kind(directive: dict[str, Any]) -> str:
    return str(directive.get("$type") or "").split(",", 1)[0].split("+", 1)[0].strip().casefold()


def _mod_folder(directive: dict[str, Any]) -> str:
    parts = _parts(directive.get("To"))
    return parts[1] if len(parts) > 2 and parts[0].casefold() == "mods" else ""


def _archive_hash(directive: dict[str, Any]) -> str:
    path = directive.get("ArchiveHashPath")
    return str(path[0]) if isinstance(path, list) and path else ""


def _is_meta(directive: dict[str, Any]) -> bool:
    parts = _parts(directive.get("To"))
    return len(parts) == 3 and parts[2].casefold() == "meta.ini"


def _plain_copies(files: list[dict[str, Any]]) -> bool:
    """True if every file comes unchanged and directly from one archive."""
    return (
        bool(files)
        and all(_kind(item) == "fromarchive" and len(item.get("ArchiveHashPath") or []) == 2 for item in files)
        and len({_archive_hash(item) for item in files}) == 1
    )


def _simple_root(files: list[dict[str, Any]]) -> str | None:
    """Return the archive folder that a normal installation would unpack.

    None means that the files were picked or renamed, as a FOMOD does.
    """
    roots = set()
    for item in files:
        target = "/".join(_parts(item["To"])[2:]).casefold()
        source = "/".join(_parts(item["ArchiveHashPath"][1])).casefold()
        if not source.endswith(target) or (source != target and source[:-len(target)][-1:] != "/"):
            return None
        roots.add(source[:-len(target)])
    if len(roots) != 1:
        return None
    root = roots.pop()
    return root if root.count("/") <= 1 or (root.count("/") == 2 and root.endswith("/data/")) else None


def _archive_gives_same_files(files: list[dict[str, Any]], members: Iterable[str]) -> bool:
    """Compare a normal installation of the archive with the files of the list."""
    root = _simple_root(files)
    if root is None:
        return False
    names = {name.replace("\\", "/").casefold() for name in members}
    if not root.endswith("data/") and any(not name.startswith(root) for name in names):
        return False
    installed = {name[len(root):] for name in names if name.startswith(root)}
    return installed == {"/".join(_parts(item["To"])[2:]).casefold() for item in files}


_members_cache: dict[tuple[str, int, int], list[str]] = {}


def _archive_members(path: str, logger: logging.Logger) -> list[str] | None:
    from .fomod_reconstruction import _ArchiveReader

    try:
        info = os.stat(path)
        key = (os.path.normcase(path), info.st_size, info.st_mtime_ns)
        if key not in _members_cache:
            _members_cache[key] = list(_ArchiveReader(Path(path)).list_files())
        return _members_cache[key]
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
        logger.warning("Could not list the archive %s: %s", path, exc)
        return None


def _has_module_config(members: Iterable[str]) -> bool:
    return any(_parts(name.casefold())[-2:] == ["fomod", "moduleconfig.xml"] for name in members)


def _judge_mod(
    mod: ModPlan, record_state: str, remote: dict[Any, ArchiveContents], logger: logging.Logger,
) -> None:
    """Set ``fomod`` and ``changed`` from the list and the contents of the archives."""
    listings: list[Iterable[str] | None] = []
    installers: list[bool | None] = []
    for item in mod.archives:
        if item.get("path"):
            members = _archive_members(item["path"], logger)
            listings.append(members)
            installers.append(None if members is None else _has_module_config(members))
        else:
            known = remote.get(nexus_file(item["link"]))
            listings.append(known.files if known else None)
            installers.append(known.fomod if known else None)
    if record_state == "known":
        mod.fomod = FOMOD_COMPLETE
    elif record_state or any(installers):
        mod.fomod = FOMOD_MISSING
    elif all(item is not None for item in installers):
        mod.fomod = FOMOD_NONE
    plain = _plain_copies(mod.files)
    if not plain:
        mod.changed = True
    elif mod.fomod in {FOMOD_NONE, FOMOD_UNCHECKED}:
        members = listings[0] if len(listings) == 1 else None
        mod.changed = (
            not _archive_gives_same_files(mod.files, members) if members is not None
            else _simple_root(mod.files) is None
        )


def _only_these_files(folder: Path, wanted: set[str]) -> bool:
    """True if the folder has no other files than ``wanted`` that belong to the mod."""
    for current, _folders, names in os.walk(folder):
        base = Path(current).relative_to(folder).as_posix().casefold()
        for name in names:
            path = name.casefold() if base == "." else f"{base}/{name.casefold()}"
            # MMT keeps copies such as meta.ini.backup-<time> beside the meta.ini.
            if path not in wanted and not path.startswith(("meta.ini", "fomod/")):
                return False
    return True


def _folder_holds_files(
    folder: Path, files: list[dict[str, Any]], check_cancelled: Callable[[], Any], *, exact: bool = False,
) -> bool:
    """True if every file of the list exists there with the same content.

    ``exact`` also forbids more files, which another FOMOD choice would leave.
    """
    pairs = []
    for item in files:
        parts = _parts(item.get("To"))[2:]
        if ".." in parts or not isinstance(item.get("Size"), int):
            return False
        path = folder.joinpath(*parts)
        try:
            if not path.is_file() or path.stat().st_size != item["Size"]:
                return False
        except OSError:
            return False
        pairs.append((path, str(item.get("Hash") or "")))
    try:
        if exact and not _only_these_files(
                folder, {"/".join(_parts(item.get("To"))[2:]).casefold() for item in files}):
            return False
        return bool(pairs) and all(_file_hash(path, check_cancelled) == digest for path, digest in pairs)
    except InterruptedError:
        raise
    except OSError:
        return False


def profile_candidates(list_file: Path, record: dict[str, Any], logger: logging.Logger) -> list[dict[str, Any]]:
    """Return the profiles of the list; only one if the choice is clear."""
    from .collection_transfer import inspect_wabbajack_profile_snapshots

    candidates = inspect_wabbajack_profile_snapshots(list_file, logger)
    wanted = str(record.get("profileName") or "").strip().casefold()
    return [item for item in candidates if str(item["name"]).casefold() == wanted] or candidates


def add_fomod_states(
    list_file: Path, candidates: list[dict[str, Any]], downloads_root: Path, archive_folders: Iterable[str],
    target: str, args: list[Any], logger: logging.Logger, *,
    progress: Callable[[int, int, str], Any] | None = None, check_cancelled: Callable[[], Any] = lambda: None,
) -> None:
    """Count the FOMOD states of every profile for the profile selection."""
    folders = list(archive_folders)
    for item in candidates:
        name = str(item["name"])
        states = count_fomod_states(
            list_file, name, downloads_root, folders, target, args, logger,
            progress=None if progress is None else (
                lambda current, total, label, name=name: progress(current, total, f"{name}: {label}")),
            check_cancelled=check_cancelled)
        if states is not None:
            item["fomodStates"] = states


def count_fomod_states(
    list_file: Path, profile: str, downloads_root: Path, archive_folders: Iterable[str],
    target: str, args: list[Any], logger: logging.Logger, *,
    progress: Callable[[int, int, str], Any] | None = None, check_cancelled: Callable[[], Any] = lambda: None,
) -> dict[str, int] | None:
    """Work out the FOMOD choices of a profile and count the states; None if that failed."""
    try:
        plan = build_plan(
            list_file, profile, downloads_root, archive_folders, target, args, logger, preview=True,
            progress=progress, check_cancelled=check_cancelled)
    except InterruptedError:  # a cancellation is an OSError, too
        raise
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        logger.warning("The FOMOD states of the profile %s are only known from the list: %s", profile or "-", exc)
        return None
    counts = Counter(mod.fomod_state for mod in plan.mods)
    states = {state: counts[state] for state in FOMOD_STATES}
    logger.info("FOMOD states of the profile %s: %s", profile or "-", states)
    return states


def _match_target(
    list_file: Path, profile: str, target: str, args: list[Any], logger: logging.Logger,
) -> dict[str, dict[str, Any]]:
    """Run the configured Mod Matching and FOMOD Version Matching, read-only."""
    from .bundle import read_bundle_contents
    from .collection_transfer import _extract_profile_members, export_wabbajack_modlist_as_collection_bundle
    from .transfer import plan_collection_mo2_mod_file_refs
    from .vortex_direct import plan_collection_vortex_mod_file_refs

    options = next(value for value in args if isinstance(value, dict))
    rows = next(value for value in args if isinstance(value, list))
    selection = {key: value for key, value in options.items()
                 if not key.startswith("mvtb_") and key != "auto_root_injector"}
    compare_fomod = bool(options.get("mvtb_fomod_version_matching", True))
    matches: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(prefix="mmt-wabbajack-plan-") as temporary:
        bundle = Path(temporary) / "list.json"
        export_wabbajack_modlist_as_collection_bundle(
            list_file, bundle, logger, selected_profile_name=profile or None, for_matching=True)
        manifest, _extras = read_bundle_contents(bundle)
        members, _records = _extract_profile_members(manifest)
        if target == "mo2":
            plan_collection_mo2_mod_file_refs(
                bundle, args[0], logger, matching_rows=rows, selection=selection,
                fomod_version_matching=compare_fomod, matches=matches)
        else:
            plan_collection_vortex_mod_file_refs(
                manifest, members, args[0], args[1], logger,
                matching_rows=rows, selection=selection,
                fomod_version_matching=compare_fomod, matches=matches)
    folders = {
        str(item.get("id")): str(((item.get("extensions") or {}).get("wabbajack") or {}).get("sourceFolderName") or "")
        for item in manifest.get("mods", []) if isinstance(item, dict)
    }
    return {folders[ref].casefold(): match for ref, match in matches.items() if folders.get(ref)}


def _same_folder(
    mods_root: Path, name: str, files: list[dict[str, Any]], check_cancelled: Callable[[], Any],
) -> dict[str, Any] | None:
    """Match an MO2 mod by its name if it has exactly the files of the list.

    Mods without Nexus IDs and version cannot be found by Mod Matching. Without
    this, the second import of a list would refuse them, as their folder exists.
    """
    folder = mods_root / name
    if Path(name).name != name or not folder.is_dir() or not _folder_holds_files(
            folder, files, check_cancelled, exact=True):
        return None
    return {"name": name, "folder": folder, "same_choice": None, "candidates": [(name, name, folder)]}


def same_file_targets(
    manifest: dict[str, Any], mods_root: Path, check_cancelled: Callable[[], Any] = lambda: None,
) -> dict[str, str | None]:
    """Find mods of an exported list that no archive identifies in MO2, by name and files."""
    wabbajack = (manifest.get("extensions") or {}).get("wabbajack") or {}
    members = {}
    for item in manifest.get("mods", []):
        info = ((item.get("extensions") or {}).get("wabbajack") or {}) if isinstance(item, dict) else {}
        if info.get("profileMember") and not info.get("archiveRefs") and info.get("sourceFolderName"):
            members[str(info["sourceFolderName"]).casefold()] = (str(item["id"]), str(info["sourceFolderName"]))
    files: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in wabbajack.get("directives") or [] if members else []:
        folder = _mod_folder(item).casefold() if isinstance(item, dict) else ""
        if folder in members and not _is_meta(item):
            files[folder].append(item)
    return {ref: name for key, (ref, name) in members.items()
            if _same_folder(mods_root, name, files[key], check_cancelled)}


def _take_match(
    mod: ModPlan, match: dict[str, Any], separate: bool, check_cancelled: Callable[[], Any],
) -> None:
    """Decide whether an installed mod can stand in for the mod of the list."""
    candidates = match["candidates"]
    mod.same_choice = match["same_choice"]
    needs_proof = mod.same_choice is None and mod.fomod != FOMOD_NONE
    chosen = next((item for item in candidates if item[2] == match["folder"]), candidates[0])
    if mod.same_choice is None:
        same_files = next((item for item in candidates if item[2] is not None and _folder_holds_files(
            item[2], mod.files, check_cancelled, exact=needs_proof)), None)
        if same_files is None and match["folder"] is None and not (separate and needs_proof):
            return  # several mods match and nothing tells them apart
        chosen, mod.identical = same_files or chosen, same_files is not None
        mod.unproven = separate and needs_proof and same_files is None
    mod.target_key, mod.target, mod.target_folder = chosen
    if mod.target_folder is not None and mod.reusable:
        if mod.identical is None:
            mod.identical = _folder_holds_files(mod.target_folder, mod.files, check_cancelled)
        # The import keeps this mod, so Wabbajack neither downloads nor installs it.
        mod.supplied = True


def build_plan(
    list_file: Path, profile: str, downloads_root: Path, archive_folders: Iterable[str],
    target: str, args: list[Any], logger: logging.Logger, *,
    links: dict[str, str] | None = None, verify: bool = False, include_files: bool = True,
    preview: bool = False,
    progress: Callable[[int, int, str], Any] | None = None,
    check_cancelled: Callable[[], Any] = lambda: None,
) -> WabbajackPlan:
    """Check every mod of the profile; nothing is installed or changed.

    Archives found elsewhere are copied into ``downloads_root``, but not for a ``preview``.
    """
    from .collection_transfer import (
        _wabbajack_inline_profile_and_mod_metadata, _wabbajack_parse_profile_snapshot, load_wabbajack_fomod_sidecar,
        wabbajack_fomod_plus_states,
    )
    from .wabbajack_external import manager_folders
    from .wabbajack_fomod import list_confirms_choice, recover_choices

    document = read_wabbajack_modlist_document(list_file)
    directives = [item for item in document.get("Directives") or [] if isinstance(item, dict)]
    profiles, records, diagnostics = _wabbajack_inline_profile_and_mod_metadata(list_file, directives, logger)
    states = wabbajack_fomod_plus_states(list_file, records, diagnostics, logger)
    embedded = {str(item["modFolder"]).casefold(): item for item in records}
    options = next((value for value in args if isinstance(value, dict)), {})

    files: dict[str, list[dict[str, Any]]] = defaultdict(list)
    names: dict[str, str] = {}
    for item in directives:
        folder = _mod_folder(item)
        if folder and not _is_meta(item):
            names.setdefault(folder.casefold(), folder)
            files[folder.casefold()].append(item)
    members = set(names)
    if profile:
        snapshot = _wabbajack_parse_profile_snapshot(
            profile, profiles.get(profile) or {}, str(document.get("GameType") or ""))
        if snapshot["modListState"] == "known":
            members &= {
                entry["name"].casefold() for entry in snapshot["modEntries"]
                if entry["enabled"] is not False or options.get("transfer_deactivated_mods")
            }

    archives = {item["hash"]: item for item in required_archives(list_file)}
    used = {_archive_hash(item) for key in members for item in files[key]} & set(archives)
    needed = [archives[digest] for digest in archives if digest in used]
    _missing, reused = reuse_local_archives(
        needed, downloads_root, archive_folders, logger, verify_existing=verify, copy=not preview,
        progress=progress, check_cancelled=check_cancelled)

    recover_choices(
        list_file, {key: (
            names[key], files[key],
            [archives[value] for value in dict.fromkeys(_archive_hash(item) for item in files[key]) if value in archives],
        ) for key in sorted(members) if states.get(key) != "known"},
        lambda path: _has_module_config(_archive_members(path, logger) or ()), logger, progress, check_cancelled)
    recovered = {
        str(item["modFolder"]).casefold(): item for item in load_wabbajack_fomod_sidecar(list_file, logger)["mods"]
        if str((embedded.get(str(item["modFolder"]).casefold()) or {}).get("state")) != "known"}
    states.update(dict.fromkeys(recovered, "known"))

    plan = WabbajackPlan(
        missing=[], downloads_root=str(downloads_root), reused=reused, links=dict(links or {}), profile=profile,
        include_files=include_files, list_file=str(list_file))
    remote = fetch_archive_contents(
        [file for item in needed if not item.get("path") and (file := nexus_file(item["link"]))], logger,
        progress=None if progress is None else lambda done, total: progress(done, total, "Nexus Mods"),
        check_cancelled=check_cancelled)
    # A native Collection has its own member matching, so it keeps installed mods.
    separate = (include_files and target != "vortex_collection"
                and bool(options.get("mvtb_fomod_version_matching", True)))
    matches = _match_target(list_file, profile, target, args, logger) if target else {}
    mods_root = manager_folders(target, args, logger)[0] if target == "mo2" else None
    for key in sorted(members):
        check_cancelled()
        hashes = dict.fromkeys(_archive_hash(item) for item in files[key])
        mod = ModPlan(names[key], [archives[value] for value in hashes if value in archives], files[key])
        # Files without a download, e.g. from the game, cannot come from one archive.
        mod.changed = any(value and value not in archives for value in hashes)
        changed = mod.changed
        _judge_mod(mod, states.get(key, ""), remote, logger)
        mod.recovered = key in recovered
        if mod.fomod == FOMOD_COMPLETE and not mod.recovered and key in embedded:
            mod.confirmed = list_confirms_choice(files[key], mod.archives, embedded[key]["fomod"], logger)
        mod.selections = ((recovered.get(key) or embedded.get(key) or {}).get("fomod") or {}).get("selections") or []
        if mod.recovered and not recovered[key].get("givesListFiles"):
            changed = True  # the author changed files after the installation
        mod.changed = mod.changed or changed
        match = matches.get(key)
        if not match and mods_root is not None:
            match = _same_folder(mods_root, names[key], files[key], check_cancelled)
        if match:
            _take_match(mod, match, separate, check_cancelled)
        plan.mods.append(mod)
    wanted = {item["hash"] for mod in plan.mods if not mod.supplied for item in mod.archives}
    plan.missing = manual_archives(
        [item for item in needed if not item.get("path") and item["hash"] in wanted], plan.links)
    states_found = Counter(mod.fomod_state for mod in plan.mods)
    counts = {state: states_found[state] for state in FOMOD_STATES}
    logger.info(
        "Wabbajack list checked: profile=%s mods=%d fomod=%s archive_possible=%d changed_by_wabbajack=%d "
        "fomod_recovered=%d matched_in_target=%d separate_variants=%s supplied_by_target=%d missing_downloads=%d",
        profile or "-", len(plan.mods), counts, sum(mod.archive_possible for mod in plan.mods),
        sum(mod.changed for mod in plan.mods), sum(mod.recovered for mod in plan.mods), sum(bool(mod.target) for mod in plan.mods),
        [mod.folder for mod in plan.mods if mod.target and not mod.reusable],
        sum(mod.supplied for mod in plan.mods), len(plan.missing),
    )
    return plan


def _payloads(items: list[dict[str, Any]]) -> set[str]:
    return {str(item[key]) for item in items for key in ("SourceDataID", "PatchID") if item.get(key)}


def _write_list(source: Path, output: Path, member: str, document: dict[str, Any], unused: set[str],
                replaced: dict[str, bytes] | None = None) -> None:
    """Copy a list file with another description, without unused and with ``replaced`` contents."""
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as reduced:
        for info in original.infolist():
            if info.filename == member:
                reduced.writestr(info.filename, json.dumps(document, ensure_ascii=False))
            elif replaced and info.filename in replaced:
                reduced.writestr(info.filename, replaced[info.filename])
            elif info.filename not in unused and not info.is_dir():
                with original.open(info) as reader, reduced.open(info.filename, "w", force_zip64=True) as writer:
                    shutil.copyfileobj(reader, writer, 1024 * 1024)


def _needed_directives(
    document: dict[str, Any], plan: WabbajackPlan,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split the files of the list into those the plan needs and the rest."""
    directives = [item for item in document.get("Directives") or [] if isinstance(item, dict)]
    if any(_kind(item) == "mergedpatch" for item in directives):
        return directives, []  # merged plugins read files of other mods
    wanted = {mod.folder.casefold() for mod in plan.mods if not mod.supplied}

    def is_wanted(item: dict[str, Any]) -> bool:
        folder = _mod_folder(item)
        if folder:
            return _is_meta(item) or folder.casefold() in wanted
        return not _archive_hash(item) and _kind(item) != "createbsa"

    bsa_ids = {str(item.get("TempID")) for item in directives if _kind(item) == "createbsa" and is_wanted(item)}
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for item in directives:
        parts = _parts(item.get("To"))
        if parts and parts[0].casefold() == _TEMP_BSA:
            keep = len(parts) > 1 and parts[1] in bsa_ids
        else:
            keep = is_wanted(item)
        (kept if keep else dropped).append(item)
    return kept, dropped


def installation_complete(install: Path, list_file: Path, plan: WabbajackPlan) -> bool:
    """True if Wabbajack has finished an installation with everything the plan needs."""
    if not (install / "mods").is_dir() or not (install / "profiles").is_dir():
        return False
    if (install / _TEMP_BSA).exists():
        return False  # Wabbajack removes this folder after the last archive is built
    kept, _dropped = _needed_directives(read_wabbajack_modlist_document(list_file), plan)
    for item in kept:
        parts = _parts(item.get("To"))
        if len(parts) < 2 or parts[0].casefold() not in {"mods", "profiles"} or ".." in parts:
            continue
        try:
            size = install.joinpath(*parts).stat().st_size
        except OSError:
            return False
        # Wabbajack rewrites some files, so only unchanged copies have a known size.
        if _kind(item) == "fromarchive" and size != item.get("Size"):
            return False
        # The mod order tells whether this is the installation of another list.
        if parts[0].casefold() == "profiles" and parts[-1].casefold() == "modlist.txt" and item.get("SourceDataID"):
            with zipfile.ZipFile(list_file) as archive:
                if archive.read(str(item["SourceDataID"])) != install.joinpath(*parts).read_bytes():
                    return False
    return True


def write_reduced_list(source: Path, output: Path, plan: WabbajackPlan, logger: logging.Logger) -> Path:
    """Write a copy of the list with only the mods that have to be installed.

    The original file stays unchanged. Returns ``source`` if nothing can be left out.
    """
    document = read_wabbajack_modlist_document(source)
    member = str(document.pop("_mvtbEmbeddedMember", "modlist"))
    directives = document.get("Directives")
    archives = document.get("Archives")
    if not isinstance(directives, list) or not isinstance(archives, list):
        return source
    kept, dropped = _needed_directives(document, plan)
    hashes = {_archive_hash(item) for item in kept}
    kept_archives = [item for item in archives if item.get("Hash") in hashes]
    if not dropped:
        return source

    document["Directives"], document["Archives"] = kept, kept_archives
    _write_list(source, output, member, document, _payloads(dropped) - _payloads(kept))
    logger.info(
        "Wabbajack list reduced to the needed mods: files=%d of %d archives=%d of %d",
        len(kept), len(directives), len(kept_archives), len(archives),
    )
    return output


def add_supplied_mods(plan: WabbajackPlan, mods_root: Path, logger: logging.Logger) -> None:
    """Copy the installed files of skipped mods into the temporary installation.

    The import keeps the installed mod; it only reads these files, for example
    to find file conflicts between the mods.
    """
    for mod in plan.mods:
        if mod.supplied and mod.target_folder is not None:
            own = mods_root / mod.folder
            if own.is_dir() and any(item.name.casefold() != "meta.ini" for item in own.iterdir()):
                continue  # Wabbajack installed it before it was found in the target
            shutil.copytree(
                mod.target_folder, mods_root / mod.folder, dirs_exist_ok=True,
                ignore=lambda _folder, names: [name for name in names if name.casefold() == "meta.ini"])
            logger.info("Used the installed files instead of a download: %s identical=%s", mod.folder, mod.identical)


def _source_folder(item: dict[str, Any]) -> str:
    return str(((item.get("extensions") or {}).get("mo2") or {}).get("sourceFolderName") or "").casefold()


def target_choices(plan: WabbajackPlan, manifest: dict[str, Any]) -> dict[str, str | None]:
    """Return what the check decided and the import cannot find out by itself.

    The value is the installed mod to use, or None for a separate variant.
    """
    mods = {mod.folder.casefold(): mod for mod in plan.mods}
    result: dict[str, str | None] = {}
    for item in manifest.get("mods", []):
        mod = mods.get(_source_folder(item)) if isinstance(item, dict) and item.get("id") else None
        if mod is None:
            continue
        if mod.unproven:
            result[str(item["id"])] = None
        elif mod.same_choice is None and mod.identical and mod.target_key:
            result[str(item["id"])] = mod.target_key
    return result


def list_archives(plan: WabbajackPlan, manifest: dict[str, Any]) -> dict[str, Path]:
    """Return the archive file of every mod that MMT installs, by its name in the profile."""
    mods = {mod.folder.casefold(): mod for mod in plan.mods if not mod.supplied}
    result: dict[str, Path] = {}
    for item in manifest.get("mods", []):
        mod = mods.get(_source_folder(item)) if isinstance(item, dict) else None
        name = _parts((item.get("archive") or {}).get("fileName"))[-1:] if mod else []
        paths = [archive for archive in mod.archives if archive.get("path")] if name else []
        same = [archive for archive in paths if archive["name"].casefold() == name[0].casefold()]
        if same or (len(paths) == 1 and len(mod.archives) == 1):
            result[name[0]] = Path((same or paths)[0]["path"])
    return result
