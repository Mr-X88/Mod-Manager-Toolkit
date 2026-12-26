"""Bidirectional profile-transfer workflows with guarded, file-based manager adapters.

MO2 profiles are written directly as native profile files (no MO2 plugin).
Vortex targets receive a verified import handoff pack; this module deliberately
never edits Vortex's live state.v2 LevelDB database.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import configparser
import csv
from copy import deepcopy
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .bundle import create_bundle, inspect_bundle, read_bundle_contents
from .selection import (apply_manifest_selection, include_profile_member,
                        mod_status_selected,
                        normalize_selection, source_manifest_is_trusted_active_only)
from .profile_data import (write_profile_payload_to_mo2,
                           profile_data_metadata, read_mo2_priority_snapshot, _build_mo2_priority_snapshot,
                           _persist_mo2_priority_snapshot, MO2_PRIORITY_MEMBER,
                           _parse_bethesda_plugins_text, _vortex_plugins_txt_format)
from .mod_order import build_source_to_target_mapping, vortex_rules_to_mo2_order
from .companion import (
    _find_mo2_target_by_matching_rows,
    _mo2_fomod_from_ini,
    _read_ini,
    _patch_ini_sections,
    with_general_header,
    _slug,
    _get,
    _metadata_section,
    apply_to_mo2,
    export_mo2,
)
from .mod_matching import (
    ModMatchingContext, strip_mod_name_version_suffix,
    strip_mod_name_version_suffix_fields,
)
from .game_identity import normalize_game_domain
from .versioning import versions_equivalent
from .archive_preflight import installs_from_archive
from .fomod_matching import MATCH as FOMOD_MATCH, MISMATCH as FOMOD_MISMATCH, UNKNOWN as FOMOD_UNKNOWN, choose_equal_variant, compare_fomod_selections, fomod_signature, normalize_fomod_for_comparison, preserve_raw_fomod
from .mo2_archive_installer import (
    find_mo2_download_archive, find_archives_for_records,
    deploy_mo2_archive_installer, write_mo2_archive_queue,
)
from .version import APP_VERSION
from .mo2_instance import (
    resolve_mo2_instance, mo2_instance_paths, discover_mo2_instances,
    detect_mo2_instance, discover_mo2_executable,
)
from .worker_runtime import OperationCancelled
from .mod_file_copy import copy_mod_file_inventory, is_mo2_metadata_file
from .privacy import sanitize_diagnostic_value
from .logging_setup import mod_issue_group_extra
from .mod_tools import register_mo2_tools_after_transfer
from .root_injector import (
    copy_vortex_mod_to_mo2_root_builder,
    install_vortex_root_mod_direct,
    convert_existing_mo2_folder_to_root_builder,
    is_root_mod,
    source_folder_for_record,
    create_vortex_engine_injector_archive,
    annotate_manifest_for_root_mods,
)


_BETHESDA_PLUGIN_GAME_DOMAINS = {
    "skyrim", "skyrimspecialedition", "oblivion",
    "fallout3", "falloutnv", "newvegas", "fallout4", "starfield",
    "enderal", "enderalspecialedition",
}


VORTEX_PROFILE_ACTIVATION_GUIDE_DE = """ANLEITUNG: MO2-PROFIL IN VORTEX EINRICHTEN UND AKTIVIEREN
=========================================================

WICHTIG
Dieses Übergabepaket installiert keine Mods selbst und verändert nicht die
interne Vortex-Datenbank. Die Mod-Archive werden von dir in Vortex installiert.
Das Zielprofil muss anschließend in Vortex erstellt bzw. aktiviert werden.

1. RICHTIGES SPIEL IN VORTEX AUSWÄHLEN
   Öffne Vortex und stelle sicher, dass das Spiel, für das du das MO2-Profil
   exportiert hast, in Vortex verwaltet wird.

2. PROFILVERWALTUNG AKTIVIEREN
   Falls links kein Bereich "Profiles" / "Profile" angezeigt wird, öffne
   Settings / Einstellungen und aktiviere "Enable Profile Management".
   Je nach Vortex-Version liegt die Option unter "Interface" oder "Advanced".

3. ZIELPROFIL ERSTELLEN UND AKTIVIEREN
   Öffne "Profiles". Erstelle mit "Add Profile" / "Add <Spiel> Profile"
   ein neues Profil. Verwende den im Transfer angegebenen Zielprofilnamen.
   Speichere das Profil und klicke bei dessen Profilkarte auf "Enable", falls
   es nicht bereits als aktives Profil markiert ist. Prüfe vor der Installation,
   dass wirklich dieses Zielprofil aktiv ist.

4. MOD-ARCHIVE AUS DIESEM PAKET INSTALLIEREN
   Öffne in Vortex den Bereich "Mods". Installiere die Dateien aus dem Ordner
   "archives" dieses Übergabeverzeichnisses. Nutze dafür "Install From File"
   (falls in deiner Vortex-Version verfügbar) oder ziehe die Archivdateien in
   den Bereich "Drop File(s)". Installiere die Archive möglichst, während das
   neue Zielprofil aktiv ist.

   Wenn Vortex einen FOMOD-/Installer-Dialog anzeigt, kontrolliere jede Auswahl.
   Die gespeicherten Installer-Auswahlen im profile.json sind Referenzdaten;
   das Tool kann diese Auswahl nicht automatisch im Vortex-Installer abspielen.

5. FEHLENDE ARCHIVE NACHTRÄGLICH BESCHAFFEN
   Öffne transfer_report.json und kontrolliere "missingArchives" sowie
   "archiveCountCopied" / "archiveCountExpected". Fehlende Archive wurden
   nicht installiert. Lade sie aus der ursprünglichen Quelle erneut herunter
   oder verwende die vorhandenen Archive aus deinem MO2-Downloadordner und
   installiere sie ebenfalls über Vortex.

6. MODS IM ZIELPROFIL AKTIVIEREN
   Wechsle zurück zu "Mods". Kontrolliere die Status-Spalte und aktiviere
   die Mods, die im exportierten MO2-Profil aktiv sein sollen. Installierte
   Mods sind nicht automatisch in jedem Profil aktiviert. Prüfe insbesondere
   Mods, die während der Installation deaktiviert geblieben sind.

7. MODS DEPLOYEN
   Klicke auf "Deploy Mods" / "Mods bereitstellen", sofern Vortex dies
   anbietet oder nach der Installation anfordert. Warte, bis der Vorgang ohne
   Fehler abgeschlossen ist.

8. PLUGINS UND KONFLIKTE PRÜFEN
   Öffne "Plugins" und lasse Vortex seine native Plugin-Sortierung ausführen
   und kontrolliere Warnungen, fehlende Masters sowie Konfliktregeln. Die im
   Paket enthaltenen Profil-/Plugin-Daten sind Transfer-Referenzen; Vortex muss
   die endgültige Plugin-Reihenfolge selbst anwenden bzw. neu sortieren.

9. PROFIL TESTEN
   Prüfe erneut, dass das gewünschte Profil aktiv ist. Starte das Spiel über
   Vortex und teste, ob die Mod-Auswahl korrekt geladen wird. Bewahre dein
   ursprüngliches MO2-Profil als Rückfallmöglichkeit auf.

WEITERE DATEIEN IN DIESEM PAKET
- profile.mvtb: geprüftes, vollständiges Transferpaket einschließlich der ausgewählten profilbezogenen plugins.txt/loadorder.txt-Dateien.
- profile.json: lesbare Metadaten und Profilreferenz.
- transfer_report.json: kopierte und fehlende Archive sowie Transferstatus.

Die Profileinrichtung und Aktivierung erfolgen absichtlich in Vortex. Das
Transfer-Tool schreibt nicht direkt in Vortex' state.v2-Datenbank.
""".strip() + "\n"


def _enabled_mo2_mods_by_profile(profiles_dir: Path) -> dict[str, set[str]]:
    """Return the names of the enabled mods of every profile."""
    result: dict[str, set[str]] = {}
    for modlist in profiles_dir.glob("*/modlist.txt"):
        try:
            lines = modlist.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            continue
        result[modlist.parent.name] = {line.strip()[1:] for line in lines if line.startswith("+")}
    return result


def inspect_mo2_instance(path: str | Path, logger: logging.Logger | None = None) -> dict[str, Any]:
    root = resolve_mo2_instance(path)
    configured_paths = mo2_instance_paths(root)
    mods_dir = Path(configured_paths["mods"])
    profiles_dir = Path(configured_paths["profiles"])
    if not mods_dir.is_dir() or not profiles_dir.is_dir():
        raise FileNotFoundError(
            f"The selected MO2 instance has missing configured data folders: Mods={mods_dir}; Profiles={profiles_dir}"
        )
    # scandir avoids constructing and stat'ing a Path object for every entry.
    # Do not follow symlinks: MO2's actual mod/profile directories are local folders.
    with os.scandir(mods_dir) as entries:
        mod_folders = [entry.name for entry in entries
                       if entry.is_dir(follow_symlinks=False)
                       and entry.name.casefold() != "overwrite"
                       and not entry.name.casefold().endswith("_separator")]
    with os.scandir(profiles_dir) as entries:
        profile_names = sorted((entry.name for entry in entries
                                if entry.is_dir(follow_symlinks=False) and not entry.name.startswith("_")),
                               key=str.casefold)
    profiles: list[dict[str, Any]] = []
    for profile_name in profile_names:
        folder = profiles_dir / profile_name
        modlist = folder / "modlist.txt"
        active = 0
        known = 0
        entries = 0
        separators = 0
        foreign = 0
        if modlist.is_file():
            for line in modlist.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                item = line.strip()
                if not item or item.startswith("#") or len(item) < 2:
                    continue
                marker = item[0]
                if marker == "*":
                    # MO2 '*' entries are foreign/externally managed mods
                    # such as DLC and Creation Club, not separators.
                    foreign += 1
                    continue
                if marker in "+-":
                    name = item[1:].strip()
                    if name.casefold().endswith("_separator"):
                        separators += 1
                        continue
                    entries += 1
                    known += 1
                    if marker == "+":
                        active += 1
        profiles.append({
            "name": folder.name,
            "path": str(folder),
            "activeModCount": active,
            "statusKnownCount": known,
            "totalModCount": entries,
            "separatorCount": separators,
            "foreignEntryCount": foreign,
            "modlistExists": modlist.is_file(),
            "pluginCount": _line_count(folder / "loadorder.txt"),
        })
    game_domain = _read_mo2_game_domain(root)
    result = {
        "root": str(root),
        "iniPath": str(configured_paths["ini"]) if configured_paths.get("ini") else "",
        "baseDir": str(configured_paths["base"]),
        "modsDir": str(mods_dir),
        "profilesDir": str(profiles_dir),
        "downloadsDir": str(configured_paths["downloads"]),
        "modCount": len(mod_folders),
        "gameDomain": game_domain,
        "profiles": profiles,
    }
    if logger:
        logger.info("MO2 instance inspected: root=%s mods=%d profiles=%d game=%s",
                    root, len(mod_folders), len(profiles), game_domain)
        for profile in profiles:
            logger.info("MO2 profile: %s active=%d listed=%d plugins=%d",
                        profile["name"], profile["activeModCount"], profile["totalModCount"], profile["pluginCount"])
    return result


def _line_count(path: Path) -> int:
    if not path.is_file():
        return 0
    return sum(1 for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
               if line.strip() and not line.lstrip().startswith("#"))


def _read_mo2_game_domain(root: Path) -> str | None:
    try:
        configured = mo2_instance_paths(root)
        ini_path = configured.get("ini")
    except (OSError, ValueError):
        ini_path = None
    if not isinstance(ini_path, Path) or not ini_path.is_file():
        return None
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str.lower
    try:
        parser.read(ini_path, encoding="utf-8-sig")
        for section in parser.sections():
            for key in ("gamename", "game", "selectedgame"):
                value = parser.get(section, key, fallback="").strip()
                if value:
                    return value
    except (OSError, configparser.Error):
        return None
    return None


def _safe_profile_name(name: str) -> str:
    cleaned = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "_", name.strip()).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError("Destination profile name is empty or invalid")
    if len(cleaned) > 80:
        cleaned = cleaned[:80].rstrip(" .")
    return cleaned


def _path_has_symlink_component(path: Path) -> bool:
    """Return true when the path or one of its existing parents is a symlink."""
    candidate = Path(os.path.abspath(os.fspath(path)))
    for component in (candidate, *candidate.parents):
        try:
            if component.is_symlink():
                return True
        except OSError:
            return True
    return False


def _resolve_mo2_download_directory(instance_root: Path, logger: logging.Logger) -> Path:
    """Resolve the actual downloads directory from MO2's configured Paths tab."""
    root = resolve_mo2_instance(instance_root)
    configured = mo2_instance_paths(root)
    directory = Path(configured["downloads"])
    logger.info("Resolved MO2 configured downloads directory: instance=%s downloads=%s", root, directory)
    return Path(os.path.abspath(os.fspath(directory)))


def _hash_file_sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _same_file_content(left: Path, right: Path) -> bool:
    """Compare two local files safely without modifying either one."""
    try:
        if left.resolve() == right.resolve():
            return True
        if left.stat().st_size != right.stat().st_size:
            return False
        return _hash_file_sha256(left) == _hash_file_sha256(right)
    except OSError:
        return False


def _backup_mo2_archive_repair_file(
    instance_root: Path, source: Path, backup_stamp: str, logger: logging.Logger,
) -> str | None:
    """Keep a recoverable copy of metadata before modifying it."""
    if not source.is_file() or source.is_symlink() or _path_has_symlink_component(source):
        raise OSError(f"Refusing to back up metadata through a symlink or non-file path: {source}")
    if _path_has_symlink_component(instance_root / "backups"):
        raise OSError(f"Refusing to write repair backup through a symlink: {instance_root / 'backups'}")
    try:
        relative = source.resolve().relative_to(instance_root.resolve())
        relative_path = Path("instance") / relative
    except (OSError, ValueError):
        # Download folders are commonly outside the portable instance.
        relative_path = Path("downloads") / source.name
    destination = instance_root / "backups" / "MVTB_vortex_to_mo2_archive_repair" / backup_stamp / relative_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        destination = destination.with_name(f"{destination.stem}_{uuid.uuid4().hex[:8]}{destination.suffix}")
    shutil.copy2(source, destination)
    logger.debug("Backed up MO2 archive-link metadata before repair: %s -> %s", source, destination)
    return str(destination)


def _copy_file_cancellable(
    source: str | Path, destination: str | Path,
    *, cancel_check: Callable[[], None] | None = None, chunk_size: int = 1024 * 1024,
) -> Path:
    """Atomically copy one potentially large archive with cooperative cancellation."""
    source_path = Path(source)
    destination_path = Path(destination)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    if cancel_check:
        cancel_check()
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{destination_path.name}.mvtb-", suffix=".tmp", dir=str(destination_path.parent),
    )
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        with source_path.open("rb") as source_handle, temporary.open("wb") as target_handle:
            while True:
                if cancel_check:
                    cancel_check()
                chunk = source_handle.read(max(64 * 1024, int(chunk_size)))
                if not chunk:
                    break
                target_handle.write(chunk)
        shutil.copystat(source_path, temporary)
        if temporary.stat().st_size != source_path.stat().st_size:
            raise OSError(f"Copied archive size differs from source: {source_path} -> {temporary}")
        if cancel_check:
            cancel_check()
        os.replace(temporary, destination_path)
        return destination_path
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _copy_vortex_archive_to_mo2_downloads(
    source: Path, destination: Path, logger: logging.Logger,
) -> bool:
    """Copy an available Vortex archive without overwriting any target file."""
    if (not source.is_file() or source.is_symlink()
            or _path_has_symlink_component(source)):
        return False
    if _path_has_symlink_component(destination.parent):
        raise OSError(f"Refusing to write through a symlinked MO2 download path: {destination.parent}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or destination.is_symlink():
        return False
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.mvtb-", suffix=".tmp", dir=str(destination.parent),
    )
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        shutil.copy2(source, temporary)
        if temporary.stat().st_size != source.stat().st_size:
            raise OSError(
                f"Copied archive size differs from Vortex source: {source} -> {temporary}"
            )
        try:
            # A hard link is an atomic no-overwrite publication on the same
            # filesystem. The temporary file is in the destination directory.
            os.link(temporary, destination)
        except FileExistsError:
            return False
        except OSError:
            # Filesystems that do not support hard links fall back to an
            # exclusive create. This still refuses to replace an existing file.
            try:
                with temporary.open("rb") as source_handle, destination.open("xb") as target_handle:
                    shutil.copyfileobj(source_handle, target_handle, length=4 * 1024 * 1024)
                shutil.copystat(temporary, destination)
            except Exception:
                try:
                    destination.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        logger.info("Copied source Vortex archive into the MO2 download directory: %s -> %s", source, destination)
        return True
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not remove temporary archive copy %s", temporary, exc_info=True)


def _read_ini_boolean(ini: configparser.ConfigParser, section: str, key: str) -> bool:
    """Read an INI boolean while treating malformed values as needing repair."""
    try:
        return ini.getboolean(section, key, fallback=False)
    except (ValueError, configparser.Error):
        return False


def _repair_vortex_to_mo2_archive_state(
    matched: list[dict[str, Any]], mods_by_id: dict[str, dict[str, Any]],
    target_root: Path, source_archive_paths: dict[str, Path] | None,
    *, archive_selected: bool, logger: logging.Logger,
    source_archive_conflicts: set[str] | None = None,
) -> dict[str, Any]:
    """Verify/repair MO2 installationFile links and global download Installed flags.

    The operation is limited to source Vortex mods that received a unique MO2
    target match, or to the mods that MMT installed from a Wabbajack list. It
    never replaces an existing archive file. When the source archive is available
    and the target download is missing, it is copied into MO2's configured
    download directory before the MO2 metadata is updated.
    """
    result: dict[str, Any] = {
        "enabled": bool(archive_selected),
        "status": "skipped" if not archive_selected else "completed",
        "reason": "archive metadata was excluded by transfer selection" if not archive_selected else None,
        "downloadDirectory": None,
        "checkedMods": 0,
        "modsWithArchiveReference": 0,
        "noArchiveReference": 0,
        "linkedModsVerified": 0,
        "archiveContentVerifiedCount": 0,
        "filenameOnlyVerifiedCount": 0,
        "linksRepaired": 0,
        "archivesCopied": 0,
        "downloadSidecarsCreated": 0,
        "downloadSidecarsRepaired": 0,
        "alreadyInstalled": 0,
        "unresolved": [],
        "items": [],
        "backups": [],
    }
    if not archive_selected:
        logger.info("MO2 Vortex archive/status verification skipped because archive metadata was excluded")
        return result

    try:
        download_dir = _resolve_mo2_download_directory(target_root, logger)
        result["downloadDirectory"] = str(download_dir)
    except (OSError, ValueError) as exc:
        result["status"] = "completed_with_warnings"
        result["unresolved"].append({"reason": "download_directory_unavailable", "detail": str(exc)})
        logger.warning("Could not resolve MO2 download directory for Vortex -> MO2 archive verification: %s", exc)
        return result

    source_by_name: dict[str, list[Path]] = {}
    for raw_name, raw_path in (source_archive_paths or {}).items():
        try:
            path = Path(raw_path).expanduser()
            key = Path(str(raw_name).replace("\\", "/")).name.casefold()
            if not key:
                key = path.name.casefold()
            source_by_name.setdefault(key, []).append(path)
        except (TypeError, ValueError, OSError):
            continue

    backup_stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_set: set[str] = set()
    seen_targets: set[str] = set()
    for matched_item in matched:
        mod_ref = str(matched_item.get("modRef") or "")
        record = mods_by_id.get(mod_ref) if isinstance(mods_by_id.get(mod_ref), dict) else {}
        archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
        raw_filename = str(archive.get("fileName") or "").strip()
        basename = Path(raw_filename.replace("\\", "/")).name if raw_filename else ""
        source_name = str(record.get("name") or matched_item.get("sourceName") or mod_ref)
        target_name = str(matched_item.get("targetName") or "")
        item_result: dict[str, Any] = {
            "modRef": mod_ref, "sourceMod": source_name, "targetMod": target_name,
            "expectedArchive": basename or None,
        }
        result["checkedMods"] += 1

        if not basename or basename in {".", ".."}:
            item_result.update({"status": "no_archive_reference", "linkVerified": False,
                                "downloadStatus": "not_applicable"})
            result["noArchiveReference"] += 1
            result["items"].append(item_result)
            continue
        result["modsWithArchiveReference"] += 1
        if any(separator in basename for separator in ("/", "\\", ":")):
            item_result.update({"status": "unsafe_archive_filename", "linkVerified": False})
            result["items"].append(item_result)
            result["unresolved"].append(item_result)
            continue

        target_mods_root = Path(mo2_instance_paths(target_root)["mods"])
        target_mod_dir = target_mods_root / target_name
        try:
            if target_mod_dir.is_symlink() or _path_has_symlink_component(target_mod_dir):
                raise OSError(f"Target MO2 mod folder contains a symlink: {target_mod_dir}")
            target_mod_dir = target_mod_dir.resolve(strict=True)
            mods_root_resolved = target_mods_root.resolve(strict=True)
            if not target_mod_dir.is_relative_to(mods_root_resolved):
                raise OSError(f"Target MO2 mod folder resolves outside the mods directory: {target_mod_dir}")
        except (OSError, RuntimeError, ValueError) as exc:
            item_result.update({"status": "target_mod_folder_missing_or_unsafe", "linkVerified": False, "detail": str(exc)})
            result["items"].append(item_result)
            result["unresolved"].append(item_result)
            continue
        target_key = str(target_mod_dir).casefold()
        if target_key in seen_targets:
            item_result.update({"status": "duplicate_target_skipped", "linkVerified": False})
            result["items"].append(item_result)
            result["unresolved"].append(item_result)
            continue
        seen_targets.add(target_key)

        try:
            if _path_has_symlink_component(download_dir):
                raise OSError(f"MO2 download path contains a symlink: {download_dir}")
            if download_dir.exists() and not download_dir.is_dir():
                raise OSError(f"MO2 download path is not a directory: {download_dir}")
            archive_matches = []
            if download_dir.is_dir():
                archive_matches = sorted(
                    (path for path in download_dir.iterdir()
                     if path.name.casefold() == basename.casefold()
                     and path.is_file() and not path.is_symlink()),
                    key=lambda path: path.name.casefold(),
                )
            if len(archive_matches) > 1:
                item_result.update({"status": "ambiguous_archive_filename", "linkVerified": False})
                result["items"].append(item_result)
                result["unresolved"].append(item_result)
                logger.warning("Archive filename is ambiguous in MO2 download directory; no link/status changes were made: %s", basename)
                continue

            if basename.casefold() in {str(name).casefold() for name in (source_archive_conflicts or set())}:
                item_result.update({"status": "ambiguous_source_archive", "linkVerified": False,
                                    "detail": "Multiple Vortex local archives share this canonical filename."})
                result["items"].append(item_result)
                result["unresolved"].append(item_result)
                logger.warning("Multiple local Vortex archives share this canonical filename; refusing to choose: %s", basename)
                continue

            source_candidates = source_by_name.get(basename.casefold(), [])
            unique_sources: dict[str, Path] = {}
            for candidate in source_candidates:
                try:
                    if candidate.is_file() and not candidate.is_symlink():
                        unique_sources[str(candidate.resolve()).casefold()] = candidate.resolve()
                except (OSError, RuntimeError, ValueError):
                    continue
            if len(unique_sources) > 1:
                item_result.update({"status": "ambiguous_source_archive", "linkVerified": False})
                result["items"].append(item_result)
                result["unresolved"].append(item_result)
                logger.warning("Multiple local Vortex archives share the same filename; refusing to choose: %s", basename)
                continue
            source_archive = next(iter(unique_sources.values()), None)

            copied_now = False
            filename_collision_avoided = False
            if archive_matches and source_archive is not None:
                # A filename match can still point at an unrelated local file.
                # If Vortex supplied the actual archive, compare its bytes before
                # linking. Never replace an existing MO2 download.
                if not _same_file_content(archive_matches[0], source_archive):
                    digest = _hash_file_sha256(source_archive)[:10]
                    source_path = Path(basename)
                    candidate_name = f"{source_path.stem}.mvtb-{digest}{source_path.suffix}"
                    candidate_destination = download_dir / candidate_name
                    suffix_index = 2
                    while candidate_destination.exists() or candidate_destination.is_symlink():
                        if (candidate_destination.is_file() and not candidate_destination.is_symlink()
                                and _same_file_content(candidate_destination, source_archive)):
                            break
                        candidate_name = f"{source_path.stem}.mvtb-{digest}-{suffix_index}{source_path.suffix}"
                        candidate_destination = download_dir / candidate_name
                        suffix_index += 1
                    if not candidate_destination.exists():
                        try:
                            copied_now = _copy_vortex_archive_to_mo2_downloads(
                                source_archive, candidate_destination, logger,
                            )
                        except (OSError, PermissionError, shutil.Error) as exc:
                            item_result.update({"status": "archive_name_collision_copy_failed",
                                                "linkVerified": False, "detail": str(exc),
                                                "existingArchivePath": str(archive_matches[0])})
                            result["items"].append(item_result)
                            result["unresolved"].append(item_result)
                            continue
                    if candidate_destination.is_file() and not candidate_destination.is_symlink():
                        archive_matches = [candidate_destination]
                        filename_collision_avoided = True
                        if copied_now:
                            result["archivesCopied"] += 1
                        item_result["filenameCollisionAvoided"] = True
                        item_result["existingArchivePreserved"] = str(download_dir / basename)
                        logger.warning(
                            "Existing MO2 archive had the same name but different bytes; preserved it and linked a uniquely named Vortex copy: %s -> %s",
                            basename, candidate_name,
                        )
                    else:
                        item_result.update({"status": "archive_name_collision_unresolved",
                                            "linkVerified": False,
                                            "existingArchivePath": str(archive_matches[0])})
                        result["items"].append(item_result)
                        result["unresolved"].append(item_result)
                        continue

            if not archive_matches and source_archive is not None:
                destination_archive = download_dir / basename
                try:
                    copied_now = _copy_vortex_archive_to_mo2_downloads(
                        source_archive, destination_archive, logger,
                    )
                except (OSError, PermissionError, shutil.Error) as exc:
                    item_result.update({"status": "archive_copy_failed", "linkVerified": False,
                                        "detail": str(exc)})
                    result["items"].append(item_result)
                    result["unresolved"].append(item_result)
                    continue
                if copied_now:
                    result["archivesCopied"] += 1
                # Another process may have created the file between the initial
                # lookup and the atomic publication. Re-read the destination.
                if destination_archive.is_file() and not destination_archive.is_symlink():
                    archive_matches = [destination_archive]

            if not archive_matches and (download_dir / basename).is_symlink():
                item_result.update({"status": "unsafe_archive_symlink", "linkVerified": False})
                result["items"].append(item_result)
                result["unresolved"].append(item_result)
                logger.warning("MO2 download archive path is a symlink; refusing to follow or replace it: %s", download_dir / basename)
                continue

            if not archive_matches:
                # Do not leave a native installationFile pointer to a file that
                # MO2 cannot find in its configured download directory. The
                # original source filename remains preserved in Bridge Metadata.
                mod_meta_path = target_mod_dir / "meta.ini"
                if mod_meta_path.is_file():
                    current_ini = _read_ini(mod_meta_path)
                    current_link = current_ini.get("General", "installationfile", fallback="").strip()
                    if current_link:
                        original = mod_meta_path.read_text(encoding="utf-8-sig", errors="replace")
                        patched = _patch_ini_sections(original, {"General": {"installationFile": ""}})
                        if patched != original:
                            backup = _backup_mo2_archive_repair_file(
                                target_root, mod_meta_path, backup_stamp, logger,
                            )
                            if backup:
                                backup_set.add(backup)
                            _write_text_atomic(mod_meta_path, patched)
                            item_result["staleLinkCleared"] = True
                item_result.update({"status": "archive_not_found", "linkVerified": False})
                result["items"].append(item_result)
                result["unresolved"].append(item_result)
                logger.warning(
                    "No matching archive exists in MO2 downloads and no local Vortex archive was available to copy: mod=%s archive=%s download_dir=%s",
                    source_name, basename, download_dir,
                )
                continue

            archive_path = archive_matches[0]
            source_archive_bytes_verified = False
            if source_archive is not None:
                if not _same_file_content(archive_path, source_archive):
                    item_result.update({
                        "status": "archive_content_mismatch",
                        "archivePath": str(archive_path),
                        "sourceArchivePath": str(source_archive),
                        "linkVerified": False,
                        "downloadStatusVerified": False,
                    })
                    result["items"].append(item_result)
                    result["unresolved"].append(item_result)
                    logger.warning(
                        "MO2 download archive did not match the available Vortex source bytes; status was not changed: %s",
                        archive_path,
                    )
                    continue
                source_archive_bytes_verified = True

            # If an MO2 unfinished marker exists, it takes precedence over the
            # Installed flag. Remove it only when the complete Vortex source
            # archive was just copied or its bytes are confirmed identical.
            unfinished_path = archive_path.with_name(archive_path.name + ".unfinished")
            unfinished_blocker = False
            if unfinished_path.is_symlink():
                item_result.update({"status": "unsafe_unfinished_symlink",
                                    "archivePath": str(archive_path), "linkVerified": False})
                result["items"].append(item_result)
                result["unresolved"].append(item_result)
                continue
            if unfinished_path.exists():
                source_matches_target = bool(source_archive and _same_file_content(archive_path, source_archive))
                if copied_now or source_matches_target:
                    backup = _backup_mo2_archive_repair_file(
                        target_root, unfinished_path, backup_stamp, logger,
                    )
                    if backup:
                        backup_set.add(backup)
                    unfinished_path.unlink()
                    logger.info("Removed a stale MO2 unfinished marker after confirming the complete Vortex archive: %s", unfinished_path)
                else:
                    unfinished_blocker = True

            mod_meta_path = target_mod_dir / "meta.ini"
            if mod_meta_path.is_symlink() or _path_has_symlink_component(mod_meta_path):
                item_result.update({"status": "unsafe_target_meta_ini", "linkVerified": False})
                result["items"].append(item_result)
                result["unresolved"].append(item_result)
                continue
            if not mod_meta_path.is_file():
                item_result.update({"status": "target_meta_ini_missing", "linkVerified": False})
                result["items"].append(item_result)
                result["unresolved"].append(item_result)
                continue
            original_mod_meta = mod_meta_path.read_text(encoding="utf-8-sig", errors="replace")
            before_mod_ini = _read_ini(mod_meta_path)
            current_link = before_mod_ini.get("General", "installationfile", fallback="").strip()
            actual_link = archive_path.name
            if current_link != actual_link:
                patched_mod_meta = _patch_ini_sections(
                    original_mod_meta, {"General": {"installationFile": actual_link}},
                )
                if patched_mod_meta != original_mod_meta:
                    backup = _backup_mo2_archive_repair_file(
                        target_root, mod_meta_path, backup_stamp, logger,
                    )
                    if backup:
                        backup_set.add(backup)
                    _write_text_atomic(mod_meta_path, patched_mod_meta)
                    result["linksRepaired"] += 1

            if unfinished_blocker:
                item_result.update({
                    "status": "unfinished_marker_prevents_installed",
                    "archivePath": str(archive_path),
                    "installationFile": actual_link,
                    "linkVerified": True,
                    "downloadStatusVerified": False,
                })
                result["items"].append(item_result)
                result["unresolved"].append(item_result)
                logger.warning("MO2 archive has an .unfinished marker and cannot safely be marked Installed: %s", archive_path)
                continue

            sidecar_path = archive_path.with_name(archive_path.name + ".meta")
            if sidecar_path.is_symlink() or _path_has_symlink_component(sidecar_path):
                item_result.update({"status": "unsafe_download_sidecar",
                                    "archivePath": str(archive_path), "linkVerified": True,
                                    "downloadStatusVerified": False})
                result["items"].append(item_result)
                result["unresolved"].append(item_result)
                continue
            source_sidecar = source_archive.with_name(source_archive.name + ".meta") if source_archive else None
            if source_sidecar is not None and source_sidecar.is_file() and not sidecar_path.exists():
                # Wabbajack keeps the Nexus IDs there; "removed" would hide the archive in MO2.
                _write_text_atomic(sidecar_path, _patch_ini_sections(
                    source_sidecar.read_text(encoding="utf-8-sig", errors="replace"),
                    {"General": {"removed": "false"}}))
            sidecar_existed = sidecar_path.is_file()
            before_sidecar = _read_ini(sidecar_path) if sidecar_existed else configparser.ConfigParser(interpolation=None)
            before_sidecar.optionxform = str.lower
            was_installed = _read_ini_boolean(before_sidecar, "General", "installed")
            was_uninstalled = _read_ini_boolean(before_sidecar, "General", "uninstalled")
            was_paused = _read_ini_boolean(before_sidecar, "General", "paused")
            if was_installed and not was_uninstalled and not was_paused:
                result["alreadyInstalled"] += 1
            else:
                original_sidecar = (
                    sidecar_path.read_text(encoding="utf-8-sig", errors="replace")
                    if sidecar_existed else ""
                )
                patched_sidecar = _patch_ini_sections(original_sidecar, {
                    "General": {"installed": "true", "uninstalled": "false", "paused": "false"},
                })
                if patched_sidecar != original_sidecar:
                    if sidecar_existed:
                        backup = _backup_mo2_archive_repair_file(
                            target_root, sidecar_path, backup_stamp, logger,
                        )
                        if backup:
                            backup_set.add(backup)
                    _write_text_atomic(sidecar_path, patched_sidecar)
                    if sidecar_existed:
                        result["downloadSidecarsRepaired"] += 1
                    else:
                        result["downloadSidecarsCreated"] += 1

            # Read back both files from disk; never count a planned write as a
            # successful verification.
            readback_mod = _read_ini(mod_meta_path)
            readback_sidecar = _read_ini(sidecar_path)
            verified_link = readback_mod.get("General", "installationfile", fallback="").strip()
            verified_installed = _read_ini_boolean(readback_sidecar, "General", "installed")
            verified_uninstalled = _read_ini_boolean(readback_sidecar, "General", "uninstalled")
            verified_paused = _read_ini_boolean(readback_sidecar, "General", "paused")
            link_ok = (
                verified_link.casefold() == archive_path.name.casefold()
                and archive_path.is_file() and not archive_path.is_symlink()
            )
            status_ok = verified_installed and not verified_uninstalled and not verified_paused
            if link_ok and status_ok and not unfinished_path.exists():
                result["linkedModsVerified"] += 1
                if source_archive_bytes_verified:
                    result["archiveContentVerifiedCount"] += 1
                else:
                    result["filenameOnlyVerifiedCount"] += 1
                item_result.update({
                    "status": "verified_installed_and_linked",
                    "archivePath": str(archive_path),
                    "installationFile": verified_link,
                    "downloadMetaPath": str(sidecar_path),
                    "downloadStatus": "Installed",
                    "linkVerified": True,
                    "downloadStatusVerified": True,
                    "archiveCopiedFromVortex": copied_now,
                    "archiveContentVerified": source_archive_bytes_verified,
                    "linkVerificationMode": "filename_and_content" if source_archive_bytes_verified else "filename_only",
                    "filenameCollisionAvoided": filename_collision_avoided,
                })
            else:
                item_result.update({
                    "status": "readback_mismatch",
                    "archivePath": str(archive_path),
                    "installationFile": verified_link,
                    "downloadMetaPath": str(sidecar_path),
                    "downloadStatus": "Installed" if status_ok else "not_installed_or_paused",
                    "linkVerified": link_ok,
                    "downloadStatusVerified": status_ok,
                    "archiveCopiedFromVortex": copied_now,
                    "archiveContentVerified": source_archive_bytes_verified,
                    "linkVerificationMode": "filename_and_content" if source_archive_bytes_verified else "filename_only",
                    "filenameCollisionAvoided": filename_collision_avoided,
                })
                result["unresolved"].append(item_result)
            result["items"].append(item_result)
        except (OSError, PermissionError, configparser.Error, ValueError) as exc:
            item_result.update({"status": "verification_error", "linkVerified": False, "detail": str(exc)})
            result["items"].append(item_result)
            result["unresolved"].append(item_result)
            logger.warning("Could not verify/repair MO2 archive status for %s: %s", source_name, exc, exc_info=True)

    result["backups"] = sorted(backup_set)
    if result["unresolved"]:
        result["status"] = "completed_with_warnings"
    logger.info(
        "Vortex -> MO2 archive state verification: checked=%d archive_refs=%d no_archive_ref=%d linked_verified=%d repaired_links=%d archives_copied=%d sidecars_created=%d sidecars_repaired=%d already_installed=%d unresolved=%d download_directory=%s",
        result["checkedMods"], result["modsWithArchiveReference"], result["noArchiveReference"],
        result["linkedModsVerified"], result["linksRepaired"],
        result["archivesCopied"], result["downloadSidecarsCreated"],
        result["downloadSidecarsRepaired"], result["alreadyInstalled"],
        len(result["unresolved"]), result["downloadDirectory"],
    )
    return result


