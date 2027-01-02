"""Delete archives of mods that are not installed in any instance that uses the same download folder.

MO2 and Vortex instances can share one download folder. An archive that looks
unused in the selected instance can belong to a mod of another one, so every
instance with this folder is checked. Only the files in the folder and the
records of the selected instance are changed; the other instances are only read.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from . import cleanup
from .mo2_instance import discover_mo2_instances, mo2_instance_paths, remember_mo2_instance

MODE = "not_installed"
_ARCHIVE_SUFFIXES = {".7z", ".zip", ".zipx", ".rar"}


@dataclass
class _Archive:
    """One archive file in the download folder and everything known about its origin."""
    path: Path
    mod_ids: set[str] = field(default_factory=set)
    file_ids: set[str] = field(default_factory=set)
    hashes: set[str] = field(default_factory=set)
    used_by: list[str] = field(default_factory=list)
    kept_because: str = ""


@dataclass
class _Mod:
    """One installed mod, with the links to its archive that its manager stores."""
    name: str
    link: Path | None = None
    names: set[str] = field(default_factory=set)
    mod_id: str = ""
    file_id: str = ""
    md5: str = ""


@dataclass
class _Instance:
    manager: str
    root: Path
    folders: list[Path]
    mods: list[_Mod] = field(default_factory=list)
    rows: list[tuple[str, dict[str, Any], Path | None]] = field(default_factory=list)
    used_rows: set[str] = field(default_factory=set)

    @property
    def label(self) -> str:
        return f"{self.manager}: {self.root}"


def _dict(value: Any, *keys: str) -> dict[str, Any]:
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, dict) else {}


def _number(*values: Any) -> str:
    """Return the first value that is a real Nexus ID; 0 and -1 mean unknown."""
    return next((str(int(text)) for text in (str(value or "").strip() for value in values)
                 if text.isdecimal() and int(text)), "")


def _stem(name: Any) -> str:
    """Return a file name for comparing; some records leave the archive suffix out."""
    text = Path(str(name or "").strip().replace("\\", "/")).name.casefold()
    return text[:-len(Path(text).suffix)] if Path(text).suffix in _ARCHIVE_SUFFIXES else text


def _same_folder(left: Path, right: Path) -> bool:
    if cleanup._cleanup_path_key(left.resolve(strict=False)) == cleanup._cleanup_path_key(right.resolve(strict=False)):
        return True
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


# Instances that MMT cannot find by itself -------------------------------------------------

def _vortex_hints_path() -> Path | None:
    appdata = os.environ.get("APPDATA")
    return Path(appdata) / "MO2VortexTransferBridge" / "vortex_instance_hints.json" if appdata else None


def _vortex_hints() -> list[Path]:
    path = _vortex_hints_path()
    try:
        values = json.loads(path.read_text(encoding="utf-8-sig"))["instances"] if path else []
        return [Path(value) for value in values if isinstance(value, str) and value.strip()]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def remember_instance(folder: str | Path) -> tuple[str, Path]:
    """Keep an MO2 or Vortex instance that was selected by hand, so that later runs check it as well."""
    for wanted in ("Vortex", "MO2"):
        try:
            manager, root = cleanup.resolve_cleanup_source(wanted, folder)
        except (OSError, RuntimeError, ValueError):
            continue
        if manager == "Vortex" and (root / "state.v2").exists():
            path = _vortex_hints_path()
            if path is not None:
                known = [item for item in _vortex_hints() if not _same_folder(item, root)]
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_suffix(".json.tmp")
                temporary.write_text(
                    json.dumps({"instances": [str(root), *map(str, known)][:20]}, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
                os.replace(temporary, path)
            return manager, root
        if manager == "MO2" and mo2_instance_paths(root)["ini"] is not None:
            return manager, remember_mo2_instance(root)
    raise ValueError(f"No MO2 or Vortex instance was found in this folder: {folder}")


def _vortex_containers() -> list[Path]:
    """Return the ``Vortex Data`` folder beside the detected Vortex installation."""
    from .transfer_gui import vortex_instance_data_container
    try:
        return [vortex_instance_data_container()]
    except (OSError, RuntimeError, ValueError):
        return []


def discover_vortex_instances(selected: Iterable[Path] = ()) -> list[Path]:
    """Find every Vortex user-data folder with a database."""
    from .transfer_gui import default_vortex_user_data_root
    known = [*selected, default_vortex_user_data_root(), *_vortex_hints()]
    if os.environ.get("PROGRAMDATA"):  # Vortex' shared mode for all Windows users
        known.append(Path(os.environ["PROGRAMDATA"]) / "vortex")
    containers = [*_vortex_containers(), *(
        path.parent for path in known if re.fullmatch(r"Instance\d+", path.name, flags=re.IGNORECASE))]
    for container in containers:
        try:
            # MMT keeps the replaced data of a restored backup beside the instance.
            known.extend(sorted(path for path in container.iterdir()
                                if path.is_dir() and ".pre_restore_" not in path.name))
        except OSError:
            continue
    result: list[Path] = []
    for path in known:
        if (path / "state.v2").exists() and not any(_same_folder(path, item) for item in result):
            result.append(path.resolve())
    return result


# Reading the instances --------------------------------------------------------------------

def _read_mo2(root: Path, folder: Path) -> _Instance:
    paths = mo2_instance_paths(root)
    instance = _Instance("MO2", root, [Path(paths["downloads"])])
    if not _same_folder(instance.folders[0], folder):
        return instance
    mods = Path(paths["mods"])
    if not mods.is_dir():
        raise ValueError(f"its mods folder is missing: {mods}")
    for child in mods.iterdir():
        name = child.name.casefold()
        if not child.is_dir() or name == "overwrite" or name.endswith("_separator"):
            continue
        data = cleanup._mo2_mod_metadata(child)
        instance.mods.append(_Mod(
            child.name, names={_stem(data["archive"]), _stem(child.name)} - {""},
            mod_id=_number(data["mod_id"]), file_id=_number(data["file_id"])))
    return instance


def _read_vortex(root: Path, folder: Path, state: dict[str, Any]) -> _Instance:
    from .vortex_direct import _resolve_existing_vortex_download_file, _resolve_staging_folder
    downloads = cleanup._vortex_download_root(state, root, "")
    if downloads is None:
        return _Instance("Vortex", root, [])
    instance = _Instance("Vortex", root, [downloads])
    # Vortex keeps the archives of a game in <downloads>/<game>.
    if not (_same_folder(downloads, folder) or _same_folder(downloads, folder.parent)):
        return instance
    instance.folders.append(folder)

    files: dict[str, Path | None] = {}
    for archive_id, row in _dict(state, "persistent", "downloads", "files").items():
        if isinstance(row, dict):
            games = row.get("game") if isinstance(row.get("game"), list) else [row.get("game")]
            game = next((str(value) for value in games if value), folder.name)
            files[archive_id] = _resolve_existing_vortex_download_file(row, downloads, game)
            instance.rows.append((archive_id, row, files[archive_id]))

    for game, records in _dict(state, "persistent", "mods").items():
        if not isinstance(records, dict) or not records:
            continue
        try:
            staging = _resolve_staging_folder(state, root, game)
        except Exception:
            staging = None
        # Without the staging folder nothing proves that a mod is not installed: its archive is kept.
        readable = staging is not None and staging.is_dir()
        for key, record in records.items():
            if not isinstance(record, dict) or readable and not os.path.lexists(staging / key):
                continue
            attributes = _dict(record, "attributes")
            archive_id = str(record.get("archiveId") or "")
            if archive_id:
                instance.used_rows.add(archive_id)
            instance.mods.append(_Mod(
                str(attributes.get("customFileName") or attributes.get("modName") or attributes.get("name") or key)
                + ("" if readable else ", staging folder not found"),
                link=files.get(archive_id),
                # Vortex names the folder of a mod after its archive.
                names={_stem(attributes.get("fileName")), _stem(key)} - {""},
                mod_id=_number(attributes.get("modId")), file_id=_number(attributes.get("fileId")),
                md5=str(attributes.get("fileMD5") or "").casefold()))
    return instance


def _read_other_vortex(root: Path, folder: Path, log: logging.Logger) -> _Instance:
    """Read another instance from a private copy: opening its database would already change files there."""
    from .vortex_leveldb import copy_leveldb_snapshot, load_vortex_cleanup_state
    with tempfile.TemporaryDirectory(prefix="mmt-cleanup-") as temporary:
        copy_leveldb_snapshot(root / "state.v2", Path(temporary) / "state.v2")
        state = load_vortex_cleanup_state(temporary, log)
    return _read_vortex(root, folder, state)


def _instances(manager: str, root: Path, folder: Path, state: dict[str, Any] | None, log: logging.Logger) -> list[_Instance]:
    """Return the selected instance first, then all others. An unreadable one stops the preview."""
    found: list[_Instance] = [_read_mo2(root, folder) if state is None else _read_vortex(root, folder, state)]
    others = [*(("MO2", path) for path in discover_mo2_instances()),
              *(("Vortex", path) for path in discover_vortex_instances([root] if state is not None else []))]
    for kind, path in others:
        if kind == manager and _same_folder(path, root):
            continue
        try:
            found.append(_read_mo2(path, folder) if kind == "MO2" else _read_other_vortex(path, folder, log))
        except Exception as exc:
            raise RuntimeError(
                f"The instance {kind}: {path} could not be read, so MMT cannot tell whether it still uses an archive "
                f"({exc}). Close MO2 and Vortex and try again. Nothing was deleted."
            ) from exc
    return found


# Comparing archives and mods --------------------------------------------------------------

def _meta_values(archive: Path) -> dict[str, str]:
    """Read the ``.meta`` file that MO2 keeps beside an archive."""
    try:
        lines = archive.with_name(archive.name + ".meta").read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return {}
    pairs = (line.split("=", 1) for line in lines if "=" in line)
    return {key.strip().casefold(): value.strip().strip('"') for key, value in pairs}


def _list_archives(folder: Path) -> tuple[dict[str, _Archive], list[str]]:
    """List the archives directly in the folder; its subfolders belong to other games."""
    archives: dict[str, _Archive] = {}
    warnings: list[str] = []
    for path in sorted(folder.iterdir(), key=lambda item: item.name.casefold()):
        if path.suffix.casefold() not in _ARCHIVE_SUFFIXES or path.is_dir():
            continue
        if not cleanup._safe_regular_file(path):
            warnings.append(f"Skipped a link in the download folder: {path}")
            continue
        archive = archives[cleanup._cleanup_path_key(path.resolve())] = _Archive(path.resolve())
        meta = _meta_values(path)
        archive.mod_ids = {_number(meta.get("modid"))} - {""}
        archive.file_ids = {_number(meta.get("fileid"))} - {""}
    return archives, warnings


def _mark_used(archives: dict[str, _Archive], instances: list[_Instance], game_id: str) -> None:
    """Protect every archive that an installed mod of these instances came from."""
    from .vortex_direct import _canonical_game_id
    for instance in instances:
        for _archive_id, row, path in instance.rows:
            archive = archives.get(cleanup._cleanup_path_key(path.resolve())) if path is not None else None
            if archive is None:
                continue
            info = _dict(row, "modInfo")
            meta, ids = _dict(info, "meta"), _dict(info, "nexus", "ids")
            details = _dict(meta, "details")
            archive.mod_ids |= {_number(ids.get("modId"), details.get("modId"), info.get("modId"))} - {""}
            archive.file_ids |= {_number(ids.get("fileId"), details.get("fileId"), info.get("fileId"))} - {""}
            archive.hashes |= {str(row.get("fileMD5") or "").casefold()} - {""}
            games = row.get("game") if isinstance(row.get("game"), list) else [row.get("game")]
            games = [game for game in games if game]
            if row.get("state") not in (None, "", "finished"):
                archive.kept_because = f"this download is not finished in {instance.label}"
            elif games and _canonical_game_id(game_id) not in {_canonical_game_id(game) for game in games}:
                archive.kept_because = "the download belongs to another game: " + ", ".join(map(str, games))

    by_name: dict[str, list[_Archive]] = {}
    for archive in archives.values():
        by_name.setdefault(_stem(archive.path.name), []).append(archive)
        if not archive.mod_ids:
            # Nexus names files <name>-<mod ID>-<version>-<time>.
            parts = archive.path.stem.split("-")
            if len(parts) > 2 and re.fullmatch(r"\d{9,11}", parts[-1]):
                archive.mod_ids = {_number(part) for part in parts[1:-1]} - {""}

    for instance in instances:
        for mod in instance.mods:
            note = f"{mod.name} ({instance.label})"
            linked = archives.get(cleanup._cleanup_path_key(mod.link.resolve())) if mod.link is not None else None
            # A link into the folder of another game does not rule out a copy of this archive here.
            used = [linked] if linked is not None else [
                archive for name in mod.names for archive in by_name.get(name, [])]
            used = used or [archive for archive in archives.values() if (
                mod.file_id and mod.mod_id in archive.mod_ids and mod.file_id in archive.file_ids
                or mod.md5 and mod.md5 in archive.hashes)]
            for archive in used:
                archive.used_by.append(note)
            if used or mod.link is not None:
                continue
            # The manager knows the mod page, but not which of its files was installed.
            # Older transfers left the number of the page only in the folder name.
            pages = {mod.mod_id} if mod.mod_id else {
                _number(part) for name in mod.names for part in re.split(r"[-_ ]", name)} - {""}
            for archive in archives.values():
                if pages & archive.mod_ids and not (mod.mod_id and mod.file_id and archive.file_ids):
                    archive.kept_because = archive.kept_because or f"may be the archive of {note}"


def _row(key: str, name: str, status: str, path: str = "", profiles: Iterable[str] = ()) -> dict[str, Any]:
    return {"key": key, "name": name, "version": "", "archive": name, "profiles": list(profiles),
            "installed": False, "status": status, "path": path}


def build_not_installed_plan(manager: str, root: Path, game_id: str | None) -> dict[str, Any]:
    """Plan the removal of everything that belongs to mods which are not installed. Read-only."""
    log = logging.getLogger("mvtb.cleanup")
    state: dict[str, Any] | None = None
    if manager.casefold() == "mo2":
        plan = cleanup._mo2_plan(root, MODE)
        root = Path(plan["root"])
        folder = Path(mo2_instance_paths(root)["downloads"])
        if not folder.is_dir():
            raise ValueError(f"The download folder of this MO2 instance does not exist: {folder}. Nothing was deleted.")
        plan["download_root"] = str(folder.resolve())
    else:
        from .vortex_leveldb import load_vortex_cleanup_state
        plan = cleanup._vortex_plan(root, str(game_id), MODE)
        root = Path(plan["root"])
        state = load_vortex_cleanup_state(root, log)
        if not plan["download_root"] or not Path(plan["download_root"]).is_dir():
            raise ValueError("The download folder of this Vortex instance does not exist. Nothing was deleted.")
        if (plan["delete"] or plan["keep"]) and not (
                plan["staging_root"] and Path(plan["staging_root"]).is_dir()):
            # Every mod would look as if it were not installed.
            raise ValueError(
                f"The staging folder of this Vortex instance does not exist: {plan['staging_root']}. Nothing was deleted.")
        folder = Path(plan["download_root"]) / plan["game_id"]

    archives, warnings = _list_archives(folder) if folder.is_dir() else ({}, [])
    found = _instances(plan["manager"], root, folder, state, log)
    sharing = [item for item in found if any(_same_folder(path, folder) for path in item.folders)] or found[:1]
    _mark_used(archives, sharing, plan["game_id"])

    delete_rows: list[dict[str, Any]] = []
    keep_rows: list[dict[str, Any]] = []
    unused: set[str] = set()
    for key, archive in archives.items():
        name, path = archive.path.name, str(archive.path)
        if archive.used_by or archive.kept_because:
            reason = "installed: " + ", ".join(sorted(set(archive.used_by))) if archive.used_by else archive.kept_because
            keep_rows.append(_row(path, name, reason, path))
            continue
        unused.add(key)
        delete_rows.append(_row(path, name, "not installed in any instance with this download folder", path))
        plan["paths_to_trash"].append(path)
        meta = archive.path.with_name(name + ".meta")
        if cleanup._safe_regular_file(meta):
            plan["paths_to_trash"].append(str(meta))

    records: dict[str, dict[str, str]] = {}
    if state is not None:
        from .vortex_direct import _canonical_game_id
        selected = found[0]
        for archive_id, row, path in selected.rows:
            games = row.get("game") if isinstance(row.get("game"), list) else [row.get("game")]
            if (archive_id in selected.used_rows or not row.get("localPath")
                    or row.get("state") not in (None, "", "finished")
                    or _canonical_game_id(plan["game_id"]) not in {_canonical_game_id(game) for game in games if game}):
                continue
            if path is not None and cleanup._cleanup_path_key(path.resolve()) not in unused:
                continue
            records[archive_id] = {
                "prefix": f"persistent###downloads###files###{archive_id}",
                "path": str(path.resolve()) if path is not None else ""}
            if path is None:
                delete_rows.append(_row(
                    archive_id, _stem(row["localPath"]), "entry in the Vortex download list; its file no longer exists"))

    plan.update({
        "mode": MODE, "game_data_delete": delete_rows, "game_data_keep": keep_rows,
        "not_installed_archives": len(unused), "vortex_archive_cleanup": records,
        "vortex_delete_prefixes": sorted({*plan["vortex_delete_prefixes"], *(item["prefix"] for item in records.values())}),
        "vortex_deleted_download_ids": sorted(records),
        "checked_instances": [item.label for item in sharing],
        "other_instances": [item.label for item in found if item not in sharing],
        "warnings": [*plan["warnings"], *warnings],
    })
    log.info(
        "Not installed mods: folder=%s archives=%d unused=%d records=%d stale_entries=%d checked=%s other_download_folder=%s",
        folder, len(archives), len(unused), len(records), len(plan["delete"]),
        plan["checked_instances"], plan["other_instances"])
    return plan


def confirmed_records(plan: dict[str, Any], confirmed: set[str]) -> list[str]:
    """Return the download records whose archive is really gone after an interrupted run."""
    return [archive_id for archive_id, item in plan.get("vortex_archive_cleanup", {}).items()
            if not item["path"] or cleanup._cleanup_path_key(item["path"]) in confirmed]