def clone_mo2_profile(source_instance: str | Path, source_profile: str,
                      target_instance: str | Path, target_profile: str,
                      logger: logging.Logger, include_saves: bool = True,
                      include_game_settings: bool = True, game_id: str = "",
                      scan_progress_callback: Callable[[int, int, str, str], None] | None = None,
                      transfer_progress_callback: Callable[[int, int, str, str], None] | None = None) -> dict[str, Any]:
    """Clone an MO2 profile folder directly, without requiring an MO2 plugin.

    The selected profile's native plugins.txt/loadorder.txt files are preserved
    byte-for-byte. Profile-local saves and game INIs follow the caller's selection.
    MO2's LocalSaves/LocalSettings flags are set consistently in settings.ini.
    """
    source_root = resolve_mo2_instance(source_instance)
    target_root = resolve_mo2_instance(target_instance)
    source_paths = mo2_instance_paths(source_root)
    target_paths = mo2_instance_paths(target_root)
    source_mods_dir = Path(source_paths["mods"])
    target_mods_dir = Path(target_paths["mods"])
    source_profiles_dir = Path(source_paths["profiles"])
    target_profiles_dir = Path(target_paths["profiles"])
    source_dir = source_profiles_dir / source_profile
    target_name = _safe_profile_name(target_profile)
    target_dir = target_profiles_dir / target_name
    if not source_dir.is_dir() or not (source_dir / "modlist.txt").is_file():
        raise FileNotFoundError(f"MO2 source profile does not exist or has no modlist.txt: {source_dir}")
    if target_dir.exists():
        raise FileExistsError(f"Target MO2 profile already exists; refusing to overwrite: {target_dir}")
    source_modlist_bytes = (source_dir / "modlist.txt").read_bytes()
    source_modlist_lines = source_modlist_bytes.decode("utf-8-sig", errors="replace").splitlines()
    scan_total = max(4, 4 + len(source_modlist_lines))
    if scan_progress_callback:
        scan_progress_callback(0, scan_total, "Scanning MO2 source profile", "scan")
    scan_current = 0

    def report_clone_scan(label: str) -> None:
        nonlocal scan_current
        scan_current += 1
        if scan_progress_callback:
            scan_progress_callback(scan_current, scan_total, label, "scan")

    # Persist the native priority snapshot before cloning the whole profile
    # directory. This makes the order reusable for later MO2/Vortex round-trips
    # and ensures subsequent .mvtbackup archives can carry it with the profile.
    try:
        priority_payload, _priority_snapshot = _build_mo2_priority_snapshot(
            source_dir, str(game_id or ""), logger,
        )
        _persist_mo2_priority_snapshot(source_dir, priority_payload, logger)
    except (OSError, ValueError) as exc:
        logger.warning("Could not persist MO2 priority snapshot before same-manager clone; native modlist.txt will still be copied unchanged: %s", exc)
    report_clone_scan("MO2 priority snapshot checked")
    source_settings = _read_ini(source_dir / "settings.ini")
    general = source_settings["General"] if source_settings.has_section("General") else {}
    local_saves = str(general.get("localsaves", "false")).strip().casefold() in {"1", "true", "yes", "on"}
    local_settings = str(general.get("localsettings", "false")).strip().casefold() in {"1", "true", "yes", "on"}
    source_saves_dir = source_dir / "saves"
    has_profile_save_files = source_saves_dir.is_dir() and any(
        item.is_file() and not item.is_symlink() for item in source_saves_dir.rglob("*")
    )
    report_clone_scan("MO2 save data scanned")
    source_game_ini_files = [item for item in source_dir.glob("*.ini")
                             if item.is_file() and not item.is_symlink()
                             and item.name.casefold() != "settings.ini"]
    # Use actual profile-local data as a fallback when settings.ini contains
    # stale or absent LocalSaves/LocalSettings flags.
    copy_saves = bool(include_saves and (local_saves or has_profile_save_files))
    copy_game_settings = bool(include_game_settings and (local_settings or source_game_ini_files))
    if include_saves and has_profile_save_files and not local_saves:
        logger.warning("MO2 profile has save files although LocalSaves is disabled/missing; cloning them and enabling LocalSaves: %s", source_saves_dir)
    if include_game_settings and source_game_ini_files and not local_settings:
        logger.warning("MO2 profile has game INIs although LocalSettings is disabled/missing; cloning them and enabling LocalSettings: %s", source_dir)
    report_clone_scan("MO2 game settings scanned")

    target_mod_names = {
        p.name.casefold() for p in target_mods_dir.iterdir()
        if p.is_dir() and not p.name.casefold().endswith("_separator")
    }
    source_mod_names: list[str] = []
    active_mod_names: list[str] = []
    disabled_mod_names: list[str] = []
    separator_entries: list[str] = []
    foreign_entries: list[str] = []
    created_clone_separator_dirs: list[Path] = []
    report_clone_scan("Destination MO2 mod folders indexed")
    for line_index, line in enumerate(source_modlist_lines):
        item = line.strip()
        report_clone_scan(item or "Scanning MO2 modlist")
        if not item or item.startswith("#"):
            continue
        marker = item[0] if item[0] in "+-*" else "+"
        name = item[1:].strip() if item[0] in "+-*" else item
        if not name:
            continue
        if marker == "*":
            # Asterisk rows are externally managed (e.g. DLC/Creation Club).
            foreign_entries.append(name)
            continue
        if marker in "+-" and name.casefold().endswith("_separator"):
            separator_entries.append(name)
            separator_folder = target_mods_dir / name
            if separator_folder.is_symlink() or (separator_folder.exists() and not separator_folder.is_dir()):
                raise ValueError(f"MO2 separator destination is not a safe directory: {separator_folder}")
            if not separator_folder.exists():
                separator_folder.mkdir(parents=False, exist_ok=False)
                created_clone_separator_dirs.append(separator_folder)
            continue
        source_mod_names.append(name)
        if marker == "+":
            active_mod_names.append(name)
        elif marker == "-":
            disabled_mod_names.append(name)
    missing = [name for name in source_mod_names if name.casefold() not in target_mod_names]

    target_dir.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{target_name}.", suffix=".transfer", dir=target_dir.parent))
    copied_files = 0
    skipped_dirs: list[str] = []
    copy_total = 0
    for candidate in source_dir.iterdir():
        if candidate.is_symlink():
            continue
        if candidate.is_dir():
            if candidate.name.casefold() in {"saves", "_saves"} and (
                not copy_saves or candidate.name.casefold() != "saves"
            ):
                continue
            copy_total += 1
        elif candidate.is_file():
            if (candidate.suffix.casefold() == ".ini"
                    and candidate.name.casefold() != "settings.ini" and not copy_game_settings):
                continue
            copy_total += 1
    copy_total = max(1, copy_total)
    copy_current = 0
    if transfer_progress_callback:
        transfer_progress_callback(0, copy_total, "Preparing MO2 profile copy", "files")
    try:
        for item in source_dir.iterdir():
            if item.is_symlink():
                logger.warning("Skipped symbolic link in MO2 profile: %s", item)
                continue
            if item.is_dir():
                if item.name.casefold() in {"saves", "_saves"}:
                    if not copy_saves or item.name.casefold() != "saves":
                        skipped_dirs.append(item.name)
                        logger.info("Skipped MO2 profile save directory (selected=%s local_saves=%s): %s",
                                    include_saves, local_saves, item)
                        continue
                shutil.copytree(item, temporary / item.name, symlinks=False)
                copied_files += sum(1 for f in (temporary / item.name).rglob("*") if f.is_file())
                copy_current += 1
                if transfer_progress_callback:
                    transfer_progress_callback(copy_current, copy_total, item.name, "files")
            elif item.is_file():
                if item.suffix.casefold() == ".ini" and item.name.casefold() != "settings.ini" and not copy_game_settings:
                    logger.info("Skipped profile-specific game INI (selected=%s local_settings=%s): %s",
                                include_game_settings, local_settings, item)
                    continue
                shutil.copy2(item, temporary / item.name)
                copied_files += 1
                copy_current += 1
                if transfer_progress_callback:
                    transfer_progress_callback(copy_current, copy_total, item.name, "files")
        if copy_current == 0 and transfer_progress_callback:
            transfer_progress_callback(1, 1, "No additional profile files to copy", "files")
        # The source modlist is the authoritative native MO2 store for both
        # enabled state and conflict priority. Preserve it byte-for-byte,
        # including disabled (-) mods, native _separator rows and foreign (*) rows.
        copied_modlist = temporary / "modlist.txt"
        if not copied_modlist.is_file() or copied_modlist.read_bytes() != source_modlist_bytes:
            raise RuntimeError("MO2 profile clone did not preserve modlist.txt byte-for-byte")
        # The cloned profile is a distinct profile identity. Rebind its sidecar
        # to the new profile name while retaining the exact copied modlist order.
        cloned_priority_payload, _cloned_priority_snapshot = _build_mo2_priority_snapshot(
            temporary, str(game_id or ""), logger, profile_name=target_name,
        )
        _persist_mo2_priority_snapshot(temporary, cloned_priority_payload, logger)
        # plugins.txt and loadorder.txt are part of the copied profile folder.
        # Keep both byte-for-byte: filtering disabled plugin lines here would
        # change the selected profile's activation/order state during an MO2→MO2 clone.
        for plugin_file_name in ("plugins.txt", "loadorder.txt"):
            plugin_file = temporary / plugin_file_name
            if plugin_file.is_file():
                logger.info("Preserved MO2 profile plugin file byte-for-byte: %s", plugin_file_name)
        # Keep MO2's profile flags consistent with the actual data copied.
        target_settings = _read_ini(temporary / "settings.ini")
        if not target_settings.has_section("General"):
            target_settings.add_section("General")
        target_settings.set("General", "LocalSaves", "true" if copy_saves else "false")
        target_settings.set("General", "LocalSettings", "true" if copy_game_settings else "false")
        with (temporary / "settings.ini").open("w", encoding="utf-8", newline="") as handle:
            target_settings.write(handle)
        os.replace(temporary, target_dir)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        for path in reversed(created_clone_separator_dirs):
            try:
                if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
                    path.rmdir()
            except OSError:
                pass
        logger.exception("MO2 profile clone failed: source=%s target=%s", source_dir, target_dir)
        raise

    logger.info("MO2 complete profile clone: source=%s target=%s profile_mods=%d active=%d disabled=%d separator_entries=%d foreign_entries=%d modlist=byte-identical files=%d",
                source_dir, target_dir, len(source_mod_names), len(active_mod_names),
                len(disabled_mod_names), len(separator_entries), len(foreign_entries), copied_files)
    if missing:
        logger.warning(
            "Target MO2 instance is missing %d source profile mod folder(s): %s",
            len(missing), ", ".join(missing[:30]),
            extra=mod_issue_group_extra(
                "Missing target MO2 mod folder",
                missing,
                issue="A source-profile mod folder is not present in the target MO2 instance.",
                details="The profile entry remains in the cloned modlist, but its installed mod folder is unavailable in the target instance.",
            ),
        )
    return {
        "operation": "mo2_to_mo2",
        "sourceProfile": str(source_dir),
        "targetProfile": str(target_dir),
        "copiedFiles": copied_files,
        "activeMods": len(active_mod_names),
        "disabledMods": len(disabled_mod_names),
        "separatorEntries": len(separator_entries),
        "foreignEntries": len(foreign_entries),
        "profileMods": len(source_mod_names),
        "matchedMods": max(0, len(source_mod_names) - len(missing)),
        "skippedSaveDirectories": skipped_dirs,
        "localSavesEnabled": copy_saves,
        "localGameSettingsEnabled": copy_game_settings,
        "separatorEntriesPreserved": len(separator_entries),
        "missingTargetMods": missing,
        "status": "created_with_missing_mods" if missing else "created",
    }


def _manifest_and_members(bundle: Path) -> tuple[dict[str, Any], dict[str, bytes]]:
    inspect_bundle(bundle)
    return read_bundle_contents(bundle)


def annotate_bundle_root_mods(bundle: str | Path, nexus_ids: set[str],
                              logger: logging.Logger) -> int:
    """Annotate root mods in a verified bundle while rebuilding its integrity table."""
    bundle_path = Path(bundle).expanduser().resolve()
    manifest, members = _manifest_and_members(bundle_path)
    count = annotate_manifest_for_root_mods(manifest, nexus_ids, logger)
    create_bundle(bundle_path, manifest, extra_files=members, logger=logger)
    logger.info("Auto Root Injector manifest scan complete: %d root mod(s) detected", count)
    return count




def _append_mo2_transfer_comment(meta_ini_path: Path, profile_name: str) -> None:
    """Append the Bridge provenance tag to MO2's ``comments`` value in ``[General]``.

    Preserve every other key/section and an existing user comment.
    """
    tag = "{transfer:" + str(profile_name or "Unknown Profile").replace("{", "").replace("}", "") + "}"
    try:
        text = meta_ini_path.read_text(encoding="utf-8-sig", errors="replace") if meta_ini_path.is_file() else ""
    except OSError:
        text = ""
    current = _read_ini(meta_ini_path).get("General", "comments", fallback="").strip()
    if tag.casefold() not in current.casefold():
        _write_text_atomic(meta_ini_path, _patch_ini_sections(
            with_general_header(text), {"General": {"comments": (current + " " + tag).strip()}}))


def _copy_missing_mod_folder_to_mo2(
    source_folder: Path,
    target_folder: Path,
    logger: logging.Logger,
    *,
    progress_callback: Callable[[int, int, str, str], None] | None = None,
    cancel_check: Callable[[], None] | None = None,
    allow_source_move: bool = False,
) -> dict[str, int]:
    """Transfer an absent mod folder into MO2 without overwriting existing content.

    Collections may opt into a same-volume directory move because their source
    is a disposable, verified extraction tree. Profile Transfer never opts in:
    its source is a live manager folder that must remain untouched. If a move is
    unsafe or crosses volumes, fall back to the cancellable streamed copier.
    """
    source_folder = source_folder.resolve()
    target_folder = target_folder.absolute()
    if not source_folder.is_dir() or source_folder.is_symlink():
        raise FileNotFoundError(f"Source mod folder is missing or unsafe: {source_folder}")
    if target_folder.exists():
        raise FileExistsError(f"Refusing to overwrite existing MO2 mod folder: {target_folder}")
    target_folder.parent.mkdir(parents=True, exist_ok=True)

    # Collection sidecars are extracted into a disposable directory on the
    # target volume. When the complete tree is ordinary files/directories, an
    # atomic rename avoids writing the same multi-gigabyte payload twice.
    # Never use this path for live Profile Transfer sources.
    if allow_source_move:
        try:
            same_volume = os.stat(source_folder).st_dev == os.stat(target_folder.parent).st_dev
        except OSError:
            same_volume = False
        if same_volume:
            move_files = 0
            move_bytes = 0
            metadata_files: list[Path] = []
            pending_move = [source_folder]
            safe_to_move = True
            while pending_move and safe_to_move:
                if cancel_check is not None:
                    cancel_check()
                current = pending_move.pop()
                with os.scandir(current) as iterator:
                    entries = list(iterator)
                for entry in entries:
                    candidate = current / entry.name
                    info = entry.stat(follow_symlinks=False)
                    is_reparse = stat.S_ISLNK(info.st_mode) or bool(
                        getattr(info, "st_file_attributes", 0)
                        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                    )
                    if is_reparse or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                        safe_to_move = False
                        break
                    if stat.S_ISDIR(info.st_mode):
                        pending_move.append(candidate)
                    elif is_mo2_metadata_file(entry.name) or entry.name.casefold().endswith(".mohidden"):
                        metadata_files.append(candidate)
                    else:
                        move_files += 1
                        move_bytes += int(info.st_size)
            if safe_to_move and move_files:
                # MO2 owns its target metadata. Match the regular copier's
                # behavior by removing source meta.ini/.mohidden files before
                # committing the extracted folder.
                for metadata_file in metadata_files:
                    metadata_file.unlink(missing_ok=True)
                if target_folder.exists():
                    raise FileExistsError(f"MO2 target folder appeared during move; refusing to overwrite: {target_folder}")
                os.replace(source_folder, target_folder)
                if progress_callback is not None:
                    progress_callback(move_bytes, max(1, move_bytes), f"Moved mod folder: {target_folder.name}", "mod_file_move")
                logger.info(
                    "Moved verified Collection mod into MO2 without recopying payload: %s -> %s (files=%d bytes=%d)",
                    source_folder, target_folder, move_files, move_bytes,
                )
                return {"filesCopied": move_files, "bytesCopied": move_bytes,
                        "skippedReparsePoints": 0, "filesMoved": move_files, "bytesMoved": move_bytes}
            logger.info(
                "MO2 same-volume move declined; using safe copy fallback: source=%s safe=%s files=%d",
                source_folder, safe_to_move, move_files,
            )

    temporary = Path(tempfile.mkdtemp(prefix=".mvtb-mod-transfer-", dir=target_folder.parent))
    files_to_copy: list[tuple[Path, str, int]] = []
    skipped_reparse = 0
    inventory_started = time.perf_counter()
    pending = [source_folder]
    try:
        # Inventory once. The Windows worker then lets Robocopy process the
        # ordinary tree with a bounded /MT pool instead of issuing one Python
        # read/write/progress cycle for every 1-MiB chunk of every file.
        while pending:
            if cancel_check is not None:
                cancel_check()
            current_path = pending.pop()
            try:
                with os.scandir(current_path) as iterator:
                    entries = list(iterator)
            except OSError as exc:
                raise OSError(f"Could not scan source mod directory: {current_path}: {exc}") from exc
            for entry in entries:
                source_entry = current_path / entry.name
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    skipped_reparse += 1
                    logger.warning("Skipping unreadable mod entry while copying to MO2: %s (%s)", source_entry, exc)
                    continue
                is_reparse = stat.S_ISLNK(info.st_mode) or bool(
                    getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                )
                if is_reparse:
                    skipped_reparse += 1
                    logger.warning("Skipping reparse-point entry while copying mod to MO2: %s", source_entry)
                    continue
                if stat.S_ISDIR(info.st_mode):
                    pending.append(source_entry)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    logger.warning("Skipping non-regular source mod entry while copying to MO2: %s", source_entry)
                    continue
                if is_mo2_metadata_file(entry.name) or entry.name.casefold().endswith(".mohidden"):
                    continue
                relative = source_entry.relative_to(source_folder).as_posix()
                files_to_copy.append((source_entry, relative, int(info.st_size)))

        inventory_elapsed = max(0.0, time.perf_counter() - inventory_started)
        if not files_to_copy:
            raise ValueError(f"Source mod folder contains no transferable regular files: {source_folder}")
        logger.info(
            "MO2 destination mod-file inventory complete: mod=%s files=%d bytes=%d elapsed=%.3fs skipped_reparse=%d",
            target_folder.name, len(files_to_copy), sum(size for _path, _relative, size in files_to_copy),
            inventory_elapsed, skipped_reparse,
        )
        copy_stats = copy_mod_file_inventory(
            source_folder, temporary, files_to_copy, logger,
            allow_robocopy=(skipped_reparse == 0),
            skipped_reparse_points=skipped_reparse,
            cancel_check=cancel_check,
            progress_callback=(
                (lambda current, total, label, unit: progress_callback(
                    current, total, f"Staging {target_folder.name}: {label}", unit,
                )) if progress_callback is not None else None
            ),
        )
        if target_folder.exists():
            raise FileExistsError(f"MO2 target folder appeared during copy; refusing to overwrite: {target_folder}")
        os.replace(temporary, target_folder)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    logger.info(
        "Copied missing mod into MO2 with independent files: %s -> %s (files=%d bytes=%d method=%s threads=%d elapsed=%.3fs throughput=%.2f MiB/s skipped_reparse=%d)",
        source_folder, target_folder,
        int(copy_stats["filesCopied"]), int(copy_stats["bytesCopied"]),
        copy_stats.get("copyMethod"), int(copy_stats.get("copyThreads", 1)),
        float(copy_stats.get("elapsedSeconds", 0.0)),
        float(copy_stats.get("throughputMiBs", 0.0)), skipped_reparse,
    )
    return {
        "filesCopied": int(copy_stats["filesCopied"]),
        "bytesCopied": int(copy_stats["bytesCopied"]),
        "skippedReparsePoints": skipped_reparse,
        "copyMethod": copy_stats.get("copyMethod"),
        "copyThreads": copy_stats.get("copyThreads"),
        "inventoryElapsedSeconds": inventory_elapsed,
        "elapsedSeconds": copy_stats.get("elapsedSeconds"),
        "throughputMiBs": copy_stats.get("throughputMiBs"),
    }


def rollback_created_mo2_mod_folders(
    created_paths: list[str] | tuple[str, ...], target_instance: str | Path,
    logger: logging.Logger | None = None,
) -> dict[str, int]:
    """Remove only newly committed MO2 mod folders recorded by this operation.

    Every candidate must be a direct child of the configured mods directory,
    be a normal directory (not a symlink/reparse point), and have been recorded
    by the current import transaction. This deliberately does not infer targets
    from profile metadata or delete pre-existing folders.
    """
    target_root = resolve_mo2_instance(target_instance)
    mods_root = Path(mo2_instance_paths(target_root)["mods"]).resolve()
    removed = preserved = 0
    for raw in reversed(list(created_paths or [])):
        candidate = Path(raw).absolute()
        try:
            if candidate.parent.resolve() != mods_root:
                preserved += 1
                if logger:
                    logger.error("Rollback refused non-direct MO2 mod path: %s", candidate)
                continue
            if candidate.is_symlink() or not candidate.is_dir() or _is_reparse_path(candidate):
                preserved += 1
                if logger:
                    logger.warning("Rollback preserved missing/unsafe MO2 mod folder: %s", candidate)
                continue
            # A committed mod folder must be a leaf from the transaction's
            # perspective; recursively deleting its contents is safe only for
            # this exact, journaled folder, never for a parent/root.
            if candidate == mods_root or candidate.name in {"", ".", ".."}:
                preserved += 1
                continue
            shutil.rmtree(candidate)
            removed += 1
            if logger:
                logger.info("Removed newly-created MO2 mod folder during transaction rollback: %s", candidate)
        except OSError:
            preserved += 1
            if logger:
                logger.exception("Could not remove newly-created MO2 mod folder during rollback: %s", candidate)
    return {"removed": removed, "preserved": preserved}


def _is_reparse_path(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _safe_mo2_mod_folder_name(value: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value.strip()).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError(f"Invalid MO2 mod folder name derived from source: {value!r}")
    return cleaned[:180].rstrip(" .")


def _versioned_mo2_mod_folder_name(base_name: str, version: Any) -> str:
    """Return a safe side-by-side folder name ending in the exact [v...] tag."""
    logical_name = strip_mod_name_version_suffix(base_name)
    safe_version = re.sub(r'[<>:"/\\|?*\x00-\x1f\[\]]', "_", str(version or "").strip())
    safe_version = re.sub(r"\s+", " ", safe_version).strip(" .")
    if not safe_version:
        raise ValueError("A source version is required for a side-by-side MO2 folder")
    tag = f"[v{safe_version}]"
    # Keep the complete version suffix even when the source mod name is near
    # the Windows/MO2 folder-name length limit.
    maximum_base_length = max(1, 180 - len(tag) - 1)
    shortened_base = _safe_mo2_mod_folder_name(logical_name)[:maximum_base_length].rstrip(" .")
    if not shortened_base:
        raise ValueError(f"Invalid logical MO2 mod folder name: {base_name!r}")
    return f"{shortened_base} {tag}"




def _collect_mo2_dlc_cc_entries(profiles_dir: Path, *, exclude_profile: Path | None = None) -> list[str]:
    """Collect native MO2 foreign rows for Creation Club and official DLC.

    These rows are game-owned rather than ordinary mod folders. Reusing the
    rows from another profile in the same MO2 instance lets a freshly created
    profile retain them and place one native separator immediately above them
    in MO2's left pane.
    """
    if not profiles_dir.is_dir() or profiles_dir.is_symlink():
        return []
    excluded = None
    if exclude_profile is not None:
        try:
            excluded = exclude_profile.resolve()
        except OSError:
            excluded = exclude_profile.absolute()
    rows: list[str] = []
    seen: set[str] = set()
    try:
        profile_dirs = sorted(
            (entry for entry in profiles_dir.iterdir() if entry.is_dir() and not entry.is_symlink()),
            key=lambda entry: entry.name.casefold(),
        )
    except OSError:
        return []
    for profile_dir in profile_dirs:
        try:
            if excluded is not None and profile_dir.resolve() == excluded:
                continue
        except OSError:
            continue
        modlist = profile_dir / "modlist.txt"
        if not modlist.is_file() or modlist.is_symlink():
            continue
        try:
            lines = modlist.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            continue
        for raw_line in lines:
            item = raw_line.strip()
            if not item or item.startswith("#") or item[0] != "*":
                continue
            name = item[1:].strip()
            folded = name.casefold()
            if not (folded.startswith("creation club:") or folded.startswith("dlc:")):
                continue
            key = folded
            if key in seen:
                continue
            seen.add(key)
            rows.append("*" + name)
    return rows


def _append_dlc_cc_separator(
    modlist_lines: list[str], foreign_rows: list[str], mods_dir: Path,
    created_paths: list[Path], *, create_separator: bool = True,
) -> dict[str, Any] | None:
    """Append official DLC/CC rows and optionally their visual MO2 separator.

    Official DLC/Creation Club rows are retained independently from the
    user-facing ``requires_separators`` option.  The option controls only the
    extra separator folder and its modlist entry, never whether game-owned
    plugin rows survive the profile import.
    """
    if not foreign_rows:
        return None

    base_name = "DLCs and CC"
    modlist_lines.extend(foreign_rows)
    if not create_separator:
        return {
            "label": base_name,
            "folderName": None,
            "entryCount": len(foreign_rows),
            "separatorCreated": False,
        }

    internal_name = base_name + "_separator"
    candidate = mods_dir / internal_name
    suffix = 2
    while candidate.exists() or candidate.is_symlink():
        if candidate.is_dir() and not candidate.is_symlink():
            break
        internal_name = f"{base_name} (Bridge {suffix})_separator"
        candidate = mods_dir / internal_name
        suffix += 1
    if not candidate.exists() and not candidate.is_symlink():
        candidate.mkdir(parents=False, exist_ok=False)
        created_paths.append(candidate)

    # MO2 reads modlist.txt bottom-to-top for its left pane. The foreign rows
    # therefore precede the separator in the file so the separator is shown
    # immediately above Creation Club and official DLC entries.
    modlist_lines.append("+" + internal_name)
    return {
        "label": base_name,
        "folderName": internal_name,
        "entryCount": len(foreign_rows),
        "separatorCreated": True,
        "reusedExistingFolder": candidate not in created_paths,
    }


def _cleanup_unused_vortex_requirement_separators(
    mods_dir: Path, profiles_dir: Path, *, active_separator_names: set[str],
    exclude_profile: Path | None = None,
) -> dict[str, list[str]]:
    """Migrate obsolete empty Bridge separators out of the shared MO2 instance.

    MO2 shares the ``mods`` directory between profiles.  A separator folder
    referenced by an older profile is auto-discovered as a disabled row in a
    newly-created profile, where it appears as an orphan at the bottom of the
    left pane.  Because these folders contain no mod payload, remove obsolete
    Bridge-generated requirement/DLC separators and strip their rows from all
    affected profile modlists.  Preserve every non-empty or active separator.
    Each changed profile modlist receives a one-time backup.
    """
    result: dict[str, list[str]] = {
        "removed": [],
        "preservedNonEmpty": [],
        "profileRowsRemoved": [],
        "profileBackups": [],
        "profileRewriteErrors": [],
    }
    if not mods_dir.is_dir() or mods_dir.is_symlink():
        return result

    active = {str(name).casefold() for name in active_separator_names}
    try:
        folders = list(mods_dir.iterdir())
    except OSError:
        return result

    # Only metadata-only folders are eligible.  No actual mod contents are
    # ever deleted by this migration.
    for folder in folders:
        folded = folder.name.casefold()
        is_requirement_separator = (
            folded.startswith(("vortex requires - ebene ", "vortex requires - mods ohne requires"))
            or re.fullmatch(r"ebene \d+(?: \(grundlagen\))?_separator", folded) is not None
        )
        is_dlc_cc_separator = folded == "dlcs and cc_separator"
        if (not folded.endswith("_separator")
                or not (is_requirement_separator or is_dlc_cc_separator)
                or folded in active):
            continue
        if folder.is_symlink() or not folder.is_dir():
            result["preservedNonEmpty"].append(folder.name)
            continue
        try:
            children = list(folder.iterdir())
            if any(child.is_symlink() or child.is_dir() or child.name.casefold() != "meta.ini"
                   for child in children):
                result["preservedNonEmpty"].append(folder.name)
                continue
            shutil.rmtree(folder)
            result["removed"].append(folder.name)
        except OSError:
            result["preservedNonEmpty"].append(folder.name)

    removed_keys = {name.casefold() for name in result["removed"]}
    if not removed_keys or not profiles_dir.is_dir() or profiles_dir.is_symlink():
        return result

    # Remove stale rows from every profile, including the current one.  These
    # are presentation-only separator rows; no mod rows or priorities change.
    try:
        profile_dirs = list(profiles_dir.iterdir())
    except OSError:
        return result
    for profile_dir in profile_dirs:
        if not profile_dir.is_dir() or profile_dir.is_symlink():
            continue
        modlist = profile_dir / "modlist.txt"
        if not modlist.is_file() or modlist.is_symlink():
            continue
        try:
            original = modlist.read_bytes()
            has_bom = original.startswith(b"\xef\xbb\xbf")
            text = original.decode("utf-8-sig", errors="replace")
        except OSError:
            result["profileRewriteErrors"].append(str(modlist))
            continue
        kept_lines: list[str] = []
        removed_count = 0
        for line in text.splitlines(keepends=True):
            item = line.strip()
            if not item or item.startswith("#"):
                kept_lines.append(line)
                continue
            name = item[1:].strip() if item[0] in "+-*" else item
            if name.casefold() in removed_keys:
                removed_count += 1
            else:
                kept_lines.append(line)
        if not removed_count:
            continue
        backup = modlist.with_name(modlist.name + ".mvtb-separator-cleanup.bak")
        try:
            if not backup.exists():
                shutil.copy2(modlist, backup)
                result["profileBackups"].append(str(backup))
            rewritten = ("\ufeff" if has_bom else "") + "".join(kept_lines)
            _write_text_atomic(modlist, rewritten)
            result["profileRowsRemoved"].append(f"{profile_dir.name}:{removed_count}")
        except OSError:
            result["profileRewriteErrors"].append(str(modlist))
    return result



def _cleanup_all_mo2_separators(
    mods_dir: Path, profiles_dir: Path,
) -> dict[str, Any]:
    """Remove every native MO2 separator while preserving a reversible backup.

    MO2 classifies a directory as a separator solely by its ``_separator``
    suffix.  The cleaner therefore moves every matching directory out of the
    shared ``mods`` directory (not merely Bridge-generated names), then removes
    the corresponding ``+``/``-`` rows from every profile's ``modlist.txt``.
    Foreign ``*DLC`` and ``*Creation Club`` rows are deliberately retained:
    those are MO2-managed pseudo-mods, not separator rows.
    """
    result: dict[str, Any] = {
        "removed": [],
        "folderBackups": [],
        "profileRowsRemoved": [],
        "profileBackups": [],
        "folderErrors": [],
        "profileRewriteErrors": [],
        "backupDirectory": None,
    }
    if not mods_dir.is_dir() or mods_dir.is_symlink():
        result["folderErrors"].append(f"Unsafe or missing MO2 mods directory: {mods_dir}")
        return result

    try:
        children = sorted(mods_dir.iterdir(), key=lambda item: item.name.casefold())
    except OSError as exc:
        result["folderErrors"].append(f"Could not inspect {mods_dir}: {exc}")
        return result

    separator_folders = [
        child for child in children
        if child.name.casefold().endswith("_separator")
        and (child.is_dir() or child.is_symlink())
    ]

    # Keep the backup outside ``mods`` so MO2 cannot rediscover the backed-up
    # folders as active separators. Same-instance placement also allows atomic
    # directory renames on normal portable MO2 installations.
    backup_root: Path | None = None
    if separator_folders:
        backup_parent = mods_dir.parent / "backups" / "MVTB_separator_cleanup"
        try:
            if backup_parent.is_symlink():
                raise OSError(f"Backup directory is a symlink: {backup_parent}")
            backup_parent.mkdir(parents=True, exist_ok=True)
            if not backup_parent.is_dir():
                raise OSError(f"Backup path is not a directory: {backup_parent}")
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%fZ")
            backup_root = backup_parent / stamp
            backup_root.mkdir(parents=False, exist_ok=False)
            (backup_root / "separator_folders").mkdir()
            result["backupDirectory"] = str(backup_root)
        except OSError as exc:
            result["folderErrors"].append(f"Could not create separator backup: {exc}")
            return result

        for folder in separator_folders:
            destination = backup_root / "separator_folders" / folder.name
            try:
                # os.replace moves directories and symlinks without following
                # them. The full separator folder, including its meta.ini and
                # any custom data, remains recoverable in the backup.
                os.replace(folder, destination)
                result["removed"].append(folder.name)
                result["folderBackups"].append(str(destination))
            except OSError as exc:
                result["folderErrors"].append(f"Could not move {folder}: {exc}")

    removed_names = {str(name).casefold() for name in result["removed"]}
    failed_names = {
        folder.name.casefold() for folder in separator_folders
        if folder.name.casefold() not in removed_names
    }

    if profiles_dir.is_dir() and not profiles_dir.is_symlink():
        try:
            profile_dirs = sorted(
                (entry for entry in profiles_dir.iterdir()
                 if entry.is_dir() and not entry.is_symlink()),
                key=lambda entry: entry.name.casefold(),
            )
        except OSError as exc:
            result["profileRewriteErrors"].append(f"Could not inspect {profiles_dir}: {exc}")
            profile_dirs = []

        for profile_dir in profile_dirs:
            modlist = profile_dir / "modlist.txt"
            if not modlist.is_file() or modlist.is_symlink():
                continue
            try:
                original = modlist.read_bytes()
                has_bom = original.startswith(b"\xef\xbb\xbf")
                text = original.decode("utf-8-sig")
            except (OSError, UnicodeError) as exc:
                result["profileRewriteErrors"].append(f"Could not read {modlist}: {exc}")
                continue

            kept_lines: list[str] = []
            removed_count = 0
            for line in text.splitlines(keepends=True):
                item = line.strip()
                if not item or item.startswith("#") or item[0] not in "+-":
                    kept_lines.append(line)
                    continue
                separator_name = item[1:].strip()
                folded = separator_name.casefold()
                if (folded.endswith("_separator") and folded not in failed_names):
                    removed_count += 1
                else:
                    kept_lines.append(line)
            if not removed_count:
                continue

            if backup_root is None:
                # Stale profile rows may remain even when no corresponding
                # folder exists. Give their modlist edits the same recovery.
                backup_parent = mods_dir.parent / "backups" / "MVTB_separator_cleanup"
                try:
                    if backup_parent.is_symlink():
                        raise OSError(f"Backup directory is a symlink: {backup_parent}")
                    backup_parent.mkdir(parents=True, exist_ok=True)
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%fZ")
                    backup_root = backup_parent / stamp
                    backup_root.mkdir(parents=False, exist_ok=False)
                    result["backupDirectory"] = str(backup_root)
                except OSError as exc:
                    result["profileRewriteErrors"].append(
                        f"Could not create profile backup for {modlist}: {exc}"
                    )
                    continue

            profile_backup_dir = backup_root / "profiles"
            profile_backup = profile_backup_dir / profile_dir.name / "modlist.txt"
            try:
                profile_backup.parent.mkdir(parents=True, exist_ok=True)
                if profile_backup.exists():
                    # Profiles have unique names in one MO2 profiles directory;
                    # never overwrite an earlier recovery copy.
                    raise FileExistsError(profile_backup)
                shutil.copy2(modlist, profile_backup)
                rewritten = ("\ufeff" if has_bom else "") + "".join(kept_lines)
                _write_text_atomic(modlist, rewritten)
                result["profileRowsRemoved"].append(f"{profile_dir.name}:{removed_count}")
                result["profileBackups"].append(str(profile_backup))
            except OSError as exc:
                result["profileRewriteErrors"].append(f"Could not rewrite {modlist}: {exc}")

    return result


def _build_vortex_requires_modlist_entries(
    matched: list[dict[str, Any]],
    priority_order_details: dict[str, Any] | None,
    mods_dir: Path,
    *,
    create_separators: bool = True,
) -> tuple[list[str], list[dict[str, Any]], list[Path]]:
    """Build Vortex->MO2 modlist entries with native MO2 separator rows.

    MO2 identifies a separator by the backing mod-folder suffix
    ``_separator``. The corresponding modlist row is an ordinary ``+`` row;
    an asterisk is reserved for foreign/externally managed entries.

    ``matched`` is ordered as it should appear in MO2's left pane. Build that
    display sequence with each separator above its group, then reverse the
    complete sequence for MO2's native ``modlist.txt`` representation.
    """
    raw_levels = (priority_order_details or {}).get("requiresLevelByRef")
    raw_display_levels = (priority_order_details or {}).get("requiresDisplayLevelByRef")
    level_by_ref = raw_display_levels if isinstance(raw_display_levels, dict) else (
        raw_levels if isinstance(raw_levels, dict) else {}
    )
    raw_blocks = (priority_order_details or {}).get("requiresLevelBlockByRef")
    block_by_ref = raw_blocks if isinstance(raw_blocks, dict) else {}
    raw_no_requirement_blocks = (priority_order_details or {}).get("requiresNoRequirementBlockByRef")
    no_requirement_block_by_ref = (
        raw_no_requirement_blocks if isinstance(raw_no_requirement_blocks, dict) else {}
    )
    raw_group_order = (priority_order_details or {}).get("requiresLevelGroupOrderByRef")
    group_order_by_ref = raw_group_order if isinstance(raw_group_order, dict) else {}
    raw_separator_groups = (priority_order_details or {}).get("requiresLevelSeparatorGroupByRef")
    separator_group_by_ref = raw_separator_groups if isinstance(raw_separator_groups, dict) else {}
    runs: list[dict[str, Any]] = []
    for item in matched:
        mod_ref = str(item.get("modRef") or "")
        raw_level = level_by_ref.get(mod_ref)
        try:
            level = int(raw_level) if raw_level is not None else None
        except (TypeError, ValueError):
            level = None
        if level is not None and level < 1:
            level = None
        # A missing block ID means this mod remains in the ordinary display
        # group for its effective requirement level. Cross-level before/after
        # successors receive the predecessor's display level and a block ID.
        raw_block = (
            block_by_ref.get(mod_ref) if level is not None
            else no_requirement_block_by_ref.get(mod_ref)
        )
        try:
            block = int(raw_block) if raw_block is not None else None
        except (TypeError, ValueError):
            block = None
        if block is not None and block < 1:
            block = None
        base_key = ("requires", level, block) if level is not None else ("no_requires", None, block)
        separator_group_id = separator_group_by_ref.get(mod_ref)
        key = base_key + (separator_group_id,) if separator_group_id is not None else base_key
        if not runs or runs[-1]["key"] != key:
            if level is None:
                label = "Vortex Requires - Mods ohne requires"
            elif level == 1:
                label = "Ebene 1 (Grundlagen)"
            else:
                label = f"Ebene {level}"
            runs.append({
                "key": key, "base_key": base_key, "level": level,
                "block": block, "label": label, "items": [],
            })
        runs[-1]["items"].append(item)

    # Sort explicitly identified base groups and before/after rule blocks
    # using the effective display level supplied by the priority sorter.
    # Mods without an incoming before/after edge remain in the ordinary group.
    if group_order_by_ref:
        # The priority sorter has already resolved real file-winner ordering
        # between groups. Preserve that exact final group sequence rather than
        # re-sorting groups by their display number here.
        runs.sort(key=lambda run: min(
            (int(group_order_by_ref.get(str(item.get("modRef") or ""), 10**9))
             for item in run["items"]), default=10**9,
        ))
    else:
        # When no explicit inter-group sequence is present, keep the current
        # deterministic level/block order derived from the native rule graph.
        runs.sort(key=lambda run: (
            run["level"] is None,
            run["level"] or 0,
            run["block"] if isinstance(run.get("block"), int) else 0,
        ))
    # The input may have arrived interleaved by level. Once sorted, merge
    # identical groups so an ordinary level gets exactly one heading and
    # every explicit rule component gets exactly one numbered heading.
    merged_runs: list[dict[str, Any]] = []
    for run in runs:
        if merged_runs and merged_runs[-1]["key"] == run["key"]:
            merged_runs[-1]["items"].extend(run["items"])
        else:
            merged_runs.append(run)
    runs = merged_runs
    # When a cyclic group had to be split, preserve each visual segment as a
    # separate MO2 separator while keeping its original level/Rule-Block name.
    duplicate_base_counts: dict[tuple[Any, ...], int] = {}
    for run in runs:
        base_key = run.get("base_key", run["key"][:3])
        duplicate_base_counts[base_key] = duplicate_base_counts.get(base_key, 0) + 1
    duplicate_base_ordinals: dict[tuple[Any, ...], int] = {}
    for run in runs:
        base_key = run.get("base_key", run["key"][:3])
        if duplicate_base_counts.get(base_key, 0) > 1:
            ordinal = duplicate_base_ordinals.get(base_key, 0) + 1
            duplicate_base_ordinals[base_key] = ordinal
            run["segment_label_suffix"] = f" - Teilgruppe {ordinal}"
    matched[:] = [item for run in runs for item in run["items"]]

    if not create_separators:
        # The option controls only separator rows/folders. The hierarchical
        # requirement order above remains active when visual separators are off.
        lines = [
            ("+" if item.get("enabled") else "-") + str(item.get("targetName") or "")
            for item in reversed(matched)
        ]
        return lines, [], []

    # Explicit before/after successors have numbered rule headings. Ordinary
    # mods keep the plain level heading; rule block numbers restart per level.
    pane_lines: list[str] = []
    separator_details: list[dict[str, Any]] = []
    created_paths: list[Path] = []
    try:
        for run in runs:
            key = run["key"]
            label = str(run["label"])
            if run["level"] is not None:
                level = int(run["level"])
                block_value = run.get("block")
                if isinstance(block_value, int):
                    label = f"Vortex Requires - Ebene {level} (Vortex-Regel-Block {block_value})"
                else:
                    label = "Ebene 1 (Grundlagen)" if level == 1 else f"Ebene {level}"
            elif isinstance(run.get("block"), int):
                label = (
                    "Vortex Requires - Mods ohne requires "
                    f"(Vortex-Regel-Block {int(run['block'])})"
                )
            label += str(run.get("segment_label_suffix") or "")
            # Keep the internal folder name short enough for Windows paths.
            base_name = _safe_mo2_mod_folder_name(label)[:168].rstrip(" .")
            internal_name = base_name + "_separator"
            candidate = mods_dir / internal_name
            suffix = 2
            while candidate.exists() or candidate.is_symlink():
                # Reuse an existing native separator folder, but never reuse a
                # file or reparse point with the same name.
                if candidate.is_dir() and not candidate.is_symlink():
                    break
                internal_name = f"{base_name} (Bridge {suffix})_separator"
                candidate = mods_dir / internal_name
                suffix += 1
            if not candidate.exists() and not candidate.is_symlink():
                candidate.mkdir(parents=False, exist_ok=False)
                created_paths.append(candidate)
            # The plus marker is essential: '*' would mean a foreign mod, not
            # a MO2 separator. Place it before the group's mods in pane order.
            pane_lines.append("+" + internal_name)
            for item in run["items"]:
                marker = "+" if item.get("enabled") else "-"
                pane_lines.append(marker + str(item.get("targetName") or ""))
            separator_details.append({
                "label": label,
                "folderName": internal_name,
                "level": run["level"],
                "modCount": len(run["items"]),
                "reusedExistingFolder": candidate not in created_paths,
            })
    except Exception:
        for path in reversed(created_paths):
            try:
                if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
                    path.rmdir()
            except OSError:
                pass
        raise
    # modlist.txt is reverse left-pane order; reverse the header+mods sequence
    # as a whole so separators remain immediately above their groups in MO2.
    return list(reversed(pane_lines)), separator_details, created_paths



def _vortex_transfer_trace_identity(record: Any, *, record_key: str | None = None) -> dict[str, Any] | None:
    """Capture comparable Vortex source names and IDs without local paths."""
    if not isinstance(record, dict):
        return None
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    attrs = vortex.get("modAttributes") if isinstance(vortex.get("modAttributes"), dict) else {}
    download = vortex.get("downloadMetadata") if isinstance(vortex.get("downloadMetadata"), dict) else {}
    mod_info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
    download_meta = mod_info.get("meta") if isinstance(mod_info.get("meta"), dict) else {}
    archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    other_identifiers = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
    provenance = vortex.get("provenance") if isinstance(vortex.get("provenance"), dict) else {}
    return {
        "recordId": record.get("id"),
        "recordKey": record_key,
        "name": attrs.get("customFileName") or attrs.get("modName") or record.get("name"),
        "customFileName": attrs.get("customFileName"),
        "modName": attrs.get("modName") or record.get("name"),
        "version": (record.get("version") or attrs.get("version")
                    or download_meta.get("fileVersion")),
        "archiveFileName": (archive.get("fileName") or attrs.get("fileName")
                            or download.get("fileName") or download_meta.get("fileName")),
        "archiveFormat": (archive.get("format") or attrs.get("fileFormat")
                          or (Path(str(archive.get("fileName") or attrs.get("fileName") or "")).suffix.lstrip(".") or None)),
        "nexusModId": identifiers.get("nexusModId") or attrs.get("modId"),
        "nexusFileId": identifiers.get("nexusFileId") or attrs.get("fileId"),
        "vortexModKey": (vortex.get("vortexModKey") or provenance.get("vortexModKey")
                         or other_identifiers.get("vortexModKey") or other_identifiers.get("modId")
                         or record.get("vortexModKey") or record_key),
        "allIdentifiers": deepcopy(identifiers),
        "selectedVortexAttributes": {
            key: deepcopy(attrs.get(key)) for key in (
                "customFileName", "modName", "name", "logicalFileName", "version",
                "fileName", "fileFormat", "modId", "fileId",
            ) if attrs.get(key) is not None
        },
    }


def _first_alphabetical_active_vortex_sample(
    profile_entries: list[dict[str, Any]], mods_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Choose the alphabetically first active source-profile mod by customFileName."""
    candidates: list[tuple[str, str, int, dict[str, Any], dict[str, Any]]] = []
    for index, entry in enumerate(profile_entries):
        if not isinstance(entry, dict) or entry.get("enabled") is False:
            continue
        mod_ref = str(entry.get("modRef") or "")
        record = mods_by_id.get(mod_ref)
        if not isinstance(record, dict):
            continue
        identity = _vortex_transfer_trace_identity(record, record_key=mod_ref) or {}
        sort_name = str(identity.get("customFileName") or identity.get("name") or mod_ref)
        candidates.append((sort_name.casefold(), mod_ref.casefold(), index, entry, identity))
    if not candidates:
        return None
    _sort_name, _sort_ref, index, entry, identity = min(candidates, key=lambda item: (item[0], item[1]))
    return {
        "profileEntryIndex": index,
        "modRef": str(entry.get("modRef") or ""),
        "sortName": str(identity.get("customFileName") or identity.get("name") or entry.get("modRef") or ""),
        "sourceIdentity": identity,
        "enabled": entry.get("enabled"),
        "priority": entry.get("priority"),
        "activeStatusInferredFromProfileMembership": entry.get("enabled") is None,
        "matchingAttempts": [],
    }


def _find_mo2_archive_for_matching(
    archive_name: Any, downloads_dir: str | Path | None, *, context: ModMatchingContext | None = None,
) -> Path | None:
    """Resolve one MO2 download archive for both size and hash matching.

    Prefer a direct child in the configured downloads directory. If MO2 keeps
    downloads in nested folders, a basename is accepted only when it resolves
    to exactly one safe regular file. The same context cache is shared by the
    size and hash IDs so they cannot accidentally inspect different copies.
    """
    name = str(archive_name or "").strip().replace("\\", "/")
    if not name or Path(name).name != name or not downloads_dir:
        return None
    root = Path(downloads_dir).expanduser()
    direct_path = root / name
    try:
        if (direct_path.is_file() and not direct_path.is_symlink()
                and not _path_has_symlink_component(direct_path)):
            return direct_path

        cache = getattr(context, "_mvtb_archive_path_index", None) if context is not None else None
        if cache is None:
            index: dict[str, list[Path]] = {}
            if root.is_dir() and not root.is_symlink() and not _path_has_symlink_component(root):
                for current, directory_names, file_names in os.walk(root, topdown=True, followlinks=False):
                    current_path = Path(current)
                    directory_names[:] = [
                        child for child in directory_names
                        if not (current_path / child).is_symlink()
                        and not getattr(current_path / child, "is_junction", lambda: False)()
                    ]
                    for file_name in file_names:
                        candidate = current_path / file_name
                        try:
                            if (candidate.is_file() and not candidate.is_symlink()
                                    and not _path_has_symlink_component(candidate)):
                                index.setdefault(candidate.name.casefold(), []).append(candidate)
                        except (OSError, RuntimeError, ValueError):
                            continue
            cache = index
            if context is not None:
                setattr(context, "_mvtb_archive_path_index", cache)
        matches = cache.get(name.casefold(), []) if isinstance(cache, dict) else []
        return matches[0] if len(matches) == 1 else None
    except (OSError, RuntimeError, ValueError):
        return None


def _matching_archive_hash_for_mo2(
    archive_name: Any, downloads_dir: str | Path | None, *, context: ModMatchingContext | None = None,
) -> str | None:
    """Return a stored or freshly calculated Wabbajack xxHash64 archive hash."""
    archive_path = _find_mo2_archive_for_matching(archive_name, downloads_dir, context=context)
    if archive_path is None:
        return None
    try:
        from .wabbajack import xxhash64_file_base64
        return xxhash64_file_base64(archive_path)
    except (OSError, RuntimeError, ValueError):
        return None


def _matching_archive_size_for_mo2(
    archive_name: Any, downloads_dir: str | Path | None, *, context: ModMatchingContext | None = None,
) -> int | None:
    """Return exact archive bytes using the same unique path resolver as hash matching."""
    archive_path = _find_mo2_archive_for_matching(archive_name, downloads_dir, context=context)
    if archive_path is None:
        return None
    try:
        return int(archive_path.stat().st_size)
    except (OSError, RuntimeError, ValueError):
        return None


def _add_mo2_target_to_matching_context(
    context: ModMatchingContext, folder: Path, ini: configparser.ConfigParser,
    *, downloads_dir: str | Path | None = None,
) -> None:
    """Index one MO2 folder using the same fields as the ordinary matcher."""
    general = ini["General"] if ini.has_section("General") else None
    custom = _metadata_section(ini)
    name_aliases = [folder.name]
    for alias in (
        _get(custom, "sourcefoldername"), _get(custom, "customfilename"), _get(custom, "modname"),
    ):
        if alias and str(alias).strip() and str(alias).strip().casefold() not in {value.casefold() for value in name_aliases}:
            name_aliases.append(str(alias).strip())
    archive_file_name = (_get(general, "installationfile", "archive", "archivefile", "filename")
                         or _get(custom, "archivename", "installationfile", "filename"))
    archive_hash = (_get(custom, "archivehash")
                    or (_matching_archive_hash_for_mo2(archive_file_name, downloads_dir, context=context)
                        if any("archive_hash" in row for row in context.rows) else None))
    archive_file_size = (
        _matching_archive_size_for_mo2(archive_file_name, downloads_dir, context=context)
        if any("archive_file_size" in row for row in context.rows) else None
    )
    context.add_target(folder.name, (folder, ini), name_aliases=name_aliases, version=_get(general, 'version') or _get(custom, 'version'), archive_hash=archive_hash, archive_file_metadata={'fileName': archive_file_name, 'format': Path(str(archive_file_name)).suffix.lstrip('.') if archive_file_name else None, 'sizeBytes': archive_file_size}, nexus_mod_id=_get(general, 'modid', 'nexusmodid') if _get(general, 'modid', 'nexusmodid') is not None else _get(custom, 'nexusmodid', 'modid'), file_id=_get(custom, 'nexusfileid', 'fileid') or _get(general, 'fileid'), field_sources={'name': 'MO2 mod folder name', 'version': 'MO2 [General].version or [Bridge Metadata].version', 'archive_filename': 'MO2 [General].installationFile/archive or [Bridge Metadata].archiveName', 'archive_hash': 'MO2 [Bridge Metadata].archiveHash or hashed file in configured downloads directory', 'archive_file_size': 'exact file size from configured MO2 downloads directory', 'nexus_mod_id': 'MO2 [General].modid or [Bridge Metadata].nexusModId', 'file_id': 'MO2 [Bridge Metadata].nexusFileId or [General].fileid'})


def _add_vortex_to_mo2_target_catalog_entry_to_matching_context(
    context: ModMatchingContext, catalog_entry: dict[str, Any],
    folder: Path, ini: configparser.ConfigParser,
    *, downloads_dir: str | Path | None = None,
) -> None:
    """Index an MO2 destination using the already captured mapping-table row.

    The catalog snapshot is the data source for all six matcher fields; the
    live folder/INI pair is retained only as the selected target payload.
    """
    identity = catalog_entry.get("identity") if isinstance(catalog_entry.get("identity"), dict) else {}
    name_aliases: list[str] = []
    for value in (
        catalog_entry.get("folderName"), identity.get("name"),
        identity.get("customFileName"), identity.get("modName"),
    ):
        text_value = str(value or "").strip()
        if text_value and text_value.casefold() not in {item.casefold() for item in name_aliases}:
            name_aliases.append(text_value)
    archive_file_name = identity.get("archiveFileName")
    archive_file_size = (
        identity.get("archiveFileSizeBytes")
        if identity.get("archiveFileSizeBytes") is not None else
        (_matching_archive_size_for_mo2(archive_file_name, downloads_dir, context=context)
         if archive_file_name and any("archive_file_size" in row for row in context.rows) else None)
    )
    archive_file_metadata = {
        "fileName": archive_file_name,
        "format": Path(str(archive_file_name)).suffix.lstrip(".") if archive_file_name else None,
        "sizeBytes": archive_file_size,
    }
    context.add_target(
        str(catalog_entry.get("folderName") or folder.name), (folder, ini),
        name_aliases=name_aliases or [folder.name],
        version=identity.get("version"),
        archive_file_metadata=archive_file_metadata,
        archive_hash=(identity.get("archiveHash") or _get(_metadata_section(ini), "archivehash")
                      or (_matching_archive_hash_for_mo2(archive_file_name, downloads_dir, context=context)
                          if any("archive_hash" in row for row in context.rows) else None)),
        nexus_mod_id=identity.get("nexusModId"),
        file_id=identity.get("nexusFileId"),
        field_sources={
            "name": "Vortex -> MO2 Mod Mapping targetCatalog.folderName / identity aliases",
            "version": "Vortex -> MO2 Mod Mapping targetCatalog.identity.version",
            "archive_filename": "Vortex -> MO2 Mod Mapping targetCatalog.identity.archiveFileName",
            "archive_hash": "MO2 Bridge Metadata or configured downloads archive hash",
            "archive_file_size": "MO2 configured downloads file size or transfer mapping snapshot",
            "nexus_mod_id": "Vortex -> MO2 Mod Mapping targetCatalog.identity.nexusModId",
            "file_id": "Vortex -> MO2 Mod Mapping targetCatalog.identity.nexusFileId",
        },
    )


def _normalise_mo2_fomod_candidate(candidate: Any) -> tuple[Path, configparser.ConfigParser] | None:
    """Unwrap ModMatchingContext candidate rows into their actual MO2 payload.

    ``find_candidates_across_rows`` returns ``(target_key, payload)`` while an
    MO2 target payload is itself ``(folder_path, ConfigParser)``. Keep this
    adapter explicit so a target key is never mistaken for a folder and the
    nested payload tuple is never mistaken for a ConfigParser.
    """
    if not isinstance(candidate, (tuple, list)) or len(candidate) != 2:
        return None
    target_key, payload = candidate
    if isinstance(payload, (tuple, list)) and len(payload) == 2:
        folder_value, ini_value = payload
    elif isinstance(payload, configparser.ConfigParser):
        folder_value, ini_value = target_key, payload
    else:
        return None
    if not isinstance(folder_value, (str, Path)) or not isinstance(ini_value, configparser.ConfigParser):
        return None
    try:
        folder = Path(folder_value).expanduser()
    except (TypeError, ValueError, OSError):
        return None
    return folder, ini_value


def _mo2_target_archive(
    candidate_ini: configparser.ConfigParser, downloads_dir: str | Path | None,
    matching_context: ModMatchingContext | None,
) -> Path | None:
    """Find the download archive an installed MO2 mod was made from."""
    general = candidate_ini["General"] if candidate_ini.has_section("General") else None
    archive_name = (
        _get(general, "installationfile", "archive", "archivefile", "filename")
        or _get(_metadata_section(candidate_ini), "archivename", "installationfile", "filename")
    )
    return _find_mo2_archive_for_matching(
        archive_name, downloads_dir, context=matching_context,
    ) if archive_name else None


def _mo2_target_fomod_for_matching(
    candidate_folder: Path, candidate_ini: configparser.ConfigParser,
    downloads_dir: str | Path | None, logger: logging.Logger,
    *, matching_context: ModMatchingContext | None = None,
    require_module_config_identity: bool = False,
) -> dict[str, Any] | None:
    """Read exact target FOMOD data, reconstructing only from its linked archive.

    A saved per-install selection is preferred and avoids archive inspection.
    If the target has no complete saved selection, resolve its own
    ``installationFile`` in the configured MO2 downloads directory and compare
    the installed folder against that exact archive. Filename-only ambiguity,
    missing files and incomplete reconstruction stay unknown rather than being
    treated as a mismatch.
    """
    try:
        saved = _mo2_fomod_from_ini(candidate_ini, logger, candidate_folder.name)
    except Exception as exc:
        logger.warning("Could not read saved target FOMOD data for %s: %s", candidate_folder, exc)
        saved = None
    saved_is_complete = (
        isinstance(saved, dict)
        and str(saved.get("selectionState") or "").casefold() in {"known", "complete"}
    )
    if saved_is_complete and not require_module_config_identity:
        return saved

    archive_path = _mo2_target_archive(candidate_ini, downloads_dir, matching_context)
    if archive_path is None:
        return saved
    if saved_is_complete and require_module_config_identity:
        try:
            from .fomod_reconstruction import read_fomod_module_config_identity
            identity = read_fomod_module_config_identity(archive_path, logger)
            enriched = deepcopy(saved)
            enriched.update(identity)
            return enriched
        except OperationCancelled:
            raise
        except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
            logger.warning("Could not verify target ModuleConfig.xml identity for %s: %s", candidate_folder, exc)
            return saved
    try:
        # The target profile is created only after this pre-install matching
        # pass. Do not borrow the Vortex source game's Data directory or a
        # different MO2 profile as target Runtime Context. Saved target choices
        # and archive/file evidence remain usable; external dependencies stay
        # Unknown until the actual target profile exists.
        reconstructed = _mo2_fomod_from_ini(
            candidate_ini, logger, candidate_folder.name,
            mod_dir=candidate_folder, archive_path=archive_path,
        )
    except OperationCancelled:
        raise
    except Exception as exc:
        logger.warning("Could not reconstruct target FOMOD data for %s from %s: %s",
                       candidate_folder, archive_path.name, exc)
        return saved
    if isinstance(reconstructed, dict):
        return reconstructed
    return saved


def _mo2_target_has_choice(
    source_fomod: dict[str, Any], candidate_folder: Path, candidate_ini: configparser.ConfigParser,
    downloads_dir: str | Path | None, logger: logging.Logger, matching_context: ModMatchingContext,
) -> bool:
    """True if a target without saved choice holds exactly the files of the source choice.

    Files copied from Vortex follow its overwrite order. A reconstruction, which
    uses the order of MO2, can find another choice for them.
    """
    from .fomod_install_check import folder_has_choice
    from .fomod_reconstruction import read_fomod_module_config_identity

    payload = source_fomod.get("rawMO2Selection")
    if not isinstance(payload, dict) or not isinstance(payload.get("steps"), list):
        return False
    try:
        saved = _mo2_fomod_from_ini(candidate_ini, logger, candidate_folder.name)
        if isinstance(saved, dict) and str(saved.get("selectionState") or "").casefold() in {"known", "complete"}:
            return False
        archive_name = (_get(candidate_ini["General"], "installationfile")
                        if candidate_ini.has_section("General") else None)
        archive = _find_mo2_archive_for_matching(
            archive_name, downloads_dir, context=matching_context) if archive_name else None
        if archive is None:
            return False
        expected = source_fomod.get("moduleConfigSha256")
        if expected and read_fomod_module_config_identity(archive, logger).get("moduleConfigSha256") != expected:
            return False
        return folder_has_choice(payload, archive, candidate_folder)
    except OperationCancelled:
        raise
    except Exception as exc:  # the ordinary comparison result stays in force
        logger.warning("Could not compare the files of %s with the source FOMOD choice: %s", candidate_folder, exc)
        return False


def _capture_vortex_to_mo2_match_attempt(
    sample: dict[str, Any] | None, mod_ref: str, context: ModMatchingContext,
    target: Path | None, strategy: str, *, stage: str,
) -> None:
    """Snapshot the actual all-configured-rows matcher return/state for one sample."""
    if not isinstance(sample, dict) or str(sample.get("modRef") or "") != str(mod_ref):
        return
    actual_candidates = []
    for key, payload in context.last_candidate_result:
        folder_name = None
        target_identity = None
        if isinstance(payload, tuple) and len(payload) >= 2 and isinstance(payload[0], Path):
            folder_name = payload[0].name
            target_ini = payload[1]
            if isinstance(target_ini, configparser.ConfigParser):
                target_identity = _mo2_transfer_trace_identity(payload[0], target_ini)
        actual_candidates.append({
            "targetKey": str(key),
            "targetFolderName": folder_name,
            "targetIdentity": target_identity,
        })
    sample.setdefault("matchingAttempts", []).append({
        "stage": stage,
        "matchingRows": deepcopy(context.rows),
        "matchingFunction": "ModMatchingContext.find_candidates_across_rows(record)",
        "matchingInputVariable": "record",
        "matchingContextVariable": "matching_context",
        "matchingTargetCatalogCount": context.target_count,
        "matchingReturnVariable": "candidates",
        "matchingReturnValue": actual_candidates,
        "matchingWrapperReturn": {
            "targetFolderName": target.name if target else None,
            "strategy": strategy,
        },
        "functionState": {
            "last_outcome": context.last_outcome,
            "last_match_row": context.last_match_row,
            "last_match_filters": deepcopy(context.last_match_filters),
            "last_ambiguous": context.last_ambiguous,
            "last_identity_resolution": context.last_identity_resolution,
            "last_identity_disambiguation": deepcopy(context.last_identity_disambiguation),
            "last_row_diagnostics": deepcopy(context.last_row_diagnostics),
            "last_candidate_diagnostics": deepcopy(context.last_candidate_diagnostics),
        },
    })


def _mo2_transfer_trace_identity(folder: Path, ini: configparser.ConfigParser) -> dict[str, Any]:
    """Read back MO2's actual post-transfer identity and relevant IDs from meta.ini."""
    general = ini["General"] if ini.has_section("General") else None
    custom = _metadata_section(ini)
    relevant_keys = {
        "modid", "nexusmodid", "fileid", "nexusfileid", "vortexmodkey",
        "version", "installationfile", "archivename", "archivehash", "customfilename",
        "modname", "sourcemanager", "sourcefoldername",
    }
    sections: dict[str, dict[str, str]] = {}
    for section_name in ini.sections():
        values = {
            str(key): str(value) for key, value in ini[section_name].items()
            if str(key).casefold() in relevant_keys and str(value).strip()
        }
        if values:
            sections[section_name] = values
    return {
        "modFolderName": folder.name,
        "name": _get(custom, "sourcefoldername", "customfilename", "modname") or folder.name,
        "customFileName": _get(custom, "customfilename"),
        "modName": _get(custom, "modname") or folder.name,
        "version": _get(general, "version") or _get(custom, "version"),
        "archiveFileName": _get(general, "installationfile") or _get(custom, "archivename"),
        "archiveHash": _get(custom, "archivehash"),
        "nexusModId": _get(general, "modid", "nexusmodid"),
        "nexusFileId": _get(general, "fileid") or _get(custom, "nexusfileid", "fileid"),
        "vortexModKey": _get(custom, "vortexmodkey"),
        "allRelevantMetaIniValues": sections,
    }


def _vortex_to_mo2_mapping_source(
    record: dict[str, Any] | None, mod_ref: str, profile_entry: dict[str, Any],
    *, game_id: Any = None, source_folder: Path | None = None,
) -> dict[str, Any]:
    """Capture the complete transfer-relevant Vortex source identity once.

    The mapping artifact intentionally keeps the full native identifier,
    Vortex attribute, provenance, dependency and category payloads. The
    matching decision itself still consumes only ModMatchingContext's six
    configured fields; richer metadata is audit/output data, never a hidden
    matching fallback.
    """
    if not isinstance(record, dict):
        return {
            "recordId": mod_ref or None,
            "name": None,
            "gameId": str(game_id or "") or None,
            "sourceRecordAvailable": False,
            "profileMembership": {
                "enabled": profile_entry.get("enabled"),
                "priority": profile_entry.get("priority"),
            },
        }
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
    # Keep the source mapping/matching snapshot free of the local folder's
    # display-only [v...] tag.  Archive filenames and all identifiers remain
    # byte-for-byte unchanged in this deep-copied record.
    source_record_snapshot = strip_mod_name_version_suffix_fields(deepcopy(record))
    source_identity = _vortex_transfer_trace_identity(source_record_snapshot, record_key=mod_ref) or {}
    source_identity.update({
        "gameId": record.get("gameId") or identifiers.get("gameId") or game_id,
        "sourceRecordAvailable": True,
        "sourceRecordSnapshot": source_record_snapshot,
        "archive": deepcopy(archive),
        "archiveFormat": (archive.get("format") or source_identity.get("archiveFormat") or None),
        "allIdentifiers": deepcopy(identifiers),
        "allVortexExtensionData": deepcopy(vortex),
        "sourceCategories": deepcopy(record.get("categories") if isinstance(record.get("categories"), list) else []),
        "sourceModType": deepcopy(record.get("modType")),
        "sourceSource": deepcopy(record.get("source") if isinstance(record.get("source"), dict) else {}),
        "sourceFomod": deepcopy(record.get("fomod") if isinstance(record.get("fomod"), dict) else None),
        "sourceNexusModPageRequirements": deepcopy(record.get("nexusModPageRequirements")),
        "sourceNexusFileRequirements": deepcopy(record.get("nexusFileRequirements")),
        "sourcePluginMasterDependencies": deepcopy(record.get("pluginMasterDependencies")),
        "sourceFolderPath": str(source_folder) if source_folder is not None else None,
        "profileMembership": {
            "enabled": profile_entry.get("enabled"),
            "priority": profile_entry.get("priority"),
            "enabledTime": profile_entry.get("enabledTime"),
            "profileEntry": deepcopy(profile_entry),
        },
    })
    return source_identity


def _vortex_to_mo2_mapping_target(
    folder: Path, ini: configparser.ConfigParser, *, target_kind: str,
) -> dict[str, Any]:
    """Read the destination's complete relevant MO2 identity for the map."""
    identity = _mo2_transfer_trace_identity(folder, ini)
    return {
        "manager": "MO2",
        "folderName": folder.name,
        "folderPath": str(folder),
        "targetKind": target_kind,
        "identity": identity,
        "allRelevantMetaIniValues": deepcopy(identity.get("allRelevantMetaIniValues") or {}),
    }


def _vortex_to_mo2_candidate_details(
    candidates: list[tuple[str, Any]],
) -> list[dict[str, Any]]:
    """Describe every returned matching candidate without deciding a match."""
    details: list[dict[str, Any]] = []
    for candidate_key, payload in candidates:
        item: dict[str, Any] = {"targetKey": str(candidate_key), "targetType": "unknown"}
        if isinstance(payload, tuple) and len(payload) >= 2:
            folder, ini = payload[0], payload[1]
            if isinstance(folder, Path) and isinstance(ini, configparser.ConfigParser):
                item.update({
                    "targetType": "mo2_mod_folder",
                    "folderName": folder.name,
                    "folderPath": str(folder),
                    "identity": _mo2_transfer_trace_identity(folder, ini),
                })
        elif isinstance(payload, dict):
            item["candidatePayload"] = deepcopy(payload)
        details.append(item)
    return details


def _new_vortex_to_mo2_mapping_entry(
    mod_ref: str, record: dict[str, Any] | None, profile_entry: dict[str, Any],
    *, game_id: Any, source_folder: Path | None = None,
    matching_rows: list[list[str]] | None = None,
) -> dict[str, Any]:
    """Create one source row before matching or transfer side effects begin."""
    source = _vortex_to_mo2_mapping_source(
        record, mod_ref, profile_entry, game_id=game_id, source_folder=source_folder,
    )
    return {
        "sourceRef": str(mod_ref),
        "source": source,
        "matching": {
            "method": "ModMatchingContext.find_candidates_across_rows",
            "identityStrategy": ["configured_mod_matching_rows_only"],
            "matchingRows": deepcopy(matching_rows or []),
            "rowLogic": "OR across all configured rows",
            "filterLogicWithinRow": "AND",
            "automaticIdentityShortcut": False,
            "status": "not_evaluated",
            "outcome": "not_evaluated",
            "matchedRow": None,
            "matchedFilters": [],
            "ambiguous": False,
            "candidateCount": 0,
            "candidateDetails": [],
            "rowDiagnostics": [],
            "sourceMatchingFields": {},
            "targetCatalogFieldCoverage": {},
        },
        "target": None,
        "transfer": {"status": "pending", "matchedEntry": None},
        "status": "pending",
    }


def _capture_vortex_to_mo2_mapping_match(
    mapping_entry: dict[str, Any], context: ModMatchingContext,
    candidates: list[tuple[str, Any]], *, outcome_status: str,
) -> None:
    """Freeze one actual ModMatchingContext decision into its source map row."""
    snapshot = context.diagnostic_snapshot()
    mapping = mapping_entry.setdefault("matching", {})
    mapping.update({
        "method": "ModMatchingContext.find_candidates_across_rows",
        "identityStrategy": ["configured_mod_matching_rows_only"],
        "matchingRows": deepcopy(context.rows),
        "rowLogic": "OR across all configured rows",
        "filterLogicWithinRow": "AND",
        "automaticIdentityShortcut": False,
        "status": outcome_status,
        "outcome": snapshot.get("lastOutcome") or context.last_outcome,
        "matchedRow": snapshot.get("matchedRow"),
        "matchedFilters": deepcopy(snapshot.get("matchedFilters") or []),
        "ambiguous": bool(snapshot.get("ambiguous")),
        "candidateCount": len(candidates),
        "candidateKeys": [str(key) for key, _payload in candidates],
        "candidateDetails": _vortex_to_mo2_candidate_details(candidates),
        "identityResolution": snapshot.get("identityResolution"),
        "identityDisambiguation": deepcopy(snapshot.get("identityDisambiguation")),
        "rowDiagnostics": deepcopy(snapshot.get("rowDiagnostics") or []),
        "sourceMatchingFields": deepcopy(snapshot.get("sourceFields") or {}),
        "targetCatalogFieldCoverage": deepcopy(snapshot.get("targetCatalogFieldCoverage") or {}),
        "matchingFieldOrder": deepcopy(snapshot.get("matchingFieldOrder") or []),
    })


def _vortex_to_mo2_mapping_csv_row(entry: dict[str, Any]) -> dict[str, Any]:
    """Flatten source, matcher diagnostics and MO2 destination into one CSV row."""
    source = entry.get("source") if isinstance(entry.get("source"), dict) else {}
    matching = entry.get("matching") if isinstance(entry.get("matching"), dict) else {}
    target = entry.get("target") if isinstance(entry.get("target"), dict) else {}
    identity = target.get("identity") if isinstance(target.get("identity"), dict) else {}
    identifiers = source.get("allIdentifiers") if isinstance(source.get("allIdentifiers"), dict) else {}
    profile = source.get("profileMembership") if isinstance(source.get("profileMembership"), dict) else {}
    def cell(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str) if value is not None else ""
    return {
        "source_mod_ref": entry.get("sourceRef"),
        "source_name": source.get("name"),
        "source_custom_file_name": source.get("customFileName"),
        "source_mod_name": source.get("modName"),
        "source_version": source.get("version"),
        "source_archive_file_name": source.get("archiveFileName"),
        "source_archive_format": source.get("archiveFormat"),
        "source_folder_path": source.get("sourceFolderPath"),
        "source_record_available": source.get("sourceRecordAvailable"),
        "source_record_snapshot_json": cell(source.get("sourceRecordSnapshot")),
        "source_game_id": source.get("gameId"),
        "source_nexus_mod_id": source.get("nexusModId") or identifiers.get("nexusModId"),
        "source_nexus_file_id": source.get("nexusFileId") or identifiers.get("nexusFileId"),
        "source_vortex_mod_key": source.get("vortexModKey"),
        "source_profile_enabled": profile.get("enabled"),
        "source_profile_priority": profile.get("priority"),
        "source_profile_entry_index": source.get("profileEntryIndex"),
        "source_profile_name": source.get("sourceProfileName"),
        "source_manager": source.get("sourceManager"),
        "source_all_identifiers_json": cell(identifiers),
        "source_vortex_extension_json": cell(source.get("allVortexExtensionData")),
        "source_categories_json": cell(source.get("sourceCategories")),
        "source_archive_json": cell(source.get("archive")),
        "matching_status": matching.get("status"),
        "matching_outcome": matching.get("outcome"),
        "matching_rows_json": cell(matching.get("matchingRows")),
        "matching_source_fields_json": cell(matching.get("sourceMatchingFields")),
        "matching_matched_row": matching.get("matchedRow"),
        "matching_matched_filters_json": cell(matching.get("matchedFilters")),
        "matching_ambiguous": matching.get("ambiguous"),
        "matching_candidate_count": matching.get("candidateCount"),
        "matching_candidate_keys_json": cell(matching.get("candidateKeys")),
        "matching_candidate_details_json": cell(matching.get("candidateDetails")),
        "matching_row_diagnostics_json": cell(matching.get("rowDiagnostics")),
        "matching_existing_target_comparison_json": cell(matching.get("existingTargetComparison")),
        "matching_identity_resolution": matching.get("identityResolution"),
        "target_mo2_folder_name": target.get("folderName"),
        "target_mo2_folder_path": target.get("folderPath"),
        "target_mo2_kind": target.get("targetKind"),
        "target_version": identity.get("version"),
        "target_archive_file_name": identity.get("archiveFileName"),
        "target_nexus_mod_id": identity.get("nexusModId"),
        "target_nexus_file_id": identity.get("nexusFileId"),
        "target_vortex_mod_key": identity.get("vortexModKey"),
        "target_all_meta_ini_json": cell(target.get("allRelevantMetaIniValues")),
        "transfer_status": (entry.get("transfer") or {}).get("status"),
        "transfer_matched_entry_json": cell((entry.get("transfer") or {}).get("matchedEntry")),
        "transfer_metadata_application_json": cell((entry.get("transfer") or {}).get("metadataApplication")),
        "transfer_archive_state_json": cell((entry.get("transfer") or {}).get("archiveState")),
        "transfer_profile_membership_json": cell((entry.get("transfer") or {}).get("targetProfileMembership")),
        "transfer_priority_order_index": (entry.get("transfer") or {}).get("finalPriorityOrderIndex"),
        "transfer_priority_order_reason_json": cell((entry.get("transfer") or {}).get("priorityOrderReason")),
        "transfer_copy_stats_json": cell((entry.get("transfer") or {}).get("copyStats")),
        "mapping_status": entry.get("status"),
    }


def _find_vortex_to_mo2_mapping_run_directory(logger: logging.Logger) -> Path | None:
    explicit = getattr(logger, "_mvtb_run_dir", None)
    if explicit:
        try:
            candidate = Path(explicit)
            if candidate.is_dir():
                return candidate
        except (OSError, TypeError, ValueError):
            pass
    for handler in getattr(logger, "handlers", ()):
        if not isinstance(handler, logging.FileHandler):
            continue
        try:
            path = Path(handler.baseFilename)
            if path.name.casefold() in {"transfer.log", "application.log", "debug.log"} and path.parent.is_dir():
                return path.parent
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
    return None


def _write_vortex_to_mo2_mod_mapping_files(
    mapping_table: list[dict[str, Any]], summary: dict[str, Any],
    game_id: Any, logger: logging.Logger, *,
    target_catalog: list[dict[str, Any]] | None = None,
) -> dict[str, str]:
    """Write the reverse-direction mapping table beside this transfer's logs."""
    run_dir = _find_vortex_to_mo2_mapping_run_directory(logger)
    if run_dir is None:
        logger.debug("Vortex -> MO2 Mod Mapping export skipped because no per-run file logger is attached")
        return {}
    display_mapping_table = strip_mod_name_version_suffix_fields(deepcopy(mapping_table))
    display_target_catalog = strip_mod_name_version_suffix_fields(deepcopy(target_catalog or []))
    document = {
        "schemaVersion": 1,
        "application": "MO2 Vortex Transfer Bridge",
        "applicationVersion": APP_VERSION,
        "direction": "Vortex -> MO2",
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "gameId": str(game_id or ""),
        "matchingRows": deepcopy(summary.get("matchingRows") or []),
        "summary": deepcopy(summary),
        "targetCatalog": display_target_catalog,
        "mappingTable": display_mapping_table,
        "fieldNotes": {
            "source.allIdentifiers": "All source identifiers from the Vortex export are retained; they are descriptive/provenance data unless the user selected the corresponding Mod Matching field.",
            "matching": "ModMatchingContext.find_candidates_across_rows consumes the sourceRecordSnapshot inside the source mapping row and the pre-match targetCatalog snapshot. It is the only authority for selecting an existing MO2 folder. Filters inside each configured row are AND; all configured rows are OR alternatives. No automatic game/file identity shortcut is used.",
            "source": "Contains the complete native source record snapshot plus extracted Vortex mod identity, archive, IDs, Vortex extension/provenance/rule/dependency metadata and selected profile membership information available in the transfer bundle.",
            "targetCatalog": "Read-only snapshot of every eligible MO2 mod folder indexed before matching; this is the destination catalog evaluated by the configured Mod Matching rows.",
            "target.folderPath": "The exact MO2 folder selected by the central mapping table or newly created for this source record after no configured existing-target match. Identity fields are refreshed after metadata application.",
            "transfer": "Contains the single source-to-target mapping projection consumed by existing order, rule, archive-state and profile-writing functions, plus metadata/archive/profile read-back results.",
        },
    }
    document = sanitize_diagnostic_value(document)
    json_path = run_dir / "Mod Mapping.json"
    csv_path = run_dir / "Mod Mapping.csv"
    written: dict[str, str] = {}
    try:
        temporary = json_path.with_suffix(json_path.suffix + ".tmp")
        temporary.write_text(json.dumps(document, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        os.replace(temporary, json_path)
        written["json"] = str(json_path)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Could not write Vortex -> MO2 Mod Mapping JSON artifact: %s", exc)
    try:
        temporary = csv_path.with_suffix(csv_path.suffix + ".tmp")
        rows = [sanitize_diagnostic_value(_vortex_to_mo2_mapping_csv_row(strip_mod_name_version_suffix_fields(deepcopy(item))))
                for item in mapping_table if isinstance(item, dict)]
        fieldnames = list(rows[0]) if rows else list(_vortex_to_mo2_mapping_csv_row({}).keys())
        with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temporary, csv_path)
        written["csv"] = str(csv_path)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Could not write Vortex -> MO2 Mod Mapping CSV artifact: %s", exc)
    if written:
        logger.info(
            "Vortex -> MO2 Mod Mapping artifacts saved: entries=%d mapped=%d JSON=%s CSV=%s",
            len(mapping_table), summary.get("mappedSourceMods", 0),
            written.get("json", "not-written"), written.get("csv", "not-written"),
        )
    return written


def _build_vortex_to_mo2_mapping_summary(
    mapping_table: list[dict[str, Any]], matching_rows: list[list[str]], *,
    initial_target_count: int = 0, final_target_count: int = 0,
) -> dict[str, Any]:
    """Summarize the authoritative Vortex -> MO2 map without re-matching."""
    status_counts: dict[str, int] = {}
    mapped = 0
    evaluated = 0
    ambiguous = 0
    copied = 0
    matched_existing = 0
    direct_root = 0
    for entry in mapping_table:
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status") or "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
        matching = entry.get("matching") if isinstance(entry.get("matching"), dict) else {}
        transfer = entry.get("transfer") if isinstance(entry.get("transfer"), dict) else {}
        if matching.get("status") not in {None, "not_evaluated"}:
            evaluated += 1
        if matching.get("ambiguous"):
            ambiguous += 1
        matched_entry = transfer.get("matchedEntry")
        if isinstance(matched_entry, dict):
            mapped += 1
        if status == "newly_copied_from_source":
            copied += 1
        elif status == "matched_existing_mo2_folder":
            matched_existing += 1
        elif status == "root_mod_installed_directly":
            direct_root += 1
    return {
        "sourceMods": len(mapping_table),
        "mappedSourceMods": mapped,
        "unmappedSourceMods": max(0, len(mapping_table) - mapped),
        "matchingEvaluations": evaluated,
        "ambiguousSourceMods": ambiguous,
        "matchedExistingFolders": matched_existing,
        "newlyCopiedFolders": copied,
        "rootModsInstalledDirectly": direct_root,
        "statusCounts": status_counts,
        "matchingRows": deepcopy(matching_rows),
        "filterLogicWithinRow": "AND",
        "rowLogic": "OR across all configured rows",
        "automaticIdentityShortcut": False,
        "matcherInput": "mappingTable.source.sourceRecordSnapshot + targetCatalog snapshot",
        "initialDestinationModFolders": max(0, int(initial_target_count or 0)),
        "destinationCatalogFoldersAfterTransfer": max(0, int(final_target_count or 0)),
    }


def _mapping_path_key(value: Any) -> str:
    """Canonical case-insensitive path key used only to join recorded results."""
    try:
        return os.path.normcase(os.path.abspath(os.fspath(value))).casefold()
    except (TypeError, ValueError, OSError):
        return str(value or "").casefold()


def _enrich_vortex_to_mo2_mapping_table(
    mapping_by_ref: dict[str, dict[str, Any]], *,
    profile_dir: Path, matched: list[dict[str, Any]], metadata_result: dict[str, Any],
    archive_state_result: dict[str, Any], priority_order_details: dict[str, Any] | None,
    priority_order_basis: str, profile_data_stats: dict[str, Any],
) -> list[dict[str, Any]]:
    """Attach final MO2 read-back, metadata, archive and profile results to map rows."""
    metadata_by_target: dict[str, dict[str, Any]] = {}
    for item in metadata_result.get("items", []) if isinstance(metadata_result, dict) else []:
        if isinstance(item, dict) and item.get("target"):
            metadata_by_target[_mapping_path_key(item.get("target"))] = deepcopy(item)
    archive_by_ref: dict[str, dict[str, Any]] = {}
    for item in archive_state_result.get("items", []) if isinstance(archive_state_result, dict) else []:
        if isinstance(item, dict) and item.get("modRef"):
            archive_by_ref[str(item.get("modRef"))] = deepcopy(item)
    final_order_by_ref = {
        str(item.get("modRef")): index
        for index, item in enumerate(matched, start=1)
        if isinstance(item, dict) and item.get("modRef")
    }
    reason_by_target = {
        str(item.get("targetMod") or "").casefold(): deepcopy(item)
        for item in ((priority_order_details or {}).get("finalPriorityOrderReasons", []))
        if isinstance(item, dict)
    }
    profile_lines: dict[str, dict[str, Any]] = {}
    modlist_path = profile_dir / "modlist.txt"
    try:
        for line in modlist_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            clean = line.strip()
            if len(clean) > 1 and clean[0] in "+-*":
                profile_lines[clean[1:].casefold()] = {
                    "modlistEntry": clean,
                    "enabled": clean[0] == "+",
                    "marker": clean[0],
                }
    except OSError:
        pass

    table: list[dict[str, Any]] = []
    for key, entry in mapping_by_ref.items():
        if not isinstance(entry, dict):
            continue
        transfer = entry.setdefault("transfer", {})
        target = entry.get("target") if isinstance(entry.get("target"), dict) else None
        matched_entry = transfer.get("matchedEntry") if isinstance(transfer.get("matchedEntry"), dict) else None
        if target and target.get("folderPath"):
            target_path = Path(str(target["folderPath"]))
            if target_path.is_dir() and not target_path.is_symlink():
                try:
                    ini = _read_ini(target_path / "meta.ini")
                    refreshed = _vortex_to_mo2_mapping_target(
                        target_path, ini, target_kind=str(target.get("targetKind") or "matched_existing_folder"),
                    )
                    entry["target"] = refreshed
                    target = refreshed
                except (OSError, ValueError, configparser.Error) as exc:
                    target["readbackError"] = str(exc)
            transfer["metadataApplication"] = deepcopy(
                metadata_by_target.get(_mapping_path_key(target_path))
            )
            profile_membership = profile_lines.get(str(target.get("folderName") or "").casefold())
            transfer["targetProfileMembership"] = deepcopy(profile_membership)
        else:
            transfer.setdefault("metadataApplication", None)
            transfer.setdefault("targetProfileMembership", None)
        source_ref = str(entry.get("sourceRef") or "")
        transfer["archiveState"] = deepcopy(archive_by_ref.get(source_ref))
        final_order = final_order_by_ref.get(source_ref)
        transfer["finalPriorityOrderIndex"] = final_order
        transfer["priorityOrderBasis"] = priority_order_basis
        transfer["priorityOrderReason"] = deepcopy(
            reason_by_target.get(str((matched_entry or {}).get("targetName") or "").casefold())
        )
        transfer["profileDataRestore"] = {
            key: value for key, value in profile_data_stats.items()
            if key in {"pluginOrderWritten", "pluginActivationImported", "pluginActivationVerified", "pluginOrderVerified"}
        }
        if matched_entry is not None:
            matched_entry["finalPriorityOrderIndex"] = final_order
            matched_entry["priorityOrderBasis"] = priority_order_basis
            matched_entry["targetFolderPath"] = (target or {}).get("folderPath")
        # Preserve source-profile order in the emitted table even when the
        # operational matched projection was sorted by the Vortex priority graph.
        table.append(entry)
    table.sort(key=lambda item: (
        int(((item.get("source") or {}).get("profileEntryIndex", 0))
            if str(((item.get("source") or {}).get("profileEntryIndex", 0))).isdigit() else 0),
        str(item.get("sourceRef") or "").casefold(),
    ))
    return table


def _log_vortex_to_mo2_transfer_sample(
    logger: logging.Logger, sample: dict[str, Any] | None, *,
    target_root: Path, target_profile_dir: Path, target_profile_name: str,
) -> None:
    """Write one source/intermediate/actual-MO2-readback trace to transfer.log."""
    if not isinstance(sample, dict):
        message = "Transfer sample trace unavailable: no active source-profile mod record exists"
        logger.info(message)
        setattr(logger, "_mvtb_transfer_sample_trace_message", message)
        return
    target_name = str(sample.get("targetFolderName") or "")
    target_identity = None
    target_membership = None
    if target_name:
        target_folder = Path(mo2_instance_paths(target_root)["mods"]) / target_name
        if target_folder.is_dir():
            target_ini = _read_ini(target_folder / "meta.ini")
            target_identity = _mo2_transfer_trace_identity(target_folder, target_ini)
        modlist_path = target_profile_dir / "modlist.txt"
        if modlist_path.is_file():
            for line in modlist_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                clean = line.strip()
                if len(clean) > 1 and clean[1:].casefold() == target_name.casefold() and clean[0] in "+-":
                    target_membership = {"modlistEntry": clean, "enabled": clean[0] == "+"}
                    break
    payload = {
        "sample": "alphabetically_first_active_source_profile_mod",
        "sortName": sample.get("sortName"),
        "sourceLauncher": "VORTEX",
        "sourceProfile": sample.get("sourceProfile"),
        "sourceBeforeTransfer": sample.get("sourceIdentity"),
        "sourceProfileMembership": {
            "variable": f"profile_entries[{sample.get('profileEntryIndex')} ]".replace(" ", ""),
            "modRef": sample.get("modRef"),
            "enabledStatus": sample.get("enabled"),
            "statusInferredFromActiveProfileMembership": sample.get("activeStatusInferredFromProfileMembership", False),
            "sourcePriority": sample.get("priority"),
        },
        "intermediateVariables": {
            "profileEntry": {"variable": f"profile_entries[{sample.get('profileEntryIndex')} ]".replace(" ", ""),
                             "value": {"modRef": sample.get("modRef"), "enabled": sample.get("enabled"),
                                       "priority": sample.get("priority")}},
            "sourceRecord": {"variable": f"mods_by_id[{sample.get('modRef')!r}]",
                             "value": sample.get("sourceIdentity")},
            "targetCatalog": {"variable": "target_index / matching_context",
                              "matchingContextTargetCount": ((sample.get("matchingAttempts") or [{}])[-1].get("matchingTargetCatalogCount"))},
            "matchingContext": {"variable": "matching_context",
                                "matchingRows": (sample.get("matchingAttempts") or [{}])[-1].get("matchingRows")},
            "matchingInput": {"variable": "record", "value": sample.get("sourceIdentity")},
            "matchingCall": "_find_mo2_target_by_matching_rows(record, matching_context) -> matching_context.find_candidates_across_rows(record)",
            "matchingAttempts": sample.get("matchingAttempts", []),
            "sourceToTargetMapping": {
                "variable": "mod_mapping_by_ref[mod_ref].transfer.matchedEntry / build_source_to_target_mapping(matched_projection)",
                "sourceModRef": sample.get("modRef"),
                "targetFolderName": target_name or None,
                "strategy": sample.get("matchingStrategy"),
            },
        },
        "targetLauncher": "MOD ORGANIZER 2",
        "targetProfile": target_profile_name,
        "targetAfterTransfer": target_identity,
        "targetProfileMembershipAfterTransfer": target_membership,
        "targetFoundAfterTransfer": target_identity is not None,
        "verificationPhase": "MO2 meta.ini and generated profile modlist.txt readback after metadata application",
    }
    trace_message = (
        "Transfer sample trace (alphabetically first active source mod): "
        + json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )
    logger.info("%s", trace_message)
    setattr(logger, "_mvtb_transfer_sample_trace_message", trace_message)


def _priority_snapshot_game_matches(snapshot_game: Any, bundle_game: Any) -> bool:
    """Compare MO2 and bundle game identities using shared game aliases.

    MO2 priority snapshots store Nexus domains (for example
    ``skyrimspecialedition``), while Vortex-origin bundles can store Vortex
    internal IDs (for example ``skyrimse``). Those are two identifiers for
    the same game and must not invalidate an otherwise correctly identified
    sidecar. Unknown values retain a conservative case-insensitive exact
    comparison; an empty snapshot identity never matches a non-empty bundle
    identity.
    """
    snapshot_text = str(snapshot_game or "").strip().casefold()
    bundle_text = str(bundle_game or "").strip().casefold()
    if not bundle_text:
        return True
    if not snapshot_text:
        return False
    snapshot_domain = normalize_game_domain(snapshot_text)
    bundle_domain = normalize_game_domain(bundle_text)
    if snapshot_domain and bundle_domain:
        return snapshot_domain == bundle_domain
    return snapshot_text == bundle_text


def _preserved_mo2_priority_for_vortex_record(
    record: dict[str, Any], snapshot: dict[str, Any] | None, snapshot_id: Any,
) -> tuple[int | None, str | None]:
    """Return a verified per-mod priority from one selected MO2 snapshot."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot_id, str):
        return None, None
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex_extension = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    attributes = vortex_extension.get("modAttributes") if isinstance(vortex_extension.get("modAttributes"), dict) else {}
    priority_map = attributes.get("mvtbMo2PrioritySnapshots") if isinstance(attributes.get("mvtbMo2PrioritySnapshots"), dict) else {}
    value = priority_map.get(snapshot_id)
    if not isinstance(value, dict):
        return None, None
    source_order = value.get("sourceOrderIndex")
    pane_order = value.get("paneOrderIndex")
    source_folder = value.get("sourceFolderName")
    if (not isinstance(source_order, int) or isinstance(source_order, bool) or source_order < 0
            or not isinstance(source_folder, str) or not source_folder.strip()
            or source_folder in {".", ".."} or "/" in source_folder or "\\" in source_folder):
        return None, None
    entries = snapshot.get("entries", [])
    matching_entry = next((entry for entry in entries
                           if isinstance(entry, dict)
                           and str(entry.get("name", "")).casefold() == source_folder.casefold()), None)
    if (matching_entry is None or matching_entry.get("marker") not in {"+", "-"}
            or str(matching_entry.get("name", "")).casefold().endswith("_separator")
            or matching_entry.get("kind") == "separator"
            or matching_entry.get("sourceOrderIndex") != source_order):
        return None, None
    expected_pane_order = len(entries) - 1 - source_order
    if not isinstance(pane_order, int) or isinstance(pane_order, bool):
        return None, None
    if (not isinstance(pane_order, int) or isinstance(pane_order, bool)
            or pane_order != expected_pane_order
            or (matching_entry.get("paneOrderIndex") is not None
                and matching_entry.get("paneOrderIndex") != pane_order)):
        return None, None
    return pane_order, source_folder


def _apply_preserved_mo2_priority_order(
    matched: list[dict[str, Any]], snapshot: dict[str, Any] | None,
    snapshot_id: Any, logger: logging.Logger,
) -> tuple[list[dict[str, Any]], str | None, int]:
    """Use a verified saved MO2 profile order as a stable tie-break baseline.

    The later Vortex sort still applies native requires, before/after and file
    winner constraints; this snapshot must never override those constraints.
    """
    if not isinstance(snapshot, dict) or not isinstance(snapshot_id, str):
        return matched, None, 0
    priority_items = [item for item in matched if isinstance(item.get("preservedMo2Priority"), int)]
    if not priority_items:
        logger.warning("MO2 priority snapshot exists but no successfully matched Vortex mod carries a verified per-mod priority map; using Vortex before/after rules instead.")
        return matched, None, 0
    graph_order = {item.get("modRef"): index for index, item in enumerate(matched)}
    matched.sort(key=lambda item: (
        0 if isinstance(item.get("preservedMo2Priority"), int) else 1,
        item.get("preservedMo2Priority") if isinstance(item.get("preservedMo2Priority"), int)
        else graph_order.get(item.get("modRef"), 0),
    ))
    appended = len(matched) - len(priority_items)
    logger.info(
        "Applied verified MO2 profile priority as the stable Vortex-sort baseline: snapshot=%s baseline_mods=%d appended_without_snapshot=%d; Vortex constraints are applied afterwards",
        snapshot_id[:12], len(priority_items), appended,
    )
    return matched, "preserved_mo2_profile_priority_baseline", len(priority_items)


def _vortex_requirement_plugin_inputs(
    profile: dict[str, Any],
    members: dict[str, bytes],
    logger: logging.Logger,
    *,
    game_id: str | None = None,
) -> tuple[set[str] | None, set[str]]:
    """Read explicit active plugin names and engine-managed game masters.

    ``pluginOrderFiles`` is the authoritative selected-profile payload. The
    profile settings fallback supports older bundles. Missing activation data
    is represented by ``None``; an empty set means a valid plugins.txt with no
    enabled plugins, so the resolver never has to guess.
    """
    profile_meta = profile_data_metadata(profile)
    effective_game_id = str(game_id or profile.get("gameDomain") or "").strip()
    plugin_format = _vortex_plugins_txt_format(effective_game_id or None)
    implicit_names = profile_meta.get("implicitPluginNames")
    game_masters = {
        Path(str(value).replace("\\", "/")).name.casefold()
        for value in (implicit_names if isinstance(implicit_names, list) else [])
        if str(value).strip()
    }

    declared = profile_meta.get("pluginOrderFiles")
    plugin_members = [
        str(value) for value in declared
        if isinstance(value, str) and Path(value.replace("\\", "/")).name.casefold() == "plugins.txt"
    ] if isinstance(declared, list) else []
    payload: bytes | str | None = None
    if len(plugin_members) == 1:
        candidate = members.get(plugin_members[0])
        if isinstance(candidate, (bytes, bytearray)):
            payload = bytes(candidate)
    elif len(plugin_members) > 1:
        logger.warning(
            "Plugin master dependency activation was not evaluated: selected Vortex profile declares multiple plugins.txt payloads; no activation list was guessed"
        )
        return None, game_masters

    if payload is None:
        settings = profile.get("settings") if isinstance(profile.get("settings"), dict) else {}
        fallback = settings.get("pluginsTxt")
        if isinstance(fallback, str) and fallback.strip():
            payload = fallback

    if plugin_format == "morrowind_game_files":
        logger.info(
            "Plugin master dependency checks skipped for Morrowind: Vortex stores enabled plugin order in Morrowind.ini [Game Files] and file timestamps, not in plugins.txt; no activation states were inferred"
        )
        return None, game_masters
    if plugin_format == "unknown":
        logger.warning(
            "Plugin master dependency checks skipped: no verified Vortex plugins.txt activation format is registered for game %r; activation states were not guessed",
            effective_game_id,
        )
        return None, game_masters
    if payload is None:
        logger.info(
            "Plugin master dependency checks skipped: the selected Vortex profile has no readable explicit plugins.txt activation list; optional patch plugins are not assumed active"
        )
        return None, game_masters

    try:
        _listed_names, states = _parse_bethesda_plugins_text(
            payload, "selected Vortex profile plugins.txt for requirement resolution",
            format=plugin_format,
        )
    except (TypeError, ValueError, UnicodeError) as exc:
        logger.warning(
            "Plugin master dependency checks skipped: selected Vortex plugins.txt activation list could not be parsed: %s",
            exc,
        )
        return None, game_masters

    enabled = {name for name, is_enabled in states.items() if is_enabled}
    logger.info(
        "Plugin master dependency activation scope loaded from selected Vortex profile: listed=%d enabled=%d engine_managed_game_masters=%d",
        len(states), len(enabled), len(game_masters),
    )
    return enabled, game_masters


def _compare_planned_mo2_fomod(
    record: dict[str, Any], candidates: list[Any], downloads_dir: str | Path | None,
    logger: logging.Logger, matching_context: ModMatchingContext,
) -> tuple[Path | None, bool | None]:
    """Compare the FOMOD choices like the import does.

    Returns the installed mod and True (same choice), False (every candidate
    has another choice) or None (unknown, or the mod has no FOMOD data).
    """
    source = record.get("fomod") if isinstance(record.get("fomod"), dict) else None
    comparable = source is not None and normalize_fomod_for_comparison(source) is not None
    folders: list[Path] = []
    results: list[str] = []
    for candidate in candidates:
        normalized = _normalise_mo2_fomod_candidate(candidate)
        if normalized is None:
            continue
        folder, ini = normalized
        result = FOMOD_UNKNOWN
        if comparable:
            result = compare_fomod_selections(source, _mo2_target_fomod_for_matching(
                folder, ini, downloads_dir, logger, matching_context=matching_context,
                require_module_config_identity=bool(source.get("moduleConfigSha256")),
            ), lambda: _mo2_target_archive(ini, downloads_dir, matching_context))
            if result != FOMOD_MATCH and _mo2_target_has_choice(
                    source, folder, ini, downloads_dir, logger, matching_context):
                result = FOMOD_MATCH
        if result == FOMOD_MATCH:
            return folder, True
        folders.append(folder)
        results.append(result)
    if results and all(result == FOMOD_MISMATCH for result in results):
        return folders[0], False
    return (folders[0], None) if len(folders) == 1 else (None, None)


def plan_collection_mo2_mod_file_refs(
    bundle: str | Path,
    target_instance: str | Path,
    logger: logging.Logger,
    *,
    matching_rows: list[list[str]] | None = None,
    selection: dict[str, Any] | None = None,
    fomod_version_matching: bool = True,
    matches: dict[str, dict[str, Any]] | None = None,
) -> set[str]:
    """Return Collection mod refs that need source files in the MO2 import.

    ``matches`` receives the installed mod found for each ref: its name, its
    folder, whether it has the same FOMOD choice, and all mods that matched.
    Without a clear result the folder is None.

    This is a read-only preflight. It builds the same six-field target catalog
    and calls the same strict ModMatchingContext wrapper as the real importer,
    before the optional mod-file sidecar is extracted. Ambiguous/unmatched mods
    remain selected so the real importer can report/handle them identically.
    """
    bundle_path = Path(bundle).expanduser().resolve()
    manifest, _members = _manifest_and_members(bundle_path)
    source_profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
    profile = next((item for item in source_profiles if isinstance(item, dict)), None)
    if profile is None:
        raise ValueError("Collection package does not contain a profile for MO2 matching preflight")

    raw_profile_entries = profile.get("mods") if isinstance(profile.get("mods"), list) else []
    source_extensions = manifest.get("extensions") if isinstance(manifest.get("extensions"), dict) else {}
    stored_selection = source_extensions.get("transferSelection") if isinstance(source_extensions.get("transferSelection"), dict) else {}
    chosen_selection = normalize_selection(selection if selection is not None else stored_selection)
    trusted_active_only = source_manifest_is_trusted_active_only(manifest, profile)
    active_entries = [
        entry for entry in raw_profile_entries
        if include_profile_member(
            entry, transfer_deactivated=chosen_selection["transfer_deactivated_mods"],
            trusted_active_only=trusted_active_only,
        )
    ]
    if selection is not None:
        manifest = apply_manifest_selection(
            manifest, selection, logger, preserve_matching_identity=True,
        )
        if not chosen_selection.get("profile_membership", True):
            active_entries = []
    source_manager = str((manifest.get("source") or {}).get("manager") or "unknown").casefold()
    game_metadata = manifest.get("game") if isinstance(manifest.get("game"), dict) else {}
    matching_game_id = profile.get("gameDomain") or game_metadata.get("domain")
    mods_by_id = {
        str(item.get("id")): item for item in manifest.get("mods", [])
        if isinstance(item, dict) and item.get("id")
    }

    target_root = resolve_mo2_instance(target_instance)
    plan_target_paths = mo2_instance_paths(target_root)
    target_mods_dir = Path(plan_target_paths["mods"])
    target_downloads_dir = Path(plan_target_paths["downloads"])
    target_index: list[tuple[Path, configparser.ConfigParser]] = []
    target_scan_started = time.perf_counter()
    # A valid MO2 instance can have a configured Mods directory that has not
    # been created yet.  Treat that state as an empty target catalog during
    # this read-only preflight; the actual importer creates the directory
    # immediately before it starts writing.
    if target_mods_dir.is_dir() and not target_mods_dir.is_symlink():
        with os.scandir(target_mods_dir) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(info.st_mode) or bool(
                    getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                ) or not stat.S_ISDIR(info.st_mode):
                    continue
                if entry.name.casefold() == "overwrite" or entry.name.casefold().endswith("_separator"):
                    continue
                folder = Path(entry.path)
                target_index.append((folder, _read_ini(folder / "meta.ini")))
    else:
        logger.info(
            "Collections -> MO2 matching preflight: configured Mods directory does not exist yet; treating target catalog as empty: %s",
            target_mods_dir,
        )

    initial_target_catalog = [
        _vortex_to_mo2_mapping_target(folder, ini, target_kind="existing_mo2_folder")
        for folder, ini in target_index
    ]
    target_payload_by_path = {
        _mapping_path_key(indexed_folder): (indexed_folder, indexed_ini)
        for indexed_folder, indexed_ini in target_index
    }
    rows = matching_rows or [["file_id", "nexus_mod_id"], ["archive_filename", "archive_file_size"], ["name", "version"]]
    matching_context = ModMatchingContext(rows, logger, game_id=matching_game_id)
    for catalog_entry in initial_target_catalog:
        target_path = catalog_entry.get("folderPath") if isinstance(catalog_entry, dict) else None
        payload = target_payload_by_path.get(_mapping_path_key(target_path)) if target_path else None
        if payload is not None:
            _add_vortex_to_mo2_target_catalog_entry_to_matching_context(
                matching_context, catalog_entry, payload[0], payload[1],
                downloads_dir=target_downloads_dir,
            )

    needed: set[str] = set()
    matched_count = 0
    missing_count = 0
    ambiguous_count = 0
    for entry in active_entries:
        mod_ref = str(entry.get("modRef") or "").strip()
        if not mod_ref:
            continue
        record = mods_by_id.get(mod_ref)
        if not isinstance(record, dict):
            # Keep malformed/missing manifest references in the extraction set;
            # the importer owns the existing warning and reconciliation logic.
            needed.add(mod_ref)
            missing_count += 1
            continue
        match_record = deepcopy(record)
        strip_mod_name_version_suffix_fields(match_record)
        if source_manager == "vortex":
            source_snapshot = _vortex_to_mo2_mapping_source(
                match_record, mod_ref, entry, game_id=matching_game_id,
            ).get("sourceRecordSnapshot")
            if isinstance(source_snapshot, dict):
                match_record = source_snapshot
        # Only decides which files to extract; the import itself compares the
        # FOMOD choices afterwards and warns when a match stays ambiguous.
        target, _strategy = _find_mo2_target_by_matching_rows(
            match_record, matching_context, logger=logger, defer_ambiguity_warning=True,
        )
        same_choice: bool | None = None
        found = list(matching_context.last_ambiguous_candidates if matching_context.last_ambiguous
                     else matching_context.last_candidate_result)
        if fomod_version_matching:
            installed, same_choice = _compare_planned_mo2_fomod(
                record, found, target_downloads_dir, logger, matching_context,
            )
            if same_choice is not None:
                target = installed
        if matches is not None:
            folders = [item[0] for item in map(_normalise_mo2_fomod_candidate, found) if item is not None]
            if target is not None and target not in folders:
                folders.append(target)
            if folders:
                matches[mod_ref] = {
                    "name": (target or folders[0]).name, "folder": target, "same_choice": same_choice,
                    "candidates": [(folder.name, folder.name, folder) for folder in folders],
                }
        if target is not None and same_choice is not False:
            matched_count += 1
            continue
        needed.add(mod_ref)
        if matching_context.last_ambiguous:
            ambiguous_count += 1
        else:
            missing_count += 1

    logger.info(
        "Collections -> MO2 pre-extraction Mod Matching completed: active=%d targets=%d matched_existing=%d files_needed=%d ambiguous=%d elapsed=%.3fs rows=%s",
        len(active_entries), matching_context.target_count, matched_count, len(needed),
        ambiguous_count, time.perf_counter() - target_scan_started, matching_context.rows,
    )
    return needed


def import_bundle_to_mo2_profile(bundle: str | Path, target_instance: str | Path,
                                 target_profile: str, logger: logging.Logger,
                                 include_mod_files: bool = False,
                                 source_mods_root: str | Path | None = None,
                                 progress_callback: Callable[[int, int, str, str], None] | None = None,
                                 auto_root_injector: bool = True,
                                 root_builder_available: bool = False,
                                 root_mod_choice_callback: Callable[[dict[str, Any]], dict[str, Any] | str] | None = None,
                                 source_game_root: str | Path | None = None,
                                 overwrite_existing_profile: bool = False,
                                 selection: dict[str, bool] | None = None,
                                 matching_rows: list[list[str]] | None = None,
                                 bundle_data: tuple[dict[str, Any], dict[str, bytes]] | None = None,
                                 source_archive_paths: dict[str, Path] | None = None,
                                 source_archive_conflicts: set[str] | None = None,
                                 cancel_check: Callable[[], None] | None = None,
                                 allow_source_move: bool = False,
                                 created_mod_folders: list[str] | None = None,
                                 fomod_version_matching: bool = True,
                                 archive_file_installer: bool | frozenset[str] = False,
                                 fomod_archive_file_installer_mode: bool = True,
                                 target_choices: dict[str, str | None] | None = None) -> dict[str, Any]:
    """Create a new native MO2 profile from a bundle, matching already-installed mods.

    ``target_choices`` holds decisions made before: the mod folder to use for a
    ref, or None for a separate variant.

    Mod contents are copied only when ``include_mod_files`` is enabled. Existing
    target folders are never overwritten; only missing folders are copied from
    the source manager's staging/mods directory. Existing profiles are never overwritten.
    """
    bundle_path = Path(bundle).expanduser().resolve()
    logger.info(
        "MO2 Mod Matching configuration: %s; filters within each row are AND; every configured row is an OR alternative; multiple distinct targets across rows are ambiguous",
        matching_rows if matching_rows is not None else [["file_id", "nexus_mod_id"], ["archive_filename", "archive_file_size"], ["name", "version"]],
    )
    target_root = resolve_mo2_instance(target_instance)
    target_paths = mo2_instance_paths(target_root)
    target_mods_dir = Path(target_paths["mods"])
    target_profiles_dir = Path(target_paths["profiles"])
    # A configured MO2 instance may be selected before its Mods directory is
    # initialized.  The preflight treats it as an empty catalog; make the same
    # assumption concrete here before inventory and profile staging begin.
    target_mods_dir.mkdir(parents=True, exist_ok=True)
    target_name = _safe_profile_name(target_profile)
    source_mod_root = Path(source_mods_root).expanduser().resolve() if source_mods_root else None
    copied_mod_stats = {"modsCopied": 0, "filesCopied": 0, "bytesCopied": 0, "skippedReparsePoints": 0}
    root_injector_stats: dict[str, Any] = {
        "detected": 0, "rootBuilderPackages": 0, "existingTargetsConverted": 0,
        "directGameRootInstalls": [], "skippedByUser": [], "existingTargetsWithoutRootFolder": [],
    }
    target_dir = target_profiles_dir / target_name
    # Capture official game-owned modlist rows before an overwritten target
    # profile is backed up/removed, so its Creation Club and DLC entries can
    # also be preserved in the replacement profile.
    existing_dlc_cc_rows = _collect_mo2_dlc_cc_entries(target_profiles_dir)
    enabled_mods_by_profile = _enabled_mo2_mods_by_profile(target_profiles_dir)
    if target_dir.exists():
        if not overwrite_existing_profile:
            raise FileExistsError(f"Target MO2 profile already exists; choose another name: {target_dir}")
        # Keep a recoverable copy before replacing the profile directory.
        backup_root = target_root / "backups" / "overwritten_profiles"
        backup_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backup_dir = backup_root / f"{target_name}_{stamp}"
        shutil.copytree(target_dir, backup_dir, symlinks=True)
        logger.info("Existing MO2 profile backed up before overwrite: %s", backup_dir)
        shutil.rmtree(target_dir)
    if bundle_data is None:
        manifest, members = _manifest_and_members(bundle_path)
    else:
        manifest, members = bundle_data
        if not isinstance(manifest, dict) or not isinstance(members, dict):
            raise ValueError("The prevalidated bundle data is malformed.")
    # Filter the source profile before applying UI selections because
    # apply_manifest_selection may replace enabled/disabled values with None
    # when the user opts not to transfer activation state. Source membership
    # must still remain active-only in that case.
    source_profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
    source_profile = next((item for item in source_profiles if isinstance(item, dict)), None)
    source_profile_name = str((source_profile or {}).get("name") or "Unknown Profile").strip() or "Unknown Profile"
    archive_install_jobs: list[dict[str, Any]] = []
    queued_archive_mod_names: set[str] = set()
    # Only persist a source FOMOD record onto a destination that was verified
    # to use that selection, or whose files were just copied from that source.
    # Unknown legacy targets must remain unknown rather than being labelled with
    # the source profile's choices merely because the ordinary Mod Matching
    # result happened to be unique.
    fomod_persist_safe_refs: set[str] = set()
    fomod_matching_stats = {"enabled": bool(fomod_version_matching), "checked": 0, "matched": 0, "mismatched": 0, "unknown": 0, "variantsCreated": 0}
    if source_profile is not None:
        raw_source_entries = source_profile.get("mods") if isinstance(source_profile.get("mods"), list) else []
        trusted_active_only = source_manifest_is_trusted_active_only(manifest, source_profile)
        source_extensions = manifest.get("extensions") if isinstance(manifest.get("extensions"), dict) else {}
        stored_selection = source_extensions.get("transferSelection") if isinstance(source_extensions.get("transferSelection"), dict) else {}
        prefilter_selection = normalize_selection(selection if selection is not None else stored_selection)
        include_deactivated = prefilter_selection["transfer_deactivated_mods"]
        filtered_source_entries = [
            entry for entry in raw_source_entries
            if include_profile_member(
                entry, transfer_deactivated=include_deactivated,
                trusted_active_only=trusted_active_only,
            )
        ]
        removed_disabled = sum(
            1 for entry in raw_source_entries if isinstance(entry, dict) and not include_profile_member(
                entry, transfer_deactivated=include_deactivated,
                trusted_active_only=trusted_active_only,
            )
        )
        removed_malformed = sum(1 for entry in raw_source_entries if not isinstance(entry, dict))
        source_profile["mods"] = filtered_source_entries
        logger.info("Source profile-membership prefilter before target selection: retained=%d deactivated_or_unverified_excluded=%d malformed_excluded=%d trusted_active_only_provenance=%s transfer_deactivated_mods=%s",
                    len(filtered_source_entries), removed_disabled, removed_malformed, trusted_active_only, include_deactivated)
    requirement_enabled_plugin_names: set[str] | None = None
    requirement_game_master_names: set[str] = set()
    source_manager_before_selection = str(
        (manifest.get("source") or {}).get("manager") or ""
    ).casefold()
    if source_manager_before_selection == "vortex" and source_profile is not None:
        source_game_for_plugins = str(
            source_profile.get("gameDomain")
            or ((manifest.get("game") or {}).get("domain") if isinstance(manifest.get("game"), dict) else "")
            or ""
        )
        requirement_enabled_plugin_names, requirement_game_master_names = (
            _vortex_requirement_plugin_inputs(
                source_profile, members, logger, game_id=source_game_for_plugins,
            )
        )
    if selection is not None:
        manifest = apply_manifest_selection(
            manifest, selection, logger, preserve_matching_identity=True,
        )
    source_manager = str((manifest.get("source") or {}).get("manager") or "unknown").casefold()
    target_index: list[tuple[Path, configparser.ConfigParser]] = []
    target_scan_started = time.perf_counter()
    target_mods_dir = target_mods_dir
    with os.scandir(target_mods_dir) as entries:
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode) or bool(
                getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            ):
                continue
            if not stat.S_ISDIR(info.st_mode):
                continue
            if entry.name.casefold() == "overwrite" or entry.name.casefold().endswith("_separator"):
                continue
            folder = Path(entry.path)
            target_index.append((folder, _read_ini(folder / "meta.ini")))
    logger.info(
        "Vortex -> MO2 destination catalog scan completed: folders=%d elapsed=%.3fs",
        len(target_index), time.perf_counter() - target_scan_started,
    )
    initial_target_count = len(target_index)
    initial_target_catalog = [
        _vortex_to_mo2_mapping_target(folder, ini, target_kind="existing_mo2_folder")
        for folder, ini in target_index
    ]

    mods_by_id = {item["id"]: item for item in manifest.get("mods", []) if isinstance(item, dict) and item.get("id")}
    profile = next((p for p in manifest.get("profiles", []) if isinstance(p, dict)), None)
    if profile is None:
        raise ValueError("Transfer package does not contain a profile")
    raw_profile_entries = profile.get("mods") if isinstance(profile.get("mods"), list) else []
    profile_priority_meta = profile_data_metadata(profile)
    mo2_priority_snapshot = None
    mo2_priority_snapshot_id = profile_priority_meta.get("mo2PrioritySnapshotId")
    raw_priority_members = profile_priority_meta.get("mo2PriorityFiles")
    if isinstance(raw_priority_members, list) and len(raw_priority_members) == 1:
        priority_payload = members.get(raw_priority_members[0])
        if isinstance(priority_payload, (bytes, bytearray)):
            candidate_snapshot = read_mo2_priority_snapshot(bytes(priority_payload))
            game_metadata = manifest.get("game") if isinstance(manifest.get("game"), dict) else {}
            manifest_game_domain = str(game_metadata.get("domain") or game_metadata.get("id") or "").casefold()
            snapshot_game_domain = str(candidate_snapshot.get("gameId") or "").casefold() if candidate_snapshot else ""
            snapshot_id_matches = bool(
                candidate_snapshot is not None
                and candidate_snapshot.get("snapshotId") == mo2_priority_snapshot_id
            )
            snapshot_game_matches = bool(
                candidate_snapshot is not None
                and _priority_snapshot_game_matches(snapshot_game_domain, manifest_game_domain)
            )
            if candidate_snapshot is not None and snapshot_id_matches and snapshot_game_matches:
                mo2_priority_snapshot = candidate_snapshot
                logger.info("Validated preserved MO2 profile priority snapshot for Vortex-origin profile: snapshot=%s entries=%d source_profile=%s game=%s",
                            str(mo2_priority_snapshot_id)[:12], len(candidate_snapshot.get("entries", [])),
                            candidate_snapshot.get("sourceProfile"), snapshot_game_domain or "(empty)")
            else:
                rejection_reasons: list[str] = []
                if candidate_snapshot is None:
                    rejection_reasons.append("snapshot_schema_identity_or_hash_invalid")
                else:
                    if not snapshot_id_matches:
                        rejection_reasons.append("snapshot_id_does_not_match_profile_metadata")
                    if not snapshot_game_matches:
                        rejection_reasons.append("snapshot_game_domain_does_not_match_bundle_game")
                logger.warning(
                    "MO2 profile priority sidecar was present but validation failed (%s); snapshot_game=%r bundle_game=%r snapshot_canonical_game=%r bundle_canonical_game=%r metadata_snapshot_id=%r payload_snapshot_id=%r; falling back to Vortex rules/order.",
                    ",".join(rejection_reasons) or "unknown_validation_failure",
                    snapshot_game_domain, manifest_game_domain,
                    normalize_game_domain(snapshot_game_domain) or snapshot_game_domain or None,
                    normalize_game_domain(manifest_game_domain) or manifest_game_domain or None,
                    str(mo2_priority_snapshot_id or "")[:12],
                    str(candidate_snapshot.get("snapshotId") or "")[:12] if candidate_snapshot else "(invalid)",
                )
        else:
            logger.warning("MO2 profile priority sidecar was declared but missing from bundle; falling back to Vortex rules/order.")
    elif raw_priority_members:
        logger.warning("MO2 profile priority metadata declares an unsupported number of snapshots; falling back to Vortex rules/order.")
    raw_transfer_selection = manifest.get("extensions", {}).get("transferSelection", {})
    transfer_selection = normalize_selection(
        raw_transfer_selection if isinstance(raw_transfer_selection, dict) else None
    )
    transfer_profile_membership = transfer_selection["profile_membership"]
    transfer_mod_status = mod_status_selected(transfer_selection)
    transfer_deactivated_mods = transfer_selection["transfer_deactivated_mods"]
    # Deactivated source-profile members are opt-in. Their false activation
    # state is retained independently from membership so importing them does
    # not accidentally enable them in the destination profile.
    trusted_active_only = source_manifest_is_trusted_active_only(manifest, profile)
    profile_entries = ([entry for entry in raw_profile_entries
                        if include_profile_member(
                            entry, transfer_deactivated=transfer_deactivated_mods,
                            trusted_active_only=trusted_active_only,
                        )]
                       if transfer_profile_membership else [])
    excluded_non_active = sum(
        1 for entry in raw_profile_entries if isinstance(entry, dict) and not include_profile_member(
            entry, transfer_deactivated=transfer_deactivated_mods,
            trusted_active_only=trusted_active_only,
        )
    )
    excluded_malformed = sum(1 for entry in raw_profile_entries if not isinstance(entry, dict))
    logger.info("MO2 target import profile selection: membership_included=%s selected_members=%d deactivated_source_members_included=%d deactivated_or_unverified_source_members_excluded=%d malformed_entries=%d activation_status_included=%s trusted_active_only_provenance=%s",
                transfer_profile_membership, len(profile_entries),
                sum(1 for entry in profile_entries if entry.get("enabled") is False),
                excluded_non_active, excluded_malformed, transfer_mod_status, trusted_active_only)
    archive_preflight_by_ref: dict[str, Path] = {}
    if archive_file_installer:
        preflight_records: list[dict[str, Any]] = []
        for entry in profile_entries:
            mod_ref = str(entry.get("modRef") or entry.get("id") or "")
            record = mods_by_id.get(mod_ref)
            if mod_ref and isinstance(record, dict) and installs_from_archive(
                    archive_file_installer, mod_ref, record):
                archive_record = deepcopy(record)
                archive_record["id"] = mod_ref
                preflight_records.append(archive_record)
        archive_preflight_by_ref = find_archives_for_records(
            target_paths.get("downloads") or "", preflight_records, logger,
        )
        logger.info(
            "MO2 Archive file Installer parallel preflight completed: requested=%d found=%d",
            len(preflight_records), len(archive_preflight_by_ref),
        )
    game_metadata = manifest.get("game") if isinstance(manifest.get("game"), dict) else {}
    matching_game_id = profile.get("gameDomain") or game_metadata.get("domain")
    matching_index_started = time.perf_counter()
    matching_context = ModMatchingContext(
        matching_rows or [["file_id", "nexus_mod_id"], ["archive_filename", "archive_file_size"], ["name", "version"]], logger,
        game_id=matching_game_id,
    )
    target_payload_by_path = {
        _mapping_path_key(indexed_folder): (indexed_folder, indexed_ini)
        for indexed_folder, indexed_ini in target_index
    }
    # Mod Matching consumes the destination catalog captured by the central
    # Mod Mapping table, rather than building a second, parallel target list.
    for catalog_entry in initial_target_catalog:
        target_path = catalog_entry.get("folderPath") if isinstance(catalog_entry, dict) else None
        payload = target_payload_by_path.get(_mapping_path_key(target_path)) if target_path else None
        if payload is None:
            continue
        _add_vortex_to_mo2_target_catalog_entry_to_matching_context(
            matching_context, catalog_entry, payload[0], payload[1],
            downloads_dir=target_paths.get("downloads"),
        )
    logger.info(
        "Vortex -> MO2 Mod Matching destination catalog indexed: targets=%d elapsed=%.3fs",
        matching_context.target_count, time.perf_counter() - matching_index_started,
    )
    logger.info(
        "Single Mod Matching catalog prepared once for Vortex -> MO2 profile transfer: targets=%d rows=%s",
        matching_context.target_count, matching_context.rows,
    )
    logger.info(
        "Mod Matching six-field destination coverage Vortex -> MO2: %s",
        json.dumps(matching_context.target_catalog_field_coverage(), ensure_ascii=False, sort_keys=True),
    )
    transfer_trace_sample = (
        _first_alphabetical_active_vortex_sample(profile_entries, mods_by_id)
        if source_manager == "vortex" else None
    )
    if transfer_trace_sample is not None:
        transfer_trace_sample["sourceProfile"] = str(profile.get("name") or "")
        logger.info(
            "Transfer trace sample selected: sort_name=%r source_mod_ref=%s profile_entry_index=%d",
            transfer_trace_sample.get("sortName"), transfer_trace_sample.get("modRef"),
            transfer_trace_sample.get("profileEntryIndex"),
        )
    matched: list[dict[str, Any]] = []
    unmatched: list[dict[str, str]] = []
    used_targets: set[str] = set()
    mod_mapping_by_ref: dict[str, dict[str, Any]] = {}

    def set_mapping_status(
        mapping_entry: dict[str, Any] | None, status: str, *,
        transfer_status: str | None = None, details: dict[str, Any] | None = None,
    ) -> None:
        if not isinstance(mapping_entry, dict):
            return
        mapping_entry["status"] = str(status)
        transfer = mapping_entry.setdefault("transfer", {})
        transfer["status"] = str(transfer_status or status)
        if details:
            transfer.update(deepcopy(details))

    def set_mapping_target(
        mapping_entry: dict[str, Any] | None, folder: Path, *, target_kind: str,
    ) -> None:
        if not isinstance(mapping_entry, dict):
            return
        try:
            ini = _read_ini(folder / "meta.ini")
            mapping_entry["target"] = _vortex_to_mo2_mapping_target(
                folder, ini, target_kind=target_kind,
            )
        except (OSError, ValueError, configparser.Error) as exc:
            mapping_entry["target"] = {
                "manager": "MO2", "folderName": folder.name,
                "folderPath": str(folder), "targetKind": target_kind,
                "readbackError": str(exc),
            }

    progress_total = len(profile_entries)
    progress_kind = "mods" if include_mod_files else "metadata"
    if progress_callback:
        try:
            progress_callback(0, progress_total, "Starting", progress_kind)
        except OperationCancelled:
            raise
        except Exception:
            logger.debug("Transfer progress callback rejected initial update", exc_info=True)

    copied_source_folders: set[str] = set()
    for index, entry in enumerate(profile_entries):
        if cancel_check is not None:
            cancel_check()
        record = None
        mod_ref = str(entry.get("modRef") or "")
        try:
            record = mods_by_id.get(mod_ref)
            if isinstance(record, dict):
                # Imported bundles may have been produced by older Bridge
                # versions that left our local [v...] folder discriminator in
                # record.name. Normalize logical mod-name fields before every
                # transfer stage, while retaining exact sourceFolderName paths,
                # archive filenames and persistent identifiers.
                strip_mod_name_version_suffix_fields(record)
            mapping_entry = None
            if source_manager == "vortex":
                mapping_entry = _new_vortex_to_mo2_mapping_entry(
                    mod_ref, record, entry, game_id=matching_game_id,
                    matching_rows=matching_context.rows,
                )
                mapping_entry["source"]["profileEntryIndex"] = index
                mapping_entry["source"]["sourceProfileName"] = str(profile.get("name") or "")
                mapping_entry["source"]["sourceManager"] = source_manager
                if mod_ref in mod_mapping_by_ref:
                    # Preserve every profile member even if a malformed
                    # profile repeats one native reference.
                    map_key = f"{mod_ref}#duplicate-profile-entry-{index + 1}"
                    mapping_entry["sourceRef"] = mod_ref
                    mapping_entry["duplicateProfileEntryKey"] = map_key
                    mod_mapping_by_ref[map_key] = mapping_entry
                else:
                    map_key = mod_ref
                    mod_mapping_by_ref[map_key] = mapping_entry
            if record is None:
                logger.warning(
                    "Profile entry references missing manifest mod: %s", mod_ref,
                    extra=mod_issue_group_extra(
                        "Missing manifest mod record", [str(mod_ref)],
                        issue="The profile refers to a mod entry that is absent from the package manifest.",
                        details="The mod entry cannot be reconstructed from the supplied package.",
                    ),
                )
                unmatched.append({"modRef": mod_ref, "status": "missing_manifest_record"})
                set_mapping_status(mapping_entry, "missing_manifest_record")
                continue
            root_mod = bool(auto_root_injector and is_root_mod(record))
            if root_mod:
                root_injector_stats["detected"] += 1
            source_folder = source_folder_for_record(record, source_manager, source_mod_root)
            if mapping_entry is not None:
                mapping_entry["source"]["sourceFolderPath"] = str(source_folder) if source_folder else None
            extensions_for_source = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
            source_extension = extensions_for_source.get("mo2") if isinstance(extensions_for_source.get("mo2"), dict) else {}
            root_action = "rootbuilder"
            if root_mod and not root_builder_available and root_mod_choice_callback is not None:
                choice = root_mod_choice_callback({
                    "name": str(record.get("name") or mod_ref),
                    "nexus_mod_id": str((record.get("identifiers") or {}).get("nexusModId") or ""),
                    "reasons": list(((record.get("extensions") or {}).get("rootInjector") or {}).get("reasons") or []),
                    "game_root": str(source_game_root) if source_game_root else "",
                })
                if isinstance(choice, dict):
                    root_action = str(choice.get("action") or "skip").casefold()
                    if choice.get("game_root"):
                        source_game_root = choice.get("game_root")
                else:
                    root_action = str(choice or "skip").casefold()
            elif root_mod and not root_builder_available:
                # Non-GUI API callers retain the safe, non-destructive package behaviour.
                root_action = "rootbuilder"

            if root_mod and root_action in {"direct", "direct_game_root", "game_root"}:
                if source_folder is None:
                    logger.warning(
                        "Root mod '%s' cannot be placed directly: source folder is unavailable", record.get("name"),
                        extra=mod_issue_group_extra(
                            "Root mod source folder unavailable", [record.get("name") or mod_ref],
                            issue="A root-injector mod was selected for direct installation, but its source folder is unavailable.",
                            details="Direct installation was skipped; the original game folder was not modified for this mod.",
                        ),
                    )
                    if transfer_trace_sample is not None and mod_ref == transfer_trace_sample.get("modRef"):
                        transfer_trace_sample["mappingStrategy"] = "root_mod_source_folder_unavailable"
                    unmatched.append({"modRef": mod_ref, "name": str(record.get("name") or mod_ref),
                                      "status": "root_mod_source_folder_unavailable"})
                    set_mapping_status(mapping_entry, "root_mod_source_folder_unavailable")
                    continue
                try:
                    if not source_game_root:
                        raise FileNotFoundError("The source game's root directory was not identified or selected.")
                    mo2_extension = (record.get("extensions") or {}).get("mo2", {}) if isinstance(record.get("extensions"), dict) else {}
                    direct_stats = install_vortex_root_mod_direct(
                        source_folder, source_game_root, logger,
                        source_manager=source_manager,
                        has_root_folder=bool(mo2_extension.get("hasRootFolder")) if isinstance(mo2_extension, dict) else False,
                    )
                    root_injector_stats["directGameRootInstalls"].append({
                        "name": str(record.get("name") or mod_ref),
                        "gameRoot": str(Path(source_game_root).expanduser()),
                        **direct_stats,
                    })
                    logger.info("Root mod installed outside MO2 as requested; no MO2 mod entry was created: %s", record.get("name"))
                    set_mapping_status(mapping_entry, "root_mod_installed_directly", details={
                        "targetGameRoot": str(Path(source_game_root).expanduser()),
                        "rootInstallStats": deepcopy(direct_stats),
                    })
                except (OSError, ValueError) as exc:
                    logger.warning(
                        "Direct game-root installation failed for '%s': %s", record.get("name"), exc,
                        extra=mod_issue_group_extra(
                            "Root mod installation failed", [record.get("name") or mod_ref],
                            issue="Direct game-root installation failed for this root-injector mod.",
                            details=str(exc),
                        ),
                    )
                    if transfer_trace_sample is not None and mod_ref == transfer_trace_sample.get("modRef"):
                        transfer_trace_sample["mappingStrategy"] = "root_mod_direct_install_failed"
                    unmatched.append({"modRef": mod_ref, "name": str(record.get("name") or mod_ref),
                                      "status": "root_mod_direct_install_failed"})
                    set_mapping_status(mapping_entry, "root_mod_direct_install_failed", details={"error": str(exc)})
                continue
            if root_mod and root_action in {"skip", "cancel", "none"}:
                root_injector_stats["skippedByUser"].append(str(record.get("name") or mod_ref))
                if transfer_trace_sample is not None and mod_ref == transfer_trace_sample.get("modRef"):
                    transfer_trace_sample["mappingStrategy"] = "root_mod_skipped_by_user"
                unmatched.append({"modRef": mod_ref, "name": str(record.get("name") or mod_ref),
                                  "status": "root_mod_skipped_by_user"})
                logger.info("User skipped detected root mod: %s", record.get("name") or mod_ref)
                set_mapping_status(mapping_entry, "root_mod_skipped_by_user")
                continue

            # For Vortex sources, the Mod Matching input comes from the source
            # snapshot already registered in this mapping row. Non-Vortex
            # transfers keep their existing source-record path.
            matching_record = (
                mapping_entry.get("source", {}).get("sourceRecordSnapshot")
                if isinstance(mapping_entry, dict)
                and isinstance(mapping_entry.get("source"), dict)
                else record
            )
            if not isinstance(matching_record, dict):
                matching_record = record
            if isinstance(mapping_entry, dict):
                mapping_entry["matching"]["sourceInput"] = "mappingTable[sourceRef].source.sourceRecordSnapshot"
                mapping_entry["matching"]["targetInput"] = "targetCatalog snapshot captured before matching"
            target, strategy = _find_mo2_target_by_matching_rows(
                matching_record, matching_context, logger=logger, defer_ambiguity_warning=True,
            )
            _capture_vortex_to_mo2_match_attempt(
                transfer_trace_sample, mod_ref, matching_context, target, strategy,
                stage="initial_target_lookup",
            )
            candidates_for_fomod = list(matching_context.last_candidate_result)
            if matching_context.last_ambiguous:
                candidates_for_fomod = list(matching_context.last_ambiguous_candidates)
            source_fomod = record.get("fomod") if isinstance(record.get("fomod"), dict) else None
            fomod_forced_new_variant = False
            if fomod_version_matching and source_fomod is not None and candidates_for_fomod:
                fomod_matching_stats["checked"] += 1
                assessed: list[tuple[Path, configparser.ConfigParser, str]] = []
                malformed_candidate_count = 0
                # An incomplete source selection compares as unknown with every
                # target, so do not reconstruct the target from its archive.
                source_fomod_comparable = normalize_fomod_for_comparison(source_fomod) is not None
                for candidate_entry in candidates_for_fomod:
                    normalized_candidate = _normalise_mo2_fomod_candidate(candidate_entry)
                    if normalized_candidate is None:
                        malformed_candidate_count += 1
                        logger.warning(
                            "Skipping malformed MO2 FOMOD matching candidate payload: source=%s candidate_type=%s payload_type=%s",
                            record.get("name") or mod_ref,
                            type(candidate_entry).__name__,
                            type(candidate_entry[1]).__name__ if isinstance(candidate_entry, (tuple, list)) and len(candidate_entry) == 2 else "unavailable",
                        )
                        continue
                    candidate_folder, candidate_ini = normalized_candidate
                    if source_fomod_comparable:
                        candidate_fomod = _mo2_target_fomod_for_matching(
                            candidate_folder, candidate_ini, target_paths.get("downloads"), logger,
                            matching_context=matching_context,
                            require_module_config_identity=bool(source_fomod.get("moduleConfigSha256")),
                        )
                        comparison = compare_fomod_selections(
                            source_fomod, candidate_fomod,
                            lambda: _mo2_target_archive(candidate_ini, target_paths.get("downloads"), matching_context))
                        if comparison != FOMOD_MATCH and _mo2_target_has_choice(
                                source_fomod, candidate_folder, candidate_ini,
                                target_paths.get("downloads"), logger, matching_context):
                            comparison = FOMOD_MATCH
                    else:
                        comparison = FOMOD_UNKNOWN
                    assessed.append((candidate_folder, candidate_ini, comparison))
                    logger.info("FOMOD Version Matching candidate: source=%s target=%s result=%s", record.get("name") or mod_ref, candidate_folder.name, comparison)
                if malformed_candidate_count:
                    logger.warning(
                        "FOMOD Version Matching ignored malformed candidate payloads without treating them as mismatches: source=%s count=%d",
                        record.get("name") or mod_ref, malformed_candidate_count,
                    )
                    if not assessed:
                        fomod_matching_stats["unknown"] += 1
                fomod_matches = [item for item in assessed if item[2] == FOMOD_MATCH]
                fomod_mismatches = [item for item in assessed if item[2] == FOMOD_MISMATCH]
                fomod_unknowns = [item for item in assessed if item[2] == FOMOD_UNKNOWN]
                if len(fomod_matches) == 1:
                    target = fomod_matches[0][0]
                    strategy = "fomod_version_match"
                    fomod_matching_stats["matched"] += 1
                    fomod_persist_safe_refs.add(str(mod_ref))
                    logger.info("FOMOD Version Matching selected existing variant: %s", target)
                elif len(fomod_matches) > 1:
                    # The choice is installed more than once: reuse one variant and copy no files.
                    chosen_name = choose_equal_variant(
                        [item[0].name for item in fomod_matches], enabled_mods_by_profile, target_name)
                    target = next(item[0] for item in fomod_matches if item[0].name == chosen_name)
                    strategy = "fomod_version_match"
                    fomod_matching_stats["matched"] += 1
                    fomod_persist_safe_refs.add(str(mod_ref))
                    logger.info(
                        "Several MO2 mods have the same FOMOD choice; reused one without copying files: source=%s target=%s variants=%s",
                        record.get("name") or mod_ref, target.name, [item[0].name for item in fomod_matches],
                    )
                elif assessed and len(fomod_mismatches) == len(assessed):
                    target = None
                    strategy = "fomod_version_mismatch"
                    fomod_forced_new_variant = True
                    fomod_matching_stats["mismatched"] += 1
                    logger.info("No installed Mod Matching candidate has the source FOMOD selection; a separate variant is required: %s", record.get("name") or mod_ref)
                elif len(candidates_for_fomod) == 1 and len(fomod_unknowns) == 1:
                    # Historical MO2 installs may not have a persisted selection. Unknown is not a mismatch.
                    target = fomod_unknowns[0][0]
                    fomod_matching_stats["unknown"] += 1
                    logger.info("FOMOD Version Matching is unknown for existing MO2 mod; preserving ordinary Mod Matching result: %s", target)
                elif not fomod_matches and fomod_unknowns:
                    # Do not invent a mismatch from incomplete historical FOMOD data.
                    # The single-candidate case is handled above.
                    target = None
                    strategy = "fomod_version_matching_ambiguous_unknown"
                    fomod_matching_stats["unknown"] += 1
            if target_choices and str(mod_ref) in target_choices:
                decided = target_choices[str(mod_ref)]
                if decided is None:
                    target, strategy, fomod_forced_new_variant = None, "fomod_version_mismatch", True
                elif (target_mods_dir / decided).is_dir():
                    target, strategy, fomod_forced_new_variant = target_mods_dir / decided, "same_files", False
                logger.info("Used the decision of the list check: source=%s target=%s", record.get("name") or mod_ref, decided or "separate variant")
            matching_context.settle_ambiguity(
                target is not None or fomod_forced_new_variant, target.name if target is not None else None)
            if mapping_entry is not None:
                candidates_for_mapping = list(candidates_for_fomod)
                matching_status = (
                    "ambiguous" if target is None and (matching_context.last_ambiguous or strategy.startswith("fomod_version_matching_ambiguous"))
                    else "matched" if target is not None
                    else "unmatched"
                )
                _capture_vortex_to_mo2_mapping_match(
                    mapping_entry, matching_context, candidates_for_mapping,
                    outcome_status=matching_status,
                )
                mapping_entry["matching"]["selectionStrategy"] = strategy
            if target is None and installs_from_archive(archive_file_installer, mod_ref, record):
                if matching_context.last_ambiguous and not fomod_forced_new_variant:
                    unmatched.append({
                        "modRef": mod_ref,
                        "name": str(record.get("name") or mod_ref),
                        "status": "ambiguous_mod_matching_manual_resolution_required",
                    })
                    set_mapping_status(mapping_entry, "ambiguous_mod_matching_manual_resolution_required")
                    logger.warning(
                        "Archive file Installer skipped an ambiguous Mod Matching result rather than creating a potentially duplicate mod: %s",
                        record.get("name") or mod_ref,
                    )
                    continue
                archive_path = archive_preflight_by_ref.get(str(mod_ref))
                archive_data = record.get("archive") if isinstance(record.get("archive"), dict) else {}
                identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
                try:
                    nexus_mod_id = int(identifiers.get("nexusModId") or archive_data.get("modId") or 0)
                    nexus_file_id = int(identifiers.get("nexusFileId") or archive_data.get("fileId") or 0)
                except (TypeError, ValueError):
                    nexus_mod_id = nexus_file_id = 0
                # Category 2 (local archive) and Category 3 (Nexus download)
                # share the same native MO2 installer queue. A missing archive
                # may only become a download job when the exact Nexus ID pair
                # is present; filename-only or fuzzy download guesses are not
                # permitted.
                if archive_path is not None or (nexus_mod_id > 0 and nexus_file_id > 0):
                    if fomod_forced_new_variant:
                        fomod_matching_stats["variantsCreated"] += 1
                    base_name = str(record.get("name") or mod_ref).strip() or str(mod_ref)
                    suggested_name = base_name
                    if fomod_forced_new_variant:
                        signature = fomod_signature(source_fomod) or str(mod_ref)[-8:]
                        suggested_name = f"{base_name} [FOMOD-{signature}]"
                    elif os.path.lexists(target_mods_dir / _safe_mo2_mod_folder_name(suggested_name)):
                        suggested_name = f"{base_name} [MVTB-{str(mod_ref)[-8:]}]"
                    safe_suggested = _safe_mo2_mod_folder_name(suggested_name)
                    unique_base = safe_suggested
                    suffix_index = 2
                    while (os.path.lexists(target_mods_dir / safe_suggested)
                           or safe_suggested.casefold() in queued_archive_mod_names):
                        safe_suggested = f"{unique_base}-{suffix_index}"
                        suffix_index += 1
                    suggested_name = safe_suggested
                    queued_archive_mod_names.add(suggested_name.casefold())
                    job = {
                        "archivePath": str(archive_path) if archive_path is not None else None,
                        "modName": suggested_name,
                        "sourceProfile": source_profile_name,
                        "sourceModRef": str(mod_ref),
                        "sourceModName": str(record.get("name") or base_name),
                        "nexusModId": nexus_mod_id or None,
                        "nexusFileId": nexus_file_id or None,
                        "expectedArchiveFileName": str(archive_data.get("fileName") or archive_data.get("filename") or "") or None,
                        "expectedFileSize": archive_data.get("fileSizeBytes") or archive_data.get("fileSize") or archive_data.get("sizeBytes"),
                        "expectedFileMD5": str(archive_data.get("fileMD5") or "").strip().casefold() or None,
                        "fomod": preserve_raw_fomod(source_fomod) if source_fomod is not None else None,
                        "fomodArchiveInstallerMode": bool(fomod_archive_file_installer_mode and fomod_version_matching),
                        "fomodVersionMatching": bool(fomod_version_matching),
                        "forceVariant": bool(fomod_forced_new_variant),
                    }
                    archive_install_jobs.append(job)
                    logger.info("MO2 archive installer queued: mod=%s source=%s profile=%s fomod_mode=%s", base_name, "local" if archive_path is not None else "authenticated_nexus_download", target_name, bool(fomod_archive_file_installer_mode and fomod_version_matching))
                    set_mapping_status(mapping_entry, "archive_install_queued", details={"archivePath": str(archive_path) if archive_path is not None else None, "downloadRequired": archive_path is None, "suggestedModName": suggested_name})
                    continue
                logger.info("Archive file Installer cannot automatically queue %s: no verified local archive and no exact Nexus mod/file ID pair; manual resolution is required", record.get("name") or mod_ref)
                unmatched.append({
                    "modRef": mod_ref,
                    "name": str(record.get("name") or mod_ref),
                    "status": "archive_manual_resolution_required",
                    "archiveFileName": str(archive_data.get("fileName") or archive_data.get("filename") or "") or None,
                })
                set_mapping_status(mapping_entry, "archive_manual_resolution_required")
                # When the Archive file Installer is selected, do not silently
                # substitute a folder copy for a missing/unsupported archive.
                continue
            if target is None and include_mod_files:
                if source_folder is None or not source_folder.is_dir():
                    logger.warning(
                        "Cannot copy missing target mod '%s': its source mod folder was not available (%s)",
                        record.get("name"), source_folder or "source folder not supplied",
                    )
                    unmatched.append({"modRef": mod_ref, "name": str(record.get("name") or mod_ref),
                                      "status": "source_mod_folder_unavailable"})
                    set_mapping_status(mapping_entry, "source_mod_folder_unavailable")
                    continue
                if source_manager == "mo2":
                    desired_name = str((source_extension or {}).get("sourceFolderName") or record.get("name") or "")
                    target_folder_name = _safe_mo2_mod_folder_name(desired_name)
                else:
                    target_folder_name = _safe_mo2_mod_folder_name(
                        strip_mod_name_version_suffix(str(matching_record.get("name") or record.get("name") or mod_ref))
                    )
                if fomod_forced_new_variant:
                    signature = fomod_signature(source_fomod) or str(mod_ref)[-8:]
                    variant_base = f"{target_folder_name} [FOMOD-{signature}]"
                    target_folder_name = variant_base
                    suffix_index = 2
                    while os.path.lexists(target_mods_dir / target_folder_name):
                        target_folder_name = f"{variant_base}-{suffix_index}"
                        suffix_index += 1
                    fomod_matching_stats["variantsCreated"] += 1
                dest_folder = target_mods_dir / target_folder_name

                # If the logical mod name already exists under another
                # version, preserve that installation and put the newly
                # imported Vortex version beside it.  The [v...] tag belongs
                # only to the physical MO2 folder name; ModMatchingContext
                # removes it from the Name field and still compares Version,
                # Archive Filename and IDs exactly as configured.
                if source_manager == "vortex":
                    logical_name_key = strip_mod_name_version_suffix(target_folder_name).casefold()
                    same_logical_name_targets: list[tuple[Path, configparser.ConfigParser, str | None]] = []
                    for indexed_folder, indexed_ini in target_index:
                        if strip_mod_name_version_suffix(indexed_folder.name).casefold() != logical_name_key:
                            continue
                        indexed_general = indexed_ini["General"] if indexed_ini.has_section("General") else None
                        indexed_custom = _metadata_section(indexed_ini)
                        indexed_version = (
                            _get(indexed_general, "version") or _get(indexed_custom, "version")
                        )
                        same_logical_name_targets.append((indexed_folder, indexed_ini, indexed_version))

                    if same_logical_name_targets:
                        source_version = str(matching_record.get("version") or record.get("version") or "").strip()
                        existing_versions = [item[2] for item in same_logical_name_targets]
                        all_existing_versions_are_distinct = bool(source_version) and all(
                            existing_version
                            and not versions_equivalent(source_version, existing_version)
                            for existing_version in existing_versions
                        )
                        if not all_existing_versions_are_distinct:
                            existing_summary = [
                                {"folder": str(folder), "version": version or None}
                                for folder, _ini, version in same_logical_name_targets
                            ]
                            logger.warning(
                                "A logical MO2 mod with the same normalized name already exists, but a safe side-by-side import cannot be established because the source/existing version is missing or equivalent: source=%r version=%r existing=%s. Existing folders remain untouched.",
                                target_folder_name, source_version or None,
                                json.dumps(existing_summary, ensure_ascii=False, sort_keys=True),
                            )
                            unmatched.append({
                                "modRef": mod_ref, "name": strip_mod_name_version_suffix(str(record.get("name") or mod_ref)),
                                "status": "target_folder_exists_no_configured_match",
                            })
                            set_mapping_status(
                                mapping_entry, "target_folder_exists_no_configured_match",
                                details={"existingLogicalNameTargets": existing_summary,
                                         "sourceVersion": source_version or None},
                            )
                            continue

                        try:
                            target_folder_name = _versioned_mo2_mod_folder_name(
                                target_folder_name, source_version,
                            )
                        except ValueError as exc:
                            logger.warning(
                                "Cannot create a version-specific MO2 folder for %r: %s",
                                target_folder_name, exc,
                            )
                            unmatched.append({
                                "modRef": mod_ref, "name": strip_mod_name_version_suffix(str(record.get("name") or mod_ref)),
                                "status": "versioned_target_folder_requires_source_version",
                            })
                            set_mapping_status(
                                mapping_entry, "versioned_target_folder_requires_source_version",
                                details={"existingLogicalNameTargets": [
                                    {"folder": str(folder), "version": version or None}
                                    for folder, _ini, version in same_logical_name_targets
                                ]},
                            )
                            continue
                        dest_folder = target_mods_dir / target_folder_name
                        logger.info(
                            "Importing a separate MO2 mod version without replacing the existing mod: logical_name=%r source_version=%s new_folder=%s existing_versions=%s",
                            strip_mod_name_version_suffix(str(record.get("name") or mod_ref)),
                            source_version, target_folder_name,
                            ", ".join(str(value) for value in existing_versions),
                        )

                if os.path.lexists(dest_folder):
                    is_versioned_destination = (
                        strip_mod_name_version_suffix(target_folder_name) != target_folder_name
                    )
                    collision_status = (
                        "versioned_target_folder_exists_no_configured_match"
                        if is_versioned_destination else "target_folder_exists_no_configured_match"
                    )
                    comparison = matching_context.existing_target_comparison_snapshot(dest_folder.name)
                    if comparison is not None:
                        if isinstance(mapping_entry, dict):
                            mapping_entry.setdefault("matching", {})["existingTargetComparison"] = deepcopy(comparison)
                        logger.info(
                            "Mod Matching EXISTING FOLDER COMPARISON: %s",
                            json.dumps(comparison, ensure_ascii=False, sort_keys=True, default=str),
                        )
                    vortex_values = comparison.get("vortex", {}) if isinstance(comparison, dict) else {}
                    mo2_values = comparison.get("mo2", {}) if isinstance(comparison, dict) else {}
                    logger.warning(
                        "Target MO2 folder already exists but did not match the configured Mod Matching rows; "
                        "refusing to overwrite or duplicate the selected version: %s (source=%s reason=%s). "
                        "Mod Matching values: Vortex(Name=%r, Version=%r, Archive Filename=%r); "
                        "MO2(Name=%r, Version=%r, Archive Filename=%r)",
                        dest_folder, strip_mod_name_version_suffix(str(record.get("name") or mod_ref)), strategy,
                        vortex_values.get("name"), vortex_values.get("version"), vortex_values.get("archiveFilename"),
                        mo2_values.get("name"), mo2_values.get("version"), mo2_values.get("archiveFilename"),
                    )
                    unmatched.append({"modRef": mod_ref,
                                      "name": strip_mod_name_version_suffix(str(record.get("name") or mod_ref)),
                                      "status": collision_status})
                    set_mapping_status(
                        mapping_entry,
                        collision_status,
                        details={
                            "existingTargetFolderPath": str(dest_folder),
                            "existingTargetComparison": deepcopy(comparison) if comparison is not None else None,
                        },
                    )
                    continue
                folder_key = target_folder_name.casefold()
                if folder_key in copied_source_folders:
                    unmatched.append({"modRef": mod_ref, "name": str(record.get("name") or mod_ref),
                                      "status": "duplicate_source_mod_folder_name"})
                    set_mapping_status(mapping_entry, "duplicate_source_mod_folder_name")
                    continue
                try:
                    def report_mod_folder_copy_progress(
                        _current_bytes: int, _total_bytes: int, file_label: str, _unit: str = "mod_file_copy",
                    ) -> None:
                        if cancel_check is not None:
                            cancel_check()
                        if progress_callback is not None:
                            progress_callback(
                                index, progress_total,
                                f"Copying {record.get('name') or mod_ref}: {file_label}", progress_kind,
                            )

                    if root_mod:
                        copy_stats = copy_vortex_mod_to_mo2_root_builder(
                            source_folder, dest_folder, logger,
                            progress_callback=report_mod_folder_copy_progress,
                            cancel_check=cancel_check,
                        )
                        root_injector_stats["rootBuilderPackages"] += 1
                    else:
                        copy_stats = _copy_missing_mod_folder_to_mo2(
                            source_folder, dest_folder, logger,
                            progress_callback=report_mod_folder_copy_progress,
                            cancel_check=cancel_check,
                            allow_source_move=allow_source_move,
                        )
                except (OSError, ValueError) as exc:
                    logger.warning("Could not copy missing mod '%s' into MO2: %s", record.get("name"), exc)
                    unmatched.append({"modRef": mod_ref, "name": str(record.get("name") or mod_ref),
                                      "status": "mod_folder_copy_failed"})
                    set_mapping_status(mapping_entry, "mod_folder_copy_failed", details={"error": str(exc)})
                    continue
                copied_source_folders.add(folder_key)
                if created_mod_folders is not None and not root_mod:
                    # Journal only committed, newly-created direct children of
                    # this MO2 instance's mods directory for precise rollback.
                    created_mod_folders.append(str(dest_folder.resolve()))
                copied_mod_stats["modsCopied"] += 1
                for stat_key in ("filesCopied", "bytesCopied", "skippedReparsePoints"):
                    copied_mod_stats[stat_key] += int(copy_stats.get(stat_key, 0))
                copied_ini = _read_ini(dest_folder / "meta.ini")
                if fomod_forced_new_variant:
                    _append_mo2_transfer_comment(dest_folder / "meta.ini", source_profile_name)
                # The durable meta.ini is written in the later metadata phase,
                # but the in-memory catalogue must already know this exact
                # source version. Otherwise a second distinct release with the
                # same logical name in the same transfer would see the first
                # newly copied folder as version-unknown and be refused.
                if source_manager == "vortex":
                    source_version_for_catalog = str(
                        matching_record.get("version") or record.get("version") or ""
                    ).strip()
                    source_archive_for_catalog = matching_record.get("archive")
                    source_archive_name_for_catalog = (
                        str(source_archive_for_catalog.get("fileName") or "").strip()
                        if isinstance(source_archive_for_catalog, dict) else ""
                    )
                    if source_version_for_catalog:
                        if not copied_ini.has_section("General"):
                            copied_ini.add_section("General")
                        copied_ini.set("General", "version", source_version_for_catalog)
                    source_archive_hash_for_catalog = (
                        str(source_archive_for_catalog.get("hash") or "").strip()
                        if isinstance(source_archive_for_catalog, dict) else ""
                    )
                    if source_version_for_catalog or source_archive_name_for_catalog or source_archive_hash_for_catalog:
                        if not copied_ini.has_section("Bridge Metadata"):
                            copied_ini.add_section("Bridge Metadata")
                        if source_version_for_catalog:
                            copied_ini.set("Bridge Metadata", "version", source_version_for_catalog)
                        if source_archive_name_for_catalog:
                            copied_ini.set("Bridge Metadata", "archiveName", source_archive_name_for_catalog)
                        if source_archive_hash_for_catalog:
                            copied_ini.set("Bridge Metadata", "archiveHash", source_archive_hash_for_catalog)
                            copied_ini.set("Bridge Metadata", "archiveHashAlgorithm", "xxHash64")
                target_index.append((dest_folder, copied_ini))
                if (isinstance(source_fomod, dict)
                        and str(source_fomod.get("selectionState") or "").casefold() in {"known", "complete"}):
                    # These files were copied from this exact source record, so
                    # the source FOMOD selection is valid provenance for them.
                    fomod_persist_safe_refs.add(str(mod_ref))
                _add_mo2_target_to_matching_context(
                    matching_context, dest_folder, copied_ini, downloads_dir=target_paths.get("downloads"),
                )
                # This folder was just created by this transfer from this exact
                # source record after the ordinary configured Mod Matching pass
                # found no existing destination. Its provenance is therefore
                # unambiguous. Do not run the matcher a second time here: the
                # source copy intentionally excludes MO2-specific meta.ini, so
                # Version / Archive Filename fields cannot exist until the
                # later metadata-application phase. Existing folders still must
                # pass the user's configured Mod Matching rows above.
                target = dest_folder
                strategy = "newly_copied_source_folder_provenance"
                if mapping_entry is not None:
                    mapping_entry["matching"]["postMatchCreation"] = {
                        "createdAfterConfiguredRowsReturnedNoUniqueTarget": True,
                        "reason": "source_record_provenance_after_no_match",
                    }
                    mapping_entry["transfer"]["copyStats"] = deepcopy(copy_stats)
                logger.info(
                    "New MO2 target bound to its source record by transfer provenance: source=%r target=%s files=%d; existing-target selection remains governed only by configured Mod Matching rows",
                    record.get("name"), dest_folder, copy_stats.get("filesCopied", 0),
                )
                if transfer_trace_sample is not None and mod_ref == transfer_trace_sample.get("modRef"):
                    transfer_trace_sample["targetFolderName"] = dest_folder.name
                    transfer_trace_sample["matchingStrategy"] = strategy
                    transfer_trace_sample["mappingStrategy"] = "new_folder_created_from_this_source_record"

            if target is None:
                logger.warning(
                    "No unique installed MO2 match; source mod was not mapped: source=%r reason=%s. "
                    "See Mod Matching.log for the row-by-row configured matching result.",
                    record.get("name"), strategy,
                )
                unmatched.append({"modRef": mod_ref, "name": str(record.get("name") or mod_ref), "status": strategy})
                set_mapping_status(mapping_entry, strategy)
                continue
            if root_mod and root_action == "rootbuilder":
                try:
                    converted = convert_existing_mo2_folder_to_root_builder(target, logger)
                    if converted:
                        root_injector_stats["existingTargetsConverted"] += 1
                        # Refresh MO2 metadata cache after the safe folder swap.
                        for target_index_position, (indexed_folder, _indexed_ini) in enumerate(target_index):
                            if indexed_folder.resolve() == target.resolve():
                                refreshed_ini = _read_ini(target / "meta.ini")
                                target_index[target_index_position] = (target, refreshed_ini)
                                _add_mo2_target_to_matching_context(
                                    matching_context, target, refreshed_ini, downloads_dir=target_paths.get("downloads"),
                                )
                                break
                except (OSError, ValueError) as exc:
                    root_injector_stats["existingTargetsWithoutRootFolder"].append(target.name)
                    logger.warning("Could not convert matched MO2 root mod '%s' to Root Builder: %s", target.name, exc)
            key = target.name.casefold()
            if key in used_targets:
                logger.warning("Multiple source records resolve to the same MO2 mod folder: %s", target.name)
                if transfer_trace_sample is not None and mod_ref == transfer_trace_sample.get("modRef"):
                    transfer_trace_sample["mappingStrategy"] = "duplicate_target_mapping"
                    transfer_trace_sample["targetFolderName"] = None
                unmatched.append({"modRef": mod_ref, "name": str(record.get("name") or mod_ref), "status": "duplicate_target_mapping"})
                if mapping_entry is not None:
                    set_mapping_target(mapping_entry, target, target_kind="candidate_rejected_duplicate_claim")
                set_mapping_status(mapping_entry, "duplicate_target_mapping")
                continue
            used_targets.add(key)
            if transfer_trace_sample is not None and mod_ref == transfer_trace_sample.get("modRef"):
                transfer_trace_sample["targetFolderName"] = target.name
                transfer_trace_sample["matchingStrategy"] = strategy
            preserved_mo2_priority, preserved_mo2_source_folder = (
                _preserved_mo2_priority_for_vortex_record(record, mo2_priority_snapshot, mo2_priority_snapshot_id)
                if source_manager == "vortex" else (None, None)
            )
            matched_entry = {
                "targetName": target.name,
                "enabled": entry.get("enabled") is True if transfer_mod_status else False,
                "priority": entry.get("priority") if isinstance(entry.get("priority"), int) else None,
                "preservedMo2Priority": preserved_mo2_priority,
                "preservedMo2SourceFolder": preserved_mo2_source_folder,
                "sourceName": record.get("name"),
                "strategy": strategy,
                "modRef": mod_ref,
            }
            if mapping_entry is not None:
                set_mapping_target(
                    mapping_entry, target,
                    target_kind=(
                        "newly_copied_from_source" if strategy == "newly_copied_source_folder_provenance"
                        else "matched_existing_folder"
                    ),
                )
                mapping_entry["transfer"]["matchedEntry"] = matched_entry
                set_mapping_status(
                    mapping_entry,
                    "newly_copied_from_source"
                    if strategy == "newly_copied_source_folder_provenance"
                    else "matched_existing_mo2_folder",
                )
            else:
                matched.append(matched_entry)
            if transfer_trace_sample is not None and mod_ref == transfer_trace_sample.get("modRef"):
                transfer_trace_sample["matchedEntry"] = deepcopy(matched_entry)
        finally:
            if progress_callback:
                progress_name = str(record.get("name") or mod_ref) if isinstance(record, dict) else str(entry.get("modRef") or "")
                try:
                    # The progress total represents every selected source
                    # profile member, not only successful destination matches.
                    # Advance for every processed entry so skipped/unmatched
                    # mods cannot leave the bar behind the scan counter.
                    progress_callback(index + 1, progress_total, progress_name, progress_kind)
                except OperationCancelled:
                    raise
                except Exception:
                    logger.debug("Transfer progress callback failed for %s", progress_name, exc_info=True)

    if source_manager == "vortex":
        # The central mapping table becomes the single source for every later
        # stage. Existing order/rule/archive/metadata functions continue to
        # receive their established matched-entry projection, but those rows
        # are references to the entries recorded here rather than independent
        # Mod Matching results.
        matched = [
            mapping_entry["transfer"]["matchedEntry"]
            for mapping_entry in mod_mapping_by_ref.values()
            if isinstance(mapping_entry, dict)
            and isinstance(mapping_entry.get("transfer"), dict)
            and isinstance(mapping_entry["transfer"].get("matchedEntry"), dict)
        ]
        logger.info(
            "Central Vortex -> MO2 mapping table completed before profile/rule/metadata application: source_members=%d mapped=%d unmapped=%d configured_matching_rows=%s",
            len(mod_mapping_by_ref), len(matched), len(mod_mapping_by_ref) - len(matched), matching_context.rows,
        )
        # Write the initial table before preflight can stop this transfer. This
        # preserves row-by-row evidence for unmatched/ambiguous mods even when
        # the safety threshold prevents profile creation.
        vortex_mapping_table = list(mod_mapping_by_ref.values())
        vortex_mapping_summary = _build_vortex_to_mo2_mapping_summary(
            vortex_mapping_table, matching_context.rows,
            initial_target_count=initial_target_count,
            final_target_count=matching_context.target_count,
        )
        vortex_mapping_files = _write_vortex_to_mo2_mod_mapping_files(
            vortex_mapping_table, vortex_mapping_summary, matching_game_id, logger,
            target_catalog=initial_target_catalog,
        )
    else:
        vortex_mapping_table = []
        vortex_mapping_summary = {}
        vortex_mapping_files = {}

    # Guard against creating a misleading profile when the destination cannot
    # resolve most of the selected source profile entries. The user can install missing mods
    # into the destination and retry; no profile or metadata is written here.
    if profile_entries and include_mod_files:
        unmatched_ratio = len(unmatched) / len(profile_entries)
        logger.info("MO2 transfer preflight: source_profile_members=%d matched=%d unmatched=%d unmatched_ratio=%.1f%% limit=25.0%%",
                    len(profile_entries), len(matched), len(unmatched), unmatched_ratio * 100.0)
        if unmatched_ratio > 0.25:
            reasons: dict[str, int] = {}
            for item in unmatched:
                reason = str(item.get("status") or "unknown")
                reasons[reason] = reasons.get(reason, 0) + 1
            reason_text = ", ".join(f"{key}={value}" for key, value in sorted(reasons.items()))
            raise RuntimeError(
                f"MO2 transfer preflight blocked: {len(unmatched)} of {len(profile_entries)} selected source profile entries "
                f"({unmatched_ratio:.1%}) could not be matched using the configured Mod Matching rows; "
                f"the safety limit is 25%. Review the per-mod row-by-row diagnostics in Mod Matching.log. "
                f"No hidden Nexus/File-ID conflict rejection, direct-key fallback, filename-prefix recovery or fuzzy matcher is used. "
                f"Reasons: {reason_text}"
            )

    # The dependency sorter returns the desired top-to-bottom MO2 left-pane
    # order. MO2 stores modlist.txt in reverse pane order, so the Vortex writer
    # reverses this sequence when adding the native requires separators.
    priority_order_details: dict[str, Any] | None = None
    if source_manager == "vortex":
        rules_selected = transfer_selection["mod_rules"]
        # Reuse the exact mapping created by the mod transfer. Rule owners and
        # targets may not perform an independent display-name lookup.
        source_to_target = build_source_to_target_mapping(matched)
        logger.info("Unified Vortex-to-MO2 source/target mapping ready for mod rules: mapped_active_mods=%d", len(source_to_target))
        active_profile_refs = {
            str(entry.get("modRef")) for entry in profile_entries
            if isinstance(entry, dict) and str(entry.get("modRef") or "").strip()
        }
        logger.info(
            "Vortex-to-MO2 rule candidate scope: selected_active_profile_refs=%d successfully_mapped_refs=%d; only their intersection can receive MO2 priority edges",
            len(active_profile_refs), len(source_to_target),
        )
        vortex_export_metadata = manifest.get("extensions", {}).get("vortexExport", {})
        file_conflict_analysis = (vortex_export_metadata.get("fileConflictAnalysis")
                                  if isinstance(vortex_export_metadata, dict) else None)
        # A verified MO2 snapshot is only the deterministic starting sequence
        # for ties. The Vortex order graph runs after it and remains authoritative
        # for native requires, explicit before/after and confirmed file winners.
        matched, preserved_priority_basis, preserved_priority_count = _apply_preserved_mo2_priority_order(
            matched, mo2_priority_snapshot, mo2_priority_snapshot_id, logger,
        )
        matched, priority_order_details = vortex_rules_to_mo2_order(
            matched, mods_by_id, logger, enabled=rules_selected,
            source_to_target=source_to_target, matching_rows=matching_rows,
            active_profile_refs=active_profile_refs,
            file_conflict_analysis=file_conflict_analysis if isinstance(file_conflict_analysis, dict) else None,
            game_id=(profile.get("gameDomain") or game_metadata.get("domain")),
            enabled_plugin_names=requirement_enabled_plugin_names,
            game_master_names=requirement_game_master_names,
        )
        priority_order_basis = str(priority_order_details.get("orderBasis") or "stable_vortex_source_order")
        priority_order_details["preservedMo2PriorityBaseline"] = {
            "used": bool(preserved_priority_basis),
            "basis": preserved_priority_basis,
            "mods": int(preserved_priority_count or 0),
            "snapshotId": mo2_priority_snapshot_id if preserved_priority_basis else None,
        }
        if priority_order_details:
            graph_reasons = {
                str(item.get("targetMod") or ""): item
                for item in priority_order_details.get("priorityOrderReasons", [])
                if isinstance(item, dict)
            }
            final_reason_records: list[dict[str, Any]] = []
            for final_position, matched_item in enumerate(matched, start=1):
                mod_ref = str(matched_item.get("modRef") or "")
                source_record = mods_by_id.get(mod_ref) if isinstance(mods_by_id.get(mod_ref), dict) else {}
                source_name = str(source_record.get("name") or matched_item.get("sourceName") or mod_ref)
                target_name = str(matched_item.get("targetName") or "")
                graph_reason = graph_reasons.get(target_name, {})
                predecessor_reasons = graph_reason.get("predecessors", []) if isinstance(graph_reason, dict) else []
                if predecessor_reasons:
                    final_reason = ",".join(sorted({
                        str(entry.get("reason")) for entry in predecessor_reasons if isinstance(entry, dict)
                    }))
                elif preserved_priority_basis and isinstance(matched_item.get("preservedMo2Priority"), int):
                    final_reason = "mo2_priority_snapshot_baseline_tie_break"
                elif preserved_priority_basis:
                    final_reason = "stable_order_after_mo2_snapshot_baseline"
                else:
                    final_reason = "stable_source_order_tie_break"
                final_record = {
                    "finalPosition": final_position,
                    "sourceMod": source_name,
                    "targetMod": target_name,
                    "reason": final_reason,
                    "preservedMo2Priority": matched_item.get("preservedMo2Priority"),
                    "predecessors": graph_reason.get("predecessors", []) if isinstance(graph_reason, dict) else [],
                    "graphPredecessors": graph_reason.get("predecessors", []) if isinstance(graph_reason, dict) else [],
                }
                final_reason_records.append(final_record)
                logger.debug(
                    "MO2 final priority position: position=%d source_mod=%s target_mod=%s reason=%s",
                    final_position, source_name, target_name, final_reason,
                )
            priority_order_details["finalPriorityOrderReasons"] = final_reason_records
        if (not priority_order_details.get("orderingEdgesApplied")
                and not priority_order_details.get("fileConflictEdgesApplied")):
            logger.info(
                "No additional Vortex before/after constraints or globally representable file winners were applied; the common active-profile requirement graph still supplies the base order (analyzed=%s no_match=%s ambiguous=%s unmapped_mo2_target=%s selected=%s rows=%s). Nexus page/file and plugin-master declarations are resolved independently and remain preserved in original companion metadata.",
                priority_order_details.get("rulesAnalyzed", 0),
                priority_order_details.get("rulesSkippedMissingReference", 0),
                priority_order_details.get("rulesSkippedAmbiguousReference", 0),
                priority_order_details.get("rulesSkippedUnmappedTarget", 0),
                rules_selected, priority_order_details.get("matchingRows", matching_rows),
            )
    else:
        known_priorities = [m["priority"] for m in matched]
        priority_order_basis = "source_priority"
        if matched and all(isinstance(x, int) for x in known_priorities):
            matched.sort(key=lambda item: item["priority"])
        else:
            matched.sort(key=lambda item: item["targetName"].casefold())
            priority_order_basis = "stable_name_fallback_no_source_priority"
            logger.warning("Source mod conflict priorities are incomplete; using stable alphabetical MO2 modlist order.")
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{target_name}.", suffix=".transfer", dir=target_dir.parent))
    created_separator_paths: list[Path] = []
    active_separator_folder_names: set[str] = set()
    dlc_cc_separator_details: dict[str, Any] | None = None
    try:
        mod_lines = [
            "# Created by Mod Manager Toolkit.",
            "# MO2 stores modlist.txt in reverse left-pane order: last entries appear at the top of the MO2 pane.",
            "# Native MO2 separators are +<name>_separator entries; '*' is reserved for foreign/DLC/Creation Club entries.",
        ]
        if source_manager == "vortex":
            create_requires_separators = transfer_selection["requires_separators"]
            vortex_group_lines, separator_details, created_separator_paths = _build_vortex_requires_modlist_entries(
                matched, priority_order_details, target_mods_dir,
                create_separators=create_requires_separators,
            )
            mod_lines.extend(vortex_group_lines)
            if priority_order_details is None:
                priority_order_details = {}
            priority_order_details["mo2RequiresSeparators"] = separator_details
            priority_order_details["mo2RequiresSeparatorCount"] = len(separator_details)
            active_separator_folder_names.update(
                str(detail.get("folderName")) for detail in separator_details if detail.get("folderName")
            )
            if create_requires_separators:
                logger.info(
                    "Created native MO2 requirement sections: separators=%d dependency_levels=%d",
                    len(separator_details), len((priority_order_details or {}).get("requiresLevels", [])),
                )
            else:
                logger.info(
                    "MO2 requirement separator creation disabled by user; no separator folders or rows were created, while the same hierarchical mod priority order and matching remain active: dependency_levels=%d",
                    len(priority_order_details.get("requiresLevels", [])),
                )
        else:
            # For an MO2 source, ``matched`` has already been sorted into the
            # visible left-pane order (top-to-bottom): source profile priorities
            # were normalized from MO2's reverse-stored modlist.txt earlier.
            # MO2's destination modlist.txt must be written bottom-to-top, so
            # reverse this normalized order exactly once at the file boundary.
            # Vortex and other non-MO2 sources keep their established ordering.
            # A Wabbajack list is its own source, but its profile is an MO2 profile.
            mo2_order = source_manager != "vortex" and str(profile.get("manager") or source_manager).casefold() == "mo2"
            modlist_file_order = list(reversed(matched)) if mo2_order else matched
            if mo2_order:
                logger.info(
                    "MO2 source pane order normalized and reversed once for target modlist.txt: "
                    "active_mods=%d top=%r bottom=%r",
                    len(matched),
                    matched[0].get("targetName") if matched else None,
                    matched[-1].get("targetName") if matched else None,
                )
            for item in modlist_file_order:
                mod_lines.append(("+" if item["enabled"] else "-") + item["targetName"])
        # Archive jobs are installed after the profile is created. Do not write
        # phantom modlist rows for them: MO2 should add the mod only after its
        # native installer has successfully created the actual mod directory.
        # Make all remaining installed target mods explicitly disabled in the new profile.
        for folder, _ini in sorted(target_index, key=lambda x: x[0].name.casefold()):
            # Native separator folders are UI group labels, never installed
            # mods. A leftover folder from an older profile/transfer must not
            # be emitted as a disabled row at the end of the new modlist.
            if folder.name.casefold().endswith("_separator"):
                continue
            if folder.name.casefold() not in used_targets:
                mod_lines.append("-" + folder.name)
        if source_manager == "vortex":
            create_dlc_cc_separator = bool(transfer_selection.get("requires_separators", False))
            dlc_cc_separator_details = _append_dlc_cc_separator(
                mod_lines, existing_dlc_cc_rows, target_mods_dir,
                created_separator_paths,
                create_separator=create_dlc_cc_separator,
            )
            if dlc_cc_separator_details is not None:
                separator_folder_name = dlc_cc_separator_details.get("folderName")
                if separator_folder_name:
                    active_separator_folder_names.add(str(separator_folder_name))
                if priority_order_details is None:
                    priority_order_details = {}
                priority_order_details["mo2DlcCcSeparator"] = dlc_cc_separator_details
                if not create_dlc_cc_separator:
                    logger.info(
                        "MO2 DLC/Creation Club separator creation disabled with Requires-level separators; preserved foreign game-owned rows without creating a separator folder or modlist entry: rows=%d",
                        len(existing_dlc_cc_rows),
                    )
            else:
                if priority_order_details is None:
                    priority_order_details = {}
                priority_order_details["mo2DlcCcSeparator"] = None
        _write_text_atomic(temporary / "modlist.txt", "\r\n".join(mod_lines) + "\r\n")
        # The profile-data writer prefers exact source-profile plugins.txt and
        # loadorder.txt members. It falls back to fields embedded in older state
        # snapshots when those files were not part of the package.
        settings = profile.get("settings") if isinstance(profile.get("settings"), dict) else {}
        archives_txt = settings.get("archivesTxt")
        if isinstance(archives_txt, str) and archives_txt.strip():
            _write_text_atomic(temporary / "archives.txt", archives_txt)
        lockedorder_txt = settings.get("lockedorderTxt")
        if isinstance(lockedorder_txt, str) and lockedorder_txt.strip():
            _write_text_atomic(temporary / "lockedorder.txt", lockedorder_txt)
        source_manager = str(manifest.get("source", {}).get("manager") or "unknown").casefold()
        game_metadata = manifest.get("game") if isinstance(manifest.get("game"), dict) else {}
        source_game_domain = str(game_metadata.get("domain") or profile.get("gameDomain") or "").strip().casefold()
        profile_data_stats = write_profile_payload_to_mo2(
            temporary, profile, members, transfer_selection, logger,
            source_manager=source_manager, game_id=source_game_domain,
            mo2_mods_root=target_mods_dir,
            mo2_overwrite_root=Path(target_paths["overwrite"]) if target_paths.get("overwrite") else None,
            # In a live Vortex -> MO2 transfer, the selected Vortex source
            # instance supplies the discovered game root for this exact game.
            # The same installation is used by the target MO2 instance; use it
            # only as the lowest-priority native Data Files origin. Offline
            # package/Collection imports without an authoritative game root
            # remain fail-closed and report unresolved native plugin origins.
            mo2_game_data_root=Path(source_game_root) if source_manager == "vortex" and source_game_root else None,
        )
        plugin_activation_incomplete = bool(
            source_manager.casefold() == "vortex"
            and transfer_selection.get("plugin_order", True)
            and source_game_domain in _BETHESDA_PLUGIN_GAME_DOMAINS
            and not profile_data_stats.get("pluginActivationImported")
        )
        plugin_order_unsupported = bool(profile_data_stats.get("pluginOrderUnsupportedReason"))
        morrowind_activation_incomplete = bool(
            source_game_domain == "morrowind"
            and transfer_selection.get("plugin_order", True)
            and int(profile_data_stats.get("pluginOrderWritten", 0) or 0) > 0
            and not profile_data_stats.get("pluginActivationVerified")
        )
        morrowind_filetime_incomplete = bool(
            source_game_domain == "morrowind"
            and transfer_selection.get("plugin_order", True)
            and int(profile_data_stats.get("pluginOrderWritten", 0) or 0) > 0
            and not profile_data_stats.get("pluginFileTimeOrderVerified")
        )
        if morrowind_filetime_incomplete:
            logger.warning(
                "Morrowind profile order/activation files were restored, but the complete MO2 plugin-origin File-Time order could not be verified. See pluginFileTimeDiagnostics; unresolved native or virtual origins were not stamped.",
            )
        if plugin_activation_incomplete:
            logger.warning(
                "Vortex -> MO2 plugin activation was not imported: selected Bethesda source profile has no readable explicit plugins.txt activation list; plugin enabled states were not guessed (game_domain=%s)",
                source_game_domain,
            )
        has_vortex_rules = any(
            isinstance(record, dict)
            and isinstance(record.get("extensions"), dict)
            and isinstance(record["extensions"].get("vortex"), dict)
            and bool(record["extensions"]["vortex"].get("modRules"))
            for record in manifest.get("mods", [])
        )
        has_vortex_file_overrides = any(
            isinstance(record, dict)
            and isinstance(record.get("extensions"), dict)
            and isinstance(record["extensions"].get("vortex"), dict)
            and bool(record["extensions"]["vortex"].get("fileOverrides"))
            for record in manifest.get("mods", [])
        )
        has_vortex_requirement_metadata = any(
            isinstance(record, dict) and (
                bool(record.get("nexusModPageRequirements"))
                or bool(record.get("nexusFileRequirements"))
                or bool(record.get("pluginMasterDependencies"))
            )
            for record in manifest.get("mods", [])
        )
        if source_game_domain == "morrowind":
            if profile_data_stats.get("pluginOrderWritten") and profile_data_stats.get("pluginActivationImported"):
                morrowind_plugin_note = (
                    "Morrowind's complete profile loadorder.txt and enabled-plugin list in the profile-local Morrowind.ini [Game Files] were written and read back. "
                    + ("Every resolved plugin origin received and passed the File-Time order check. "
                       if profile_data_stats.get("pluginFileTimeOrderVerified") else
                       "MO2 plugin-origin File-Time ordering remains incomplete; see pluginFileTimeDiagnostics. Unresolved or ambiguous origins were not stamped. ")
                )
            elif profile_data_stats.get("pluginOrderWritten"):
                activation_reason = str(
                    profile_data_stats.get("pluginActivationUnsupportedReason")
                    or "Activation could not be resolved from the selected source profile."
                )
                morrowind_plugin_note = (
                    "Morrowind's complete plugin order was restored to profile loadorder.txt, but plugin activation was not applied: "
                    + activation_reason + " The MO2 File-Time origin diagnostics are recorded separately."
                )
            else:
                morrowind_plugin_note = str(profile_data_stats.get("pluginOrderUnsupportedReason") or
                                            "Morrowind plugin order was not transferred because no valid Morrowind adapter payload was available.")
        else:
            morrowind_plugin_note = (
                "Vortex plugins.txt activation markers and loadorder.txt order are normalized into the target MO2 profile and verified by reading both generated files back."
                if source_manager.casefold() == "vortex" and profile_data_stats.get("pluginActivationImported")
                else "Plugin activation is copied only when the bundle contains an explicit plugins.txt activation list; a missing list in a selected Bethesda Vortex profile is reported as incomplete, and enabled states are never guessed."
            )
        notes = [
            ("Missing source mods were copied into the target MO2 mods folder." if include_mod_files
             else "Mod contents were not copied; only uniquely matched installed target mods were included in the profile."),
            morrowind_plugin_note,
            "FOMOD selections are preserved in companion metadata but are not re-run by MO2 automatically.",
            "Dependencies and non-native manager rules are preserved as companion metadata; they are not silently converted into installer or plugin rules.",
        ]
        if source_manager == "vortex" and (has_vortex_rules or has_vortex_requirement_metadata):
            notes.append("The Vortex -> MO2 base priority graph combines native Vortex requires, internal Nexus mod-page requirements, Nexus file requirements, and Bethesda plugin-master references. Only a unique target belonging to the selected Vortex game and active source profile, and successfully mapped to a destination MO2 mod, creates a dependency edge. Missing version metadata alone does not exclude an active mod when its identity is unique. Nexus file requirement definitions are treated as AND; alternatives within one definition are OR, and an ambiguous set of multiple active alternatives is not flattened into multiple mandatory edges. File requirements are used only when their owner Nexus file ID matches the currently installed file. Plugin masters are resolved by exact plugin filename; known game masters such as Skyrim.esm are ignored. Unresolved, ambiguous, external, stale-file, and non-transferred declarations remain in the original companion metadata and receive a specific diagnostic rather than a guessed edge. MO2 separator folders label each contiguous hierarchical requirement group in the left pane. The order is built top-to-bottom for the MO2 pane and reversed only when written to modlist.txt, which MO2 stores in reverse pane order. Explicit global Vortex before/after rules and consistent real-file winners remain stronger constraints and may correct the common requirement baseline. Native Vortex rule descriptors continue to use the configured shared Mod Matching rules where no unique native pointer exists; Nexus and plugin identities use their exact source identifiers.")
        if source_manager == "vortex" and has_vortex_file_overrides:
            if transfer_selection.get("mod_rules", True):
                notes.append("Vortex fileOverrides are compared against actual files in the active Vortex staging folders, using only complete, same-mod-type inventories. A global MO2 priority is created only when every shared file for a mod pair has one consistent explicit winner; mixed winners, incomplete scans, unresolved files or conflicts with a global rule are reported and are not flattened into a potentially incorrect global order. File-scoped Vortex rules remain preserved as metadata; no .mohidden files are guessed or created.")
            else:
                notes.append("Vortex fileOverrides and explicit before/after rules remain preserved as companion metadata but were not used to derive MO2 corrections because the mod-rules transfer option was disabled. Native Vortex requires relationships are still used for the hierarchical base sort.")
        if source_manager == "vortex" and priority_order_details:
            notes.append(
                f"Vortex -> MO2 requirement sort: total_requirement_edges={priority_order_details.get('requirementEdgesApplied', 0)}, "
                f"native_vortex_requires_edges={priority_order_details.get('nativeVortexRequiresEdges', 0)}, "
                f"nexus_mod_page_edges={priority_order_details.get('nexusModPageRequirementEdges', 0)}, "
                f"nexus_file_edges={priority_order_details.get('nexusFileRequirementEdges', 0)}, "
                f"plugin_master_edges={priority_order_details.get('pluginMasterRequirementEdges', 0)}, "
                f"requirements_retained={priority_order_details.get('requirementsRetainedAfterStrongConstraints', 0)}, "
                f"requirements_overridden={priority_order_details.get('requirementsOverriddenByStrongerConstraints', 0)}, "
                f"before_after_edges={priority_order_details.get('orderingEdgesApplied', 0)}, "
                f"file_override_edges={priority_order_details.get('fileConflictEdgesApplied', 0)}, "
                f"requirement_levels={priority_order_details.get('requiresLevelCount', 0)}, "
                f"mo2_separators={priority_order_details.get('mo2RequiresSeparatorCount', 0)}, "
                f"cycles={len(priority_order_details.get('cycles', []))}."
            )
        matching_options_report = {
            "rows": deepcopy(matching_context.rows),
            "filterLogicWithinRow": "AND",
            "rowLogic": "OR across all configured rows",
            "allConfiguredRowsEvaluated": True,
            "ambiguousAcrossRowsStopsMatching": True,
            "duplicateTargetProtection": True,
            "automaticIdentityShortcut": False,
            "matchingAuthority": "ModMatchingContext.find_candidates_across_rows",
        }
        report = {
            "sourceManager": source_manager,
            "sourceProfile": profile.get("name"),
            "targetProfile": target_name,
            "matchingOptions": matching_options_report,
            "modMappingTableSummary": deepcopy(vortex_mapping_summary) if source_manager == "vortex" else None,
            "modMappingTableFiles": deepcopy(vortex_mapping_files) if source_manager == "vortex" else {},
            "modMappingTableEntryCount": len(vortex_mapping_table) if source_manager == "vortex" else 0,
            "matchedMods": matched,
            "unmatchedMods": unmatched,
            "targetModsMarkedDisabled": max(0, len(target_index) - len(used_targets)),
            "pluginOrderWritten": int(profile_data_stats.get("pluginOrderWritten", 0) or 0),
            "modPriorityOrderBasis": priority_order_basis,
            "vortexRuleConversion": priority_order_details,
            "pluginActivationImported": bool(profile_data_stats.get("pluginActivationImported")),
            "pluginActivationVerified": bool(profile_data_stats.get("pluginActivationVerified")),
            "pluginOrderVerified": bool(profile_data_stats.get("pluginOrderVerified")),
            "pluginFileTimeOrderVerified": profile_data_stats.get("pluginFileTimeOrderVerified"),
            "pluginFileTimeIncomplete": morrowind_filetime_incomplete,
            "pluginFileTimeDiagnostics": deepcopy(profile_data_stats.get("pluginFileTimeDiagnostics")),
            "pluginActivationIncomplete": plugin_activation_incomplete,
            "morrowindActivationIncomplete": morrowind_activation_incomplete,
            "pluginActivationUnsupportedReason": profile_data_stats.get("pluginActivationUnsupportedReason"),
            "pluginOrderUnsupportedReason": profile_data_stats.get("pluginOrderUnsupportedReason"),
            "vortexModRulesPreserved": has_vortex_rules,
            "vortexFileOverridesPresent": has_vortex_file_overrides,
            "vortexFileOverrideAnalysisStatus": (
                "skipped_user_selection" if source_manager == "vortex" and not transfer_selection.get("mod_rules", True)
                else (priority_order_details or {}).get("fileConflictAnalysisStatus", "not_available")
            ),
            "notes": notes,
            "modFilesIncluded": bool(include_mod_files),
            "modFileCopy": dict(copied_mod_stats),
            "rootInjector": dict(root_injector_stats),
            "profileDataRestore": dict(profile_data_stats),
        }
        report["fomodVersionMatching"] = deepcopy(fomod_matching_stats)
        report["archiveFileInstaller"] = {"enabled": bool(archive_file_installer), "queued": len(archive_install_jobs), "queueRunsInsideMO2": True}
        _write_text_atomic(temporary / "transfer_report.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        os.replace(temporary, target_dir)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        for path in reversed(created_separator_paths):
            try:
                if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
                    path.rmdir()
            except OSError:
                pass
        logger.exception("Failed to create MO2 target profile: %s", target_dir)
        raise

    if source_manager == "vortex":
        cleanup_details = _cleanup_unused_vortex_requirement_separators(
            target_mods_dir, target_profiles_dir,
            active_separator_names=active_separator_folder_names,
            exclude_profile=target_dir,
        )
        if any(cleanup_details.values()):
            logger.info(
                "Cleaned obsolete MMT-generated Vortex requirement separators: removed=%d profile_rows_removed=%s backups=%d preserved_nonempty=%d rewrite_errors=%d",
                len(cleanup_details["removed"]),
                cleanup_details["profileRowsRemoved"],
                len(cleanup_details["profileBackups"]),
                len(cleanup_details["preservedNonEmpty"]),
                len(cleanup_details["profileRewriteErrors"]),
            )
        report["vortexRequirementSeparatorCleanup"] = cleanup_details
        report_path = target_dir / "transfer_report.json"
        try:
            _write_text_atomic(report_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        except OSError as exc:
            logger.warning("Could not update transfer report with separator cleanup details: %s", exc)

    if source_manager == "vortex":
        # Do not reconstruct identity from names here. The exact target paths
        # stored by the central mapping table are passed to companion metadata
        # application so it cannot make a second, potentially different match.
        selected_mod_refs = {
            str(mapping_entry.get("sourceRef"))
            for mapping_entry in mod_mapping_by_ref.values()
            if isinstance(mapping_entry, dict)
            and isinstance(mapping_entry.get("transfer"), dict)
            and isinstance(mapping_entry["transfer"].get("matchedEntry"), dict)
            and mapping_entry.get("sourceRef")
        }
        precomputed_target_by_mod_ref = {}
        for mapping_entry in mod_mapping_by_ref.values():
            if not isinstance(mapping_entry, dict):
                continue
            source_ref = str(mapping_entry.get("sourceRef") or "")
            target_mapping = mapping_entry.get("target") if isinstance(mapping_entry.get("target"), dict) else {}
            target_path = target_mapping.get("folderPath")
            if source_ref and target_path and source_ref in selected_mod_refs:
                precomputed_target_by_mod_ref[source_ref] = Path(str(target_path))
        logger.info(
            "Metadata application target map loaded from central Vortex -> MO2 Mod Mapping table: selected_refs=%d precomputed_targets=%d; no independent matching or name lookup",
            len(selected_mod_refs), len(precomputed_target_by_mod_ref),
        )
    else:
        selected_mod_refs = {str(item.get("modRef")) for item in matched if item.get("modRef")}
        target_folders_by_name = {folder.name.casefold(): folder for folder, _ini in target_index}
        precomputed_target_by_mod_ref = {
            str(item.get("modRef")): target_folders_by_name.get(str(item.get("targetName") or "").casefold())
            for item in matched if item.get("modRef")
        }
    deferred_metadata_plan = {
        "onlyModRefs": sorted(selected_mod_refs),
        "precomputedTargetByModRef": {
            str(source_ref): str(target_path)
            for source_ref, target_path in precomputed_target_by_mod_ref.items()
            if target_path is not None
        },
        "skipFomodRefs": sorted(selected_mod_refs - fomod_persist_safe_refs),
        "deferredUntilArchiveQueueCompletes": bool(archive_install_jobs),
    }
    if (source_manager != "vortex" and str(profile.get("manager") or source_manager).casefold() == "mo2"
            and all(isinstance(item.get("priority"), int) for item in profile_entries)):
        # MO2 puts every new mod at the end of the list. Remember the source
        # order (as in modlist.txt) so the installed archives can be moved there.
        ordered_entries = sorted(profile_entries, key=lambda item: item["priority"], reverse=True)
        deferred_metadata_plan["modOrder"] = [str(item.get("modRef")) for item in ordered_entries]
        deferred_metadata_plan["disabledRefs"] = [
            str(item.get("modRef")) for item in ordered_entries if item.get("enabled") is False
        ]
    if archive_install_jobs:
        # Phase 4 is intentionally deferred. A queued archive does not create
        # an MO2 IModInterface until MO2's own install pipeline has completed.
        # Applying metadata here would write against a folder that does not yet
        # exist (or accidentally bind it to a different pre-existing folder).
        metadata_result = {
            "updated": 0,
            "matchedOrPlanned": len(selected_mod_refs),
            "items": [],
            "deferred": True,
        }
        logger.info(
            "Deferring MO2 mod metadata until the native archive queue is terminal: matched_refs=%d queued_installs=%d",
            len(selected_mod_refs), len(archive_install_jobs),
        )
    else:
        metadata_result = apply_to_mo2(
            bundle_path, target_mods_dir, False, True, logger,
            only_mod_refs=selected_mod_refs,
            matching_rows=matching_rows,
            bundle_data=(manifest, members),
            precomputed_target_by_mod_ref=precomputed_target_by_mod_ref,
            skip_fomod_refs=(selected_mod_refs - fomod_persist_safe_refs),
        )
    archive_state_result: dict[str, Any] = {
        "enabled": False, "status": "skipped",
        "reason": "source manager is not Vortex", "checkedMods": 0,
        "linkedModsVerified": 0, "linksRepaired": 0, "archivesCopied": 0,
        "downloadSidecarsCreated": 0, "downloadSidecarsRepaired": 0,
        "alreadyInstalled": 0, "noArchiveReference": 0, "modsWithArchiveReference": 0,
        "archiveContentVerifiedCount": 0, "filenameOnlyVerifiedCount": 0,
        "unresolved": [], "items": [], "backups": [],
    }
    # A Wabbajack import names the archives of the mods that MMT installed itself.
    given_archives = {str(name).casefold() for name in source_archive_paths or {}}
    if source_manager == "vortex" or given_archives:
        archive_state_result = _repair_vortex_to_mo2_archive_state(
            matched if source_manager == "vortex" else [
                item for item in matched
                if str((((mods_by_id.get(str(item.get("modRef"))) or {}).get("archive")) or {}).get("fileName") or "")
                .replace("\\", "/").rsplit("/", 1)[-1].casefold() in given_archives
            ], mods_by_id, target_root, source_archive_paths,
            archive_selected=bool(transfer_selection.get("archive", True)),
            logger=logger, source_archive_conflicts=source_archive_conflicts,
        )
        report["mo2DownloadArchiveVerification"] = archive_state_result
        try:
            _write_text_atomic(
                target_dir / "transfer_report.json",
                json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            )
        except OSError as exc:
            logger.warning("Could not update transfer report with MO2 download archive verification: %s", exc)
    if source_manager == "vortex":
        _log_vortex_to_mo2_transfer_sample(
            logger, transfer_trace_sample,
            target_root=target_root, target_profile_dir=target_dir,
            target_profile_name=target_name,
        )
    report["metadataApply"] = {
        "updated": metadata_result.get("updated", 0),
        "matchedOrPlanned": metadata_result.get("matchedOrPlanned", 0),
        "status": "deferred_until_native_archive_installation_finishes" if metadata_result.get("deferred") else "completed",
    }
    metadata_incomplete = (
        False if metadata_result.get("deferred")
        else int(metadata_result.get("updated", 0)) < len(matched)
    )
    archive_state_incomplete = (
        bool(archive_state_result.get("enabled"))
        and bool(archive_state_result.get("unresolved"))
    )
    cleaner_requested = bool(transfer_selection.get("clean_all_separators", False))
    requirement_separators_enabled = bool(transfer_selection.get("requires_separators", False))
    if cleaner_requested and not requirement_separators_enabled:
        cleaner_details = _cleanup_all_mo2_separators(
            target_mods_dir, target_profiles_dir,
        )
        cleaner_details["enabled"] = True
        cleaner_details["status"] = (
            "completed_with_warnings"
            if cleaner_details.get("folderErrors") or cleaner_details.get("profileRewriteErrors")
            else "completed"
        )
        logger.info(
            "MO2 all-separator cleaner: moved=%d profile_rows_removed=%s backups=%d folder_errors=%d profile_errors=%d backup_directory=%s",
            len(cleaner_details.get("removed", [])),
            cleaner_details.get("profileRowsRemoved", []),
            len(cleaner_details.get("folderBackups", [])) + len(cleaner_details.get("profileBackups", [])),
            len(cleaner_details.get("folderErrors", [])),
            len(cleaner_details.get("profileRewriteErrors", [])),
            cleaner_details.get("backupDirectory"),
        )
    else:
        cleaner_details = {
            "enabled": False,
            "status": "skipped",
            "reason": (
                "requirement-level separators are enabled"
                if requirement_separators_enabled
                else "cleaner option was not selected"
            ),
            "removed": [],
            "folderBackups": [],
            "profileRowsRemoved": [],
            "profileBackups": [],
            "folderErrors": [],
            "profileRewriteErrors": [],
            "backupDirectory": None,
        }
    report["mo2AllSeparatorCleaner"] = cleaner_details
    if source_manager == "vortex":
        report["mo2DownloadArchiveVerification"] = archive_state_result
        vortex_mapping_table = _enrich_vortex_to_mo2_mapping_table(
            mod_mapping_by_ref,
            profile_dir=target_dir,
            matched=matched,
            metadata_result=metadata_result,
            archive_state_result=archive_state_result,
            priority_order_details=priority_order_details,
            priority_order_basis=priority_order_basis,
            profile_data_stats=profile_data_stats,
        )
        vortex_mapping_summary = _build_vortex_to_mo2_mapping_summary(
            vortex_mapping_table, matching_context.rows,
            initial_target_count=initial_target_count,
            final_target_count=len(target_index),
        )
        vortex_mapping_files = _write_vortex_to_mo2_mod_mapping_files(
            vortex_mapping_table, vortex_mapping_summary, matching_game_id, logger,
            target_catalog=initial_target_catalog,
        )
        report["modMappingTableSummary"] = deepcopy(vortex_mapping_summary)
        report["modMappingTableFiles"] = deepcopy(vortex_mapping_files)
        report["modMappingTableEntryCount"] = len(vortex_mapping_table)
        report["modMappingTableSchemaVersion"] = 1
    try:
        _write_text_atomic(target_dir / "transfer_report.json",
                           json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    except OSError as exc:
        logger.warning("Could not update transfer report with all-separator cleanup details: %s", exc)

    if metadata_incomplete:
        logger.warning("MO2 metadata application incomplete: updated=%d active_matches=%d",
                       metadata_result.get("updated", 0), len(matched))
    if archive_state_incomplete:
        logger.warning(
            "MO2 download archive verification incomplete: verified=%d unresolved=%d copied=%d repaired_sidecars=%d",
            archive_state_result.get("linkedModsVerified", 0),
            len(archive_state_result.get("unresolved", [])),
            archive_state_result.get("archivesCopied", 0),
            archive_state_result.get("downloadSidecarsRepaired", 0),
        )
    logger.info(
        "MO2 profile created: %s matched=%d unmatched=%d metadata_updated=%d mod_folders_copied=%d files_copied=%d",
        target_dir, len(matched), len(unmatched), metadata_result.get("updated", 0),
        copied_mod_stats["modsCopied"], copied_mod_stats["filesCopied"],
    )
    if report["pluginOrderWritten"] and not report["pluginActivationImported"]:
        logger.warning("Plugin load order was written, but the selected source profile did not contain a plugins.txt activation list")
    if unmatched:
        logger.warning(
            "MO2 profile created with %d unmatched source mod(s)", len(unmatched),
            extra=mod_issue_group_extra(
                "Unmatched source mods",
                [
                    {
                        "name": item.get("name") or item.get("modName") or item.get("source") or item.get("modRef") or "Unknown mod",
                        "file": item.get("archiveChecked") or item.get("archive") or "",
                        "details": str(item.get("status") or "not matched"),
                    }
                    for item in unmatched if isinstance(item, dict)
                ],
                issue="These source-profile mods could not be fully mapped or installed in the target MO2 profile.",
                details="See the per-mod details for the reported mapping or installation status.",
            ),
        )
    archive_queue_path = None
    if archive_install_jobs:
        try:
            deploy_mo2_archive_installer(target_root, logger)
            archive_queue_path = write_mo2_archive_queue(target_root, target_name, archive_install_jobs, logger)
        except (OSError, ValueError, RuntimeError) as exc:
            logger.exception("Could not stage MO2 archive installation queue")
            for job in archive_install_jobs:
                unmatched.append({"modRef": job.get("sourceModRef"), "name": job.get("modName"), "status": "archive_queue_stage_failed", "error": str(exc)})
            # Queue staging failed before MO2 could install anything. Preserve
            # the already matched target mods by applying metadata only to the
            # authoritative precomputed target map. Queued/missing source mods
            # are intentionally excluded and remain unresolved.
            try:
                metadata_result = apply_to_mo2(
                    bundle_path, target_mods_dir, False, True, logger,
                    only_mod_refs=selected_mod_refs,
                    matching_rows=matching_rows,
                    bundle_data=(manifest, members),
                    precomputed_target_by_mod_ref=precomputed_target_by_mod_ref,
                    skip_fomod_refs=(selected_mod_refs - fomod_persist_safe_refs),
                )
                metadata_incomplete = int(metadata_result.get("updated", 0) or 0) < len(selected_mod_refs)
                report["metadataApply"] = {
                    "updated": int(metadata_result.get("updated", 0) or 0),
                    "matchedOrPlanned": int(metadata_result.get("matchedOrPlanned", len(selected_mod_refs)) or 0),
                    "status": "existing_targets_only_after_archive_queue_stage_failure",
                }
                logger.info(
                    "Applied metadata to %d already-installed MO2 targets after archive queue staging failed; missing archive jobs were not treated as installed",
                    int(metadata_result.get("updated", 0) or 0),
                )
            except Exception as metadata_exc:
                metadata_result = {
                    "updated": 0,
                    "matchedOrPlanned": len(selected_mod_refs),
                    "items": [],
                    "error": str(metadata_exc),
                }
                metadata_incomplete = True
                report["metadataApply"] = {
                    "updated": 0,
                    "matchedOrPlanned": len(selected_mod_refs),
                    "status": "failed_after_archive_queue_stage_failure",
                    "error": str(metadata_exc),
                }
                logger.exception("Could not safely apply metadata to existing MO2 targets after archive queue staging failed")
            deferred_metadata_plan = None
    archive_preflight_plan = None
    if archive_file_installer:
        from .archive_preflight import build_archive_preflight_plan
        queued_by_ref = {
            str(job.get("sourceModRef") or ""): job
            for job in archive_install_jobs if isinstance(job, dict)
        }
        matched_refs = {
            str(item.get("modRef") or "")
            for item in matched if isinstance(item, dict) and item.get("modRef")
        }
        unmatched_by_ref = {
            str(item.get("modRef") or ""): item
            for item in unmatched if isinstance(item, dict) and item.get("modRef")
        }
        plan_items: list[dict[str, Any]] = []
        for entry in profile_entries:
            mod_ref = str(entry.get("modRef") or entry.get("id") or "").strip()
            record = mods_by_id.get(mod_ref, {}) if mod_ref else {}
            if not installs_from_archive(archive_file_installer, mod_ref, record):
                continue
            archive_data = record.get("archive") if isinstance(record.get("archive"), dict) else {}
            identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
            plan_items.append({
                "modRef": mod_ref,
                "name": str(record.get("name") or entry.get("name") or mod_ref),
                "version": str(record.get("version") or ""),
                "archiveFileName": archive_data.get("fileName") or archive_data.get("filename"),
                "archivePath": str(archive_preflight_by_ref.get(mod_ref) or "") or None,
                "nexusModId": identifiers.get("nexusModId") or archive_data.get("modId"),
                "nexusFileId": identifiers.get("nexusFileId") or archive_data.get("fileId"),
                "queueJob": queued_by_ref.get(mod_ref),
                "targetInstalled": mod_ref in matched_refs,
                "reason": str((unmatched_by_ref.get(mod_ref) or {}).get("status") or ""),
                "ambiguous": bool((unmatched_by_ref.get(mod_ref) or {}).get("status") in {
                    "duplicate_target_mapping", "ambiguous_multiple_targets", "ambiguous_matching",
                }),
            })
        archive_preflight_plan = build_archive_preflight_plan(
            plan_items, target_manager="MO2", game_domain=str(matching_game_id or ""),
        )
        report["archiveFileInstaller"]["preflight"] = deepcopy(archive_preflight_plan)

    result = {
        "operation": "bundle_to_mo2",
        "targetInstance": str(target_root),
        "targetProfile": str(target_dir),
        "targetModsDir": str(target_mods_dir),
        "deferredMetadata": deferred_metadata_plan if archive_queue_path else None,
        "sourceActiveMods": sum(1 for entry in profile_entries if entry.get("enabled") is True),
        "sourceProfileMembers": len(profile_entries),
        "excludedDisabledOrUnknown": excluded_non_active,
        "matchedMods": len(matched),
        "unmatchedMods": unmatched,
        "pluginOrderWritten": int(profile_data_stats.get("pluginOrderWritten", 0) or 0),
        "pluginActivationImported": report["pluginActivationImported"],
        "pluginActivationVerified": report["pluginActivationVerified"],
        "pluginOrderVerified": report["pluginOrderVerified"],
        "pluginFileTimeOrderVerified": profile_data_stats.get("pluginFileTimeOrderVerified"),
        "pluginFileTimeIncomplete": morrowind_filetime_incomplete,
        "pluginFileTimeDiagnostics": deepcopy(profile_data_stats.get("pluginFileTimeDiagnostics")),
        "pluginActivationIncomplete": plugin_activation_incomplete,
        "pluginOrderUnsupportedReason": profile_data_stats.get("pluginOrderUnsupportedReason"),
        "modPriorityOrderBasis": priority_order_basis,
        "vortexRuleConversion": priority_order_details,
        "metadataUpdated": metadata_result.get("updated", 0),
        "mo2DownloadArchiveVerification": archive_state_result,
        "modMappingTableSummary": deepcopy(vortex_mapping_summary) if source_manager == "vortex" else None,
        "modMappingTableFiles": deepcopy(vortex_mapping_files) if source_manager == "vortex" else {},
        "modMappingTableEntryCount": len(vortex_mapping_table) if source_manager == "vortex" else 0,
        "modFilesIncluded": bool(include_mod_files),
        "modFilesCopied": copied_mod_stats["modsCopied"],
        "modFilesCopiedCount": copied_mod_stats["filesCopied"],
        "fomodVersionMatching": deepcopy(fomod_matching_stats),
        "archiveInstallQueue": len(archive_install_jobs) if archive_queue_path else 0,
        "archiveInstallQueuePath": str(archive_queue_path) if archive_queue_path else None,
        "archiveInstallQueueJobs": deepcopy(archive_install_jobs) if archive_queue_path else [],
        "archivePreflightPlan": deepcopy(archive_preflight_plan),
        "modFilesCopiedBytes": copied_mod_stats["bytesCopied"],
        "rootInjector": root_injector_stats,
        "profileDataRestore": dict(profile_data_stats),
        "status": "created_with_warnings" if (unmatched or metadata_incomplete or plugin_activation_incomplete or plugin_order_unsupported or morrowind_activation_incomplete or morrowind_filetime_incomplete or archive_state_incomplete) else "created",
        "report": report,
    }
    if archive_queue_path:
        return result  # MO2 installs mods first; finalize_mo2_archive_install_metadata() adds the tools
    return register_mo2_tools_after_transfer(result, manifest, logger)



def _place_installed_mods(
    modlist: Path, order: list[str], disabled_refs: set[str], target_map: dict[str, Path],
    installed_by_source: dict[str, str], logger: logging.Logger,
) -> int:
    """Move archive-installed mods to their place in the source order.

    Only the rows of these new mods change. MO2 must be closed, because it
    writes modlist.txt when it exits.
    """
    if not order or not installed_by_source:
        return 0
    try:
        rows = modlist.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError) as exc:
        logger.warning("Could not read the MO2 mod list to sort the installed mods: %s", exc)
        return 0
    names = {ref: target_map[ref].name for ref in order if ref in target_map}
    moving = {names[ref].casefold() for ref in installed_by_source if ref in names}

    def key(row: str) -> str:
        return row[1:].casefold() if row[:1] in {"+", "-"} else ""

    kept = [row for row in rows if key(row) not in moving]
    position = None
    placed = 0
    # Walk upwards, so the next mod of the source order is always in place already.
    for ref in reversed(order):
        name = names.get(ref)
        if name is None:
            continue
        if ref in installed_by_source:
            if position is None:
                # Nothing below it: stay below the last mod of the source order.
                used = {value.casefold() for value in names.values()} - moving
                last = [index for index, row in enumerate(kept) if key(row) in used]
                position = last[-1] + 1 if last else sum(1 for row in kept if not key(row))
            kept.insert(position, ("-" if ref in disabled_refs else "+") + name)
            placed += 1
        else:
            position = next((index for index, row in enumerate(kept) if key(row) == name.casefold()), position)
    try:
        _write_text_atomic(modlist, "\r\n".join(kept) + "\r\n")
    except OSError as exc:
        logger.warning("Could not sort the installed mods in the MO2 mod list: %s", exc)
        return 0
    logger.info("Archive-installed mods moved to their place in the source order: %d", placed)
    return placed


def finalize_mo2_archive_install_metadata(
    import_result: dict[str, Any],
    queue_result: dict[str, Any],
    bundle_path: str | Path,
    logger: logging.Logger,
    *,
    bundle_data: tuple[dict[str, Any], dict[str, bytes]] | None = None,
    matching_rows: list[list[str]] | None = None,
) -> dict[str, Any]:
    """Apply Phase 4 metadata only after MO2 confirms real installed mod entries.

    Existing Mod Matching targets are retained from the original match table.
    Newly installed targets are added only from successful queue results whose
    reported MO2 mod key resolves to an actual directory under the selected
    instance's Mods directory. A failed/cancelled/incomplete queue job never
    receives the source mod's metadata.
    """
    plan = import_result.get("deferredMetadata")
    if not isinstance(plan, dict):
        return import_result
    target_mods_dir = Path(str(import_result.get("targetModsDir") or "")).expanduser().resolve()
    if not target_mods_dir.is_dir():
        raise RuntimeError(f"MO2 target Mods directory is missing during metadata finalization: {target_mods_dir}")

    selected_refs = {str(value) for value in plan.get("onlyModRefs", []) if str(value)}
    target_map: dict[str, Path] = {}
    raw_map = plan.get("precomputedTargetByModRef")
    if isinstance(raw_map, dict):
        for source_ref, raw_target in raw_map.items():
            candidate = Path(str(raw_target)).expanduser()
            try:
                resolved = candidate.resolve(strict=True)
                resolved.relative_to(target_mods_dir.resolve(strict=True))
            except (OSError, RuntimeError, ValueError):
                logger.warning(
                    "Skipping stale or unsafe pre-matched MO2 metadata target: source_ref=%s path=%s",
                    source_ref, raw_target,
                )
                continue
            if resolved.is_dir() and not resolved.is_symlink():
                target_map[str(source_ref)] = resolved

    skip_fomod_refs = {str(value) for value in plan.get("skipFomodRefs", []) if str(value)}
    jobs = [job for job in queue_result.get("jobs", []) if isinstance(job, dict)] if isinstance(queue_result, dict) else []
    job_results: list[dict[str, Any]] = []
    installed_by_source: dict[str, str] = {}

    # Phase 3 is over. Now perform a SECOND configured Mod Matching pass over
    # the actual MO2 folders created by the native queue. The queue's installed
    # key only defines which new folders are eligible for this pass; it is not
    # accepted as a matching result. The configured rows must independently
    # identify each source record and the reported installed folder uniquely.
    if bundle_data is None:
        post_manifest, _post_members = _manifest_and_members(Path(bundle_path).expanduser().resolve())
    else:
        post_manifest = bundle_data[0]
    source_records = {
        str(item.get("id")): item for item in (post_manifest.get("mods", []) if isinstance(post_manifest, dict) else [])
        if isinstance(item, dict) and item.get("id") not in (None, "")
    }
    profile_rows = post_manifest.get("profiles") if isinstance(post_manifest, dict) else []
    source_profile = next((item for item in profile_rows if isinstance(item, dict)), {}) if isinstance(profile_rows, list) else {}
    game_metadata = post_manifest.get("game") if isinstance(post_manifest, dict) and isinstance(post_manifest.get("game"), dict) else {}
    matching_game_id = source_profile.get("gameDomain") or game_metadata.get("domain")
    matching_context = ModMatchingContext(matching_rows, logger, game_id=matching_game_id)
    eligible_new_targets: dict[str, Path] = {}
    job_by_source: dict[str, dict[str, Any]] = {}
    source_job_names_by_target: dict[str, list[str]] = {}
    for job in jobs:
        source_ref = str(job.get("sourceModRef") or "").strip()
        status = str(job.get("status") or "queued").casefold()
        installed_key = str(job.get("installedMod") or "").strip()
        target_path = target_mods_dir / installed_key if installed_key else None
        target_exists = False
        if status == "completed" and source_ref and target_path is not None:
            try:
                resolved = target_path.resolve(strict=True)
                resolved.relative_to(target_mods_dir.resolve(strict=True))
                target_exists = resolved.is_dir() and not resolved.is_symlink()
            except (OSError, RuntimeError, ValueError):
                target_exists = False
            if target_exists:
                eligible_new_targets[installed_key] = resolved
                job_by_source[source_ref] = job
                source_job_name = str(job.get("sourceModName") or "").strip()
                if source_job_name:
                    source_job_names_by_target.setdefault(installed_key, []).append(source_job_name)
        job_results.append({
            "sourceModRef": source_ref or None,
            "status": status,
            "installedMod": installed_key or None,
            "targetExists": target_exists,
            "targetVerified": False,
            "postInstallMatch": "pending" if target_exists else "not_eligible",
            "error": job.get("error") or job.get("warning"),
        })

    # Build the fresh destination inventory from the just-installed MO2 mod
    # folders. All completed queue targets participate in the same catalogue,
    # so duplicate/newly-colliding identities stay ambiguous instead of being
    # assigned in queue order.
    for installed_key, folder in sorted(eligible_new_targets.items(), key=lambda item: item[0].casefold()):
        ini = _read_ini(folder / "meta.ini")
        general = ini["General"] if ini.has_section("General") else None
        custom = _metadata_section(ini)
        name_aliases = [folder.name]
        for alias in (
            *source_job_names_by_target.get(installed_key, []),
            _get(custom, "sourcefoldername"), _get(custom, "customfilename"), _get(custom, "modname"),
        ):
            alias_text = str(alias or "").strip()
            if alias_text and alias_text.casefold() not in {value.casefold() for value in name_aliases}:
                name_aliases.append(alias_text)
        matching_context.add_target(folder.name, (folder, ini), name_aliases=name_aliases, version=_get(general, 'version') or _get(custom, 'version'), nexus_mod_id=_get(general, 'modid', 'nexusmodid') if _get(general, 'modid', 'nexusmodid') is not None else _get(custom, 'nexusmodid', 'modid'), file_id=_get(custom, 'nexusfileid', 'fileid') or _get(general, 'fileid'), field_sources={'name': 'MO2 installed mod folder / Bridge Metadata aliases', 'version': 'MO2 [General].version or [Bridge Metadata].version', 'archive_filename': 'MO2 [General].installationFile/archive or [Bridge Metadata].archiveName', 'nexus_mod_id': 'MO2 [General].modid or [Bridge Metadata].nexusModId', 'file_id': 'MO2 [Bridge Metadata].nexusFileId or [General].fileid'}, archive_file_metadata={'fileName': _get(general, 'installationfile', 'archive', 'archivefile', 'filename') or _get(custom, 'archivename', 'installationfile', 'filename'), 'format': None, 'sizeBytes': None})

    post_install_matches: dict[str, str] = {}
    claimed_new_targets: dict[str, str] = {}
    for source_ref, job in sorted(job_by_source.items(), key=lambda item: item[0].casefold()):
        installed_key = str(job.get("installedMod") or "").strip()
        source_record = source_records.get(source_ref)
        match_status = "source_record_missing"
        candidates: list[tuple[str, Any]] = []
        if isinstance(source_record, dict) and installed_key:
            strip_mod_name_version_suffix_fields(source_record)
            candidates = matching_context.find_candidates_across_rows(
                source_record, logger=logger, target_label="MO2 post-install targets",
            )
            if matching_context.last_ambiguous:
                match_status = "ambiguous_post_install_matching"
            elif len(candidates) == 1 and str(candidates[0][0]) == installed_key:
                previous_source = claimed_new_targets.get(installed_key)
                if previous_source and previous_source != source_ref:
                    match_status = "duplicate_post_install_target_claim"
                else:
                    target_path = eligible_new_targets[installed_key]
                    target_map[source_ref] = target_path
                    selected_refs.add(source_ref)
                    # MO2's native installer saved its own FOMOD selections.
                    # They must not be overwritten by the source profile JSON.
                    skip_fomod_refs.add(source_ref)
                    installed_by_source[source_ref] = installed_key
                    post_install_matches[source_ref] = installed_key
                    claimed_new_targets[installed_key] = source_ref
                    match_status = "matched_unique_configured_rows"
            elif len(candidates) == 1:
                match_status = "matched_different_new_target_than_install_job"
            else:
                match_status = "no_unique_post_install_match"
        logger.info(
            "Second MO2 Mod Matching pass: source_ref=%s installed_key=%s result=%s candidates=%s rows=%s",
            source_ref, installed_key, match_status,
            [str(key) for key, _value in candidates], matching_context.rows,
        )
        for item in job_results:
            if item.get("sourceModRef") == source_ref:
                item["targetVerified"] = match_status == "matched_unique_configured_rows"
                item["postInstallMatch"] = match_status
                if match_status != "matched_unique_configured_rows" and not item.get("error"):
                    item["error"] = match_status
                break

    logger.info(
        "Second MO2 Mod Matching pass completed: initial_matches_retained=%d completed_install_targets=%d newly_matched=%d unresolved=%d; metadata has not been written yet; FOMOD Version Matching is not rerun",
        len(target_map) - len(post_install_matches), len(eligible_new_targets),
        len(post_install_matches), len(eligible_new_targets) - len(post_install_matches),
    )
    mods_placed = _place_installed_mods(
        Path(str(import_result.get("targetProfile") or "")) / "modlist.txt",
        [str(ref) for ref in plan.get("modOrder", [])], {str(ref) for ref in plan.get("disabledRefs", [])},
        target_map, installed_by_source, logger,
    )
    # The target folder map is deliberately authoritative: no second matcher,
    # fuzzy name search or fallback lookup is allowed during metadata writing.
    target_map = {ref: path for ref, path in target_map.items() if ref in selected_refs}
    metadata_result = apply_to_mo2(
        Path(bundle_path).expanduser().resolve(), target_mods_dir,
        False, True, logger,
        only_mod_refs=selected_refs,
        matching_rows=matching_rows,
        bundle_data=bundle_data,
        precomputed_target_by_mod_ref=target_map,
        skip_fomod_refs=skip_fomod_refs,
    )

    # Phase 5 read-back: re-open every target meta.ini written in Phase 4.
    # This verifies the actual files, not only the in-memory write counter.
    verification_items: list[dict[str, Any]] = []
    for source_ref, raw_target in sorted(target_map.items()):
        target_path = Path(raw_target)
        verified = False
        error = None
        try:
            resolved = target_path.resolve(strict=True)
            resolved.relative_to(target_mods_dir.resolve(strict=True))
            meta_path = resolved / "meta.ini"
            if meta_path.is_symlink() or not meta_path.is_file():
                raise OSError("MO2 meta.ini is missing or unsafe after metadata application")
            readback = _read_ini(meta_path)
            bridge = readback["Bridge Metadata"] if readback.has_section("Bridge Metadata") else {}
            if not _get(bridge, "schemaVersion") or not _get(bridge, "sourceManager"):
                raise ValueError("MO2 metadata read-back is missing the Toolkit schema/source marker")
            verified = True
        except (OSError, RuntimeError, ValueError, configparser.Error) as exc:
            error = str(exc)
        verification_items.append({
            "sourceRef": source_ref,
            "target": str(target_path),
            "verified": verified,
            "error": error,
        })
    metadata_verified = sum(1 for item in verification_items if item.get("verified"))
    metadata_verification_failed = [item for item in verification_items if not item.get("verified")]
    metadata_write_count_mismatch = int(metadata_result.get("updated", 0) or 0) != len(target_map)
    metadata_verification_status = (
        "verified" if not metadata_verification_failed and not metadata_write_count_mismatch
        else "verified_with_warnings"
    )
    report_path = Path(str(import_result.get("targetProfile") or "")) / "transfer_report.json"
    report = {}
    try:
        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    except (OSError, ValueError, TypeError):
        report = {}
    report["archiveInstallation"] = {
        "status": str(queue_result.get("bridgeWaitStatus") or ("completed" if queue_result.get("finished") else "incomplete")),
        "finished": bool(queue_result.get("finished")),
        "jobs": job_results,
        "confirmedInstalled": sum(1 for job in job_results if job.get("targetVerified")),
        "placedInSourceOrder": mods_placed,
        "failed": sum(1 for job in job_results if job.get("status") == "failed"),
        "cancelled": sum(1 for job in job_results if job.get("status") == "cancelled"),
    }
    report["postInstallModMatching"] = {
        "status": "completed",
        "matchingRows": deepcopy(matching_context.rows),
        "initialMatchedRefsRetained": sorted(
            str(ref) for ref in (plan.get("onlyModRefs", []) or [])
            if str(ref) in target_map and str(ref) not in post_install_matches
        ),
        "newlyInstalledRefs": sorted(job_by_source),
        "newlyMatchedRefs": sorted(post_install_matches),
        "finalMatchedRefs": sorted(target_map),
        "fomodVersionMatchingRerun": False,
    }
    report["metadataApply"] = {
        "updated": int(metadata_result.get("updated", 0) or 0),
        "matchedOrPlanned": int(metadata_result.get("matchedOrPlanned", len(selected_refs)) or 0),
        "status": "completed_after_native_installation",
        "targetRefs": len(target_map),
    }
    report["metadataVerification"] = {
        "status": metadata_verification_status,
        "verified": metadata_verified,
        "failed": len(metadata_verification_failed),
        "items": verification_items,
    }
    try:
        _write_text_atomic(report_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    except OSError as exc:
        logger.warning("Could not update MO2 transfer report after metadata finalization: %s", exc)

    import_result["metadataUpdated"] = int(metadata_result.get("updated", 0) or 0)
    import_result["metadataFinalization"] = {
        "status": "completed",
        "selectedRefs": len(selected_refs),
        "verifiedTargetRefs": len(target_map),
        "installedJobs": sum(1 for item in job_results if item.get("targetVerified")),
        "failedJobs": sum(1 for item in job_results if item.get("status") == "failed"),
        "cancelledJobs": sum(1 for item in job_results if item.get("status") == "cancelled"),
        "unresolvedJobs": sum(1 for item in job_results if not item.get("targetVerified") and item.get("status") not in {"failed", "cancelled"}),
        "metadataVerification": {
            "status": metadata_verification_status,
            "verified": metadata_verified,
            "failed": len(metadata_verification_failed),
        },
        "metadataResult": metadata_result,
    }
    import_result["postInstallModMatching"] = deepcopy(report["postInstallModMatching"])
    import_result["deferredMetadata"] = None
    import_result["report"] = report
    if any(not item.get("targetVerified") for item in job_results) or metadata_verification_failed:
        import_result["status"] = "created_with_warnings"
    return register_mo2_tools_after_transfer(import_result, post_manifest, logger)


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8", newline="")
    os.replace(temporary, path)


def prepare_vortex_handoff(bundle: str | Path, target_user_data: str | Path,
                           output_dir: str | Path, downloads_dir: str | Path | None,
                           logger: logging.Logger, target_profile_name: str | None = None,
                           archive_paths: dict[str, Path] | None = None,
                           progress_callback: Callable[[int, int, str, str], None] | None = None,
                           source_mods_root: str | Path | None = None,
                           auto_root_injector: bool = True,
                           selection: dict[str, bool] | None = None,
                           bundle_data: tuple[dict[str, Any], dict[str, bytes]] | None = None,
                           cancel_check: Callable[[], None] | None = None) -> dict[str, Any]:
    """Prepare a Vortex import handoff without editing Vortex's live LevelDB state."""
    target_root = Path(target_user_data).expanduser().resolve()
    if not target_root.is_dir():
        raise FileNotFoundError(f"Target Vortex --user-data folder does not exist: {target_root}")
    output = Path(output_dir).expanduser().resolve()
    if bundle_data is None:
        manifest, members = _manifest_and_members(Path(bundle))
    else:
        manifest, members = bundle_data
        if not isinstance(manifest, dict) or not isinstance(members, dict):
            raise ValueError("The prevalidated bundle data is malformed.")
    if selection is not None:
        chosen = normalize_selection(selection)
        manifest = apply_manifest_selection(manifest, chosen, logger)
        filtered_members: dict[str, bytes] = {}
        for member, payload in members.items():
            if member.startswith("profile-data/saves/") and not chosen["save_games"]:
                continue
            if member.startswith("profile-data/game-settings/") and not chosen["game_settings"]:
                continue
            if member.startswith("profile-data/plugin-order/") and not chosen["plugin_order"]:
                continue
            filtered_members[member] = payload
        members = filtered_members
    # Old bundles may carry a now-retired extension payload. It is intentionally
    # discarded even when no explicit transfer-selection override was supplied.
    members = {member: payload for member, payload in members.items()
               if str(member).replace("\\", "/").casefold() != "loot/userlist.yaml"}
    if output.exists():
        raise FileExistsError(f"Vortex handoff output already exists: {output}")

    mods_root = Path(downloads_dir).expanduser().resolve() if downloads_dir else None
    archive_paths = archive_paths or {}
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}.", suffix=".handoff", dir=output.parent))
    copied_archives: list[str] = []
    missing_archives: list[str] = []
    try:
        archive_dir = temporary / "archives"
        archive_dir.mkdir()
        handoff_records = [record for record in manifest.get("mods", []) if isinstance(record, dict)]
        handoff_total = len(handoff_records)
        manifest_extensions = manifest.get("extensions") if isinstance(manifest.get("extensions"), dict) else {}
        handoff_selection = manifest_extensions.get("transferSelection") if isinstance(manifest_extensions.get("transferSelection"), dict) else {}
        archive_selection_enabled = bool(handoff_selection.get("archive", True))
        if progress_callback:
            progress_callback(0, handoff_total, "Starting handoff", "metadata")
        for handoff_index, record in enumerate(handoff_records, start=1):
            try:
                if cancel_check:
                    cancel_check()
                archive = record.get("archive") if isinstance(record, dict) else None
                filename = archive.get("fileName") if isinstance(archive, dict) else None
                if not archive_selection_enabled:
                    continue
                source_manager = str((manifest.get("source") or {}).get("manager") or "").casefold()
                root_repack_candidate = bool(
                    auto_root_injector and source_manager == "mo2" and is_root_mod(record)
                    and archive_selection_enabled
                )
                if not filename and not root_repack_candidate:
                    continue
                basename = Path(str(filename or "").replace("\\", "/")).name if filename else ""
                if filename and (not basename or basename in {".", ".."}):
                    continue
                root_archive_created = False
                if root_repack_candidate:
                    source_mod_folder = source_folder_for_record(record, "mo2", source_mods_root)
                    if source_mod_folder is not None:
                        safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", str(record.get("name") or "root_mod")).strip("._-")[:72] or "root_mod"
                        generated_name = f"MVTB_RootInjector_{safe_stem}_{len(copied_archives)+1:03d}.zip"
                        destination = archive_dir / generated_name
                        mo2_extension = (record.get("extensions") or {}).get("mo2", {}) if isinstance(record.get("extensions"), dict) else {}
                        has_root_folder = bool(mo2_extension.get("hasRootFolder")) if isinstance(mo2_extension, dict) else False
                        create_vortex_engine_injector_archive(
                            source_mod_folder, destination, has_root_folder, logger, cancel_check=cancel_check,
                        )
                        archive_record = record.get("archive")
                        if not isinstance(archive_record, dict):
                            archive_record = {}
                            record["archive"] = archive_record
                        archive_record["fileName"] = generated_name
                        archive_record["format"] = "zip"
                        archive_record["includedInBundle"] = False
                        copied_archives.append(generated_name)
                        root_archive_created = True
                        logger.info("Root Builder mod repacked for Vortex as Engine Injector: %s -> %s",
                                    record.get("name"), generated_name)
                    else:
                        logger.warning("Root mod '%s' could not be repacked: MO2 source folder not found", record.get("name"))
                if not root_archive_created:
                    source = archive_paths.get(basename) if basename else None
                    if source is not None and not source.is_file():
                        source = None
                    if source is None:
                        source = mods_root / basename if mods_root and basename else None
                    if source and source.is_file():
                        destination = archive_dir / basename
                        if not destination.exists():
                            _copy_file_cancellable(source, destination, cancel_check=cancel_check)
                        copied_archives.append(basename)
                        logger.info("Added archive to Vortex handoff: %s", basename)
                    else:
                        missing_archives.append(basename)
                        logger.warning("Source archive unavailable for Vortex handoff: %s", basename)
            finally:
                if progress_callback:
                    try:
                        progress_callback(handoff_index, handoff_total, str(record.get("name") or record.get("id") or ""), "metadata")
                    except OperationCancelled:
                        raise
                    except Exception:
                        logger.debug("Handoff progress callback failed", exc_info=True)

        if cancel_check:
            cancel_check()
        # Write the human-readable manifest after generated Engine Injector archive
        # filenames have been reflected in its archive metadata.
        handoff_bundle = temporary / "profile.mvtb"
        create_bundle(handoff_bundle, manifest, extra_files=members, logger=logger)
        (temporary / "profile.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        source_game_domain = str(
            (manifest.get("game") or {}).get("domain")
            if isinstance(manifest.get("game"), dict) else ""
        ).strip().casefold()
        selected_plugin_order = bool(handoff_selection.get("plugin_order", True))
        morrowind_manual_plugin_order = bool(
            source_game_domain == "morrowind" and selected_plugin_order
        )
        readme = [
            "VORTEX PROFILE TRANSFER HANDOFF",
            "================================",
            "",
            f"Source manager: {manifest.get('source', {}).get('manager')}",
            f"Source profile: {manifest.get('source', {}).get('profileName')}",
            f"Intended target profile: {target_profile_name or manifest.get('source', {}).get('profileName')}",
            f"Game: {manifest.get('game', {}).get('domain')}",
            "",
            "This folder is a safe handoff package. It does NOT modify Vortex state.v2.",
            "Read PROFILE_IN_VORTEX_AKTIVIEREN_DE.txt for the complete German step-by-step guide.",
            "Install the archives folder in Vortex, create and activate the target profile, enable the intended mods, then deploy.",
            "Review FOMOD choices manually; saved installer selections are reference metadata and are not replayed automatically.",
            ("Morrowind plugin activation/order is not applied by this manual handoff: Vortex stores it in the profile's persistent.loadOrder state. Use the direct Vortex import path for that manager-native state."
             if morrowind_manual_plugin_order else "Plugin activation/order follows the profile files listed in profile.mvtb."),
            "Check transfer_report.json for missing archives before finishing the profile.",
            "Use profile.json/profile.mvtb as the reference for metadata, installer choices and rules.",
            "",
            f"Archives copied: {len(copied_archives)}",
            f"Archives missing: {len(missing_archives)}",
            "",
        ]
        (temporary / "IMPORT_INSTRUCTIONS.txt").write_text("\r\n".join(readme) + "\r\n", encoding="utf-8")
        (temporary / "PROFILE_IN_VORTEX_AKTIVIEREN_DE.txt").write_text(
            VORTEX_PROFILE_ACTIVATION_GUIDE_DE, encoding="utf-8", newline="\r\n"
        )
        handoff_status = "handoff_prepared_with_missing_archives" if missing_archives else "handoff_prepared"
        report = {
            "status": handoff_status,
            "targetVortexUserData": str(target_root),
            "intendedTargetProfile": target_profile_name or manifest.get("source", {}).get("profileName"),
            "targetStateModified": False,
            "sourceManager": manifest.get("source", {}).get("manager"),
            "sourceProfile": manifest.get("source", {}).get("profileName"),
            "archiveCountCopied": len(copied_archives),
            "archiveCountExpected": len({
                Path(str((record.get("archive") or {}).get("fileName", "")).replace("\\", "/")).name
                for record in manifest.get("mods", [])
                if isinstance(record, dict) and isinstance(record.get("archive"), dict)
                and (record.get("archive") or {}).get("fileName")
            }),
            "copiedArchives": sorted(set(copied_archives), key=str.casefold),
            "missingArchives": sorted(set(missing_archives), key=str.casefold),
            "rootInjectorMods": [str(record.get("name") or record.get("id")) for record in handoff_records
                                 if auto_root_injector and is_root_mod(record)],
            "rootInjectorArchivesCreated": [name for name in copied_archives if name.startswith("MVTB_RootInjector_")],
            "bundleMembers": sorted(members),
            "dataSelection": normalize_selection(selection) if selection is not None else None,
            "manualVortexStepsRequired": True,
            "pluginOrderTransferStatus": (
                "not_applied_manual_handoff" if morrowind_manual_plugin_order
                else "included_in_profile_bundle" if selected_plugin_order else "not_selected"
            ),
            "pluginOrderWarning": (
                "Morrowind profile load order is stored in Vortex persistent.loadOrder[profileId]. "
                "This manual handoff does not write Vortex state.v2, so the bundled Morrowind order sidecar "
                "is reference data only and must not be reported as applied. Use the direct Vortex CLI/LevelDB "
                "profile-import path for a verified manager-native load-order write."
                if morrowind_manual_plugin_order else None
            ),
            "notes": ["Vortex live LevelDB is not modified by this tool.",
                      "Vortex imports mods from archives; profile creation and activation remain in-app steps."],
        }
        (temporary / "transfer_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, output)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        logger.exception("Vortex handoff preparation failed: %s", output)
        raise
    logger.info("Vortex handoff prepared: %s archives_copied=%d missing=%d",
                output, len(copied_archives), len(missing_archives))
    return {"operation": "prepare_vortex_handoff", "output": str(output), **report}


def export_mo2_bundle(instance: str | Path, profile_name: str, game_domain: str,
                      output: Path, logger: logging.Logger,
                      downloads_dir: str | Path | None = None,
                      selection: dict[str, bool] | None = None,
                      progress_callback: Callable[[int, int, str, str], None] | None = None,
                      preserve_matching_identity: bool = False,
                      fomod_enrichment_callback: Callable[[dict[str, Any]], str] | None = None) -> dict[str, Any]:
    root = resolve_mo2_instance(instance)
    configured_paths = mo2_instance_paths(root)
    mods_dir = Path(configured_paths["mods"])
    profiles_dir = Path(configured_paths["profiles"])
    profile_dir = profiles_dir / profile_name
    if not mods_dir.is_dir():
        raise FileNotFoundError(f"MO2 mods directory not found: {mods_dir}")
    if not profile_dir.is_dir():
        raise FileNotFoundError(f"MO2 profile not found: {profile_dir}")
    # Use the same configured MO2 downloads location for archive metadata and
    # the later MO2 -> Vortex materialization step. The explicit GUI override
    # wins; otherwise honor ModOrganizer.ini before falling back to instance/downloads.
    downloads = (Path(downloads_dir).expanduser() if downloads_dir
                 else _resolve_mo2_download_directory(root, logger))
    result = export_mo2(mods_dir, profile_dir, game_domain, profile_name,
                        downloads if downloads.is_dir() else None, output, logger,
                        selection=selection, progress_callback=progress_callback,
                        preserve_matching_identity=preserve_matching_identity,
                        mo2_base_dir=Path(configured_paths.get("base") or root),
                        fomod_enrichment_callback=fomod_enrichment_callback,
                        mo2_instance_root=root)
    logger.info("MO2 profile exported to MVTB: %s", output)
    return result


