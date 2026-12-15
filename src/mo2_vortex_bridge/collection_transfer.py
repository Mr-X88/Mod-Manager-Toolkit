"""Vortex Collection adapters for the Mod Manager Toolkit.

The adapter keeps Vortex collection rules as first-class data in the MVTB
manifest.  It intentionally does not guess installer/FOMOD selections from
Vortex's ``installMode`` marker (for example ``"choices"``).
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import json
import hashlib
import logging
import codecs
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from typing import Any, Callable

from . import __version__
from .bundle import BundleError, create_bundle, inspect_bundle, read_bundle_contents
from .companion import _manifest_base, _enrich_preserved_vortex_rule_references
from .selection import DEFAULT_SELECTION, normalize_selection
from .worker_runtime import OperationCancelled
from .vortex_leveldb import (
    load_vortex_leveldb_state, load_vortex_leveldb_discovery_state,
    parse_flat_dict, write_vortex_leveldb_patch, write_vortex_leveldb_cleanup,
)
from .vortex_files import (
    VortexStateFile, load_vortex_state, discover_vortex_state_file, resolve_vortex_user_data_folder,
    is_vortex_user_data_folder, _safe_vortex_download_metadata, _pick,
)
from .privacy import safe_relative_install_path, sanitize_collection_value
from .logging_setup import mod_issue_group_extra
from .localization import translate_source_text as _tr_source
from .plugin_dependencies import scan_mod_plugin_masters, annotate_plugin_master_targets
from .mod_matching import ModMatchingContext

COLLECTION_TRANSFER_RESERVED = False
COLLECTION_TRANSFER_IMPLEMENTED = True


class CollectionTransferError(RuntimeError):
    """Raised when a collection cannot be converted without losing required data."""


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _copytree_cancellable(
    source: str | Path,
    destination: str | Path,
    *,
    progress_callback: Callable[[int, int, str, str], None] | None = None,
    cancel_check: Callable[[], None] | None = None,
    label: str = "Copying bundled Collection files",
) -> None:
    """Copy a directory tree in cancellable chunks while preserving metadata.

    ``shutil.copytree`` remains responsible for creating the directory structure
    and applying the same symlink policy as the regular Collection staging copy.
    Its file-copy callback is replaced with a chunked implementation so one very
    large archive member cannot make the Cancel button appear unresponsive.
    """
    source_path = Path(source)
    destination_path = Path(destination)
    total_bytes = 0
    for root, _directories, files in os.walk(source_path, followlinks=False):
        if cancel_check is not None:
            cancel_check()
        for filename in files:
            file_path = Path(root) / filename
            try:
                total_bytes += file_path.stat().st_size
            except OSError:
                # copytree will report the actual access failure with context.
                continue
    total_bytes = max(1, total_bytes)
    copied_bytes = 0
    chunk_size = 1024 * 1024

    def copy_file(src: str, dst: str) -> str:
        nonlocal copied_bytes
        if cancel_check is not None:
            cancel_check()
        src_path = Path(src)
        dst_path = Path(dst)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        with src_path.open("rb") as source_stream, dst_path.open("wb") as destination_stream:
            while True:
                if cancel_check is not None:
                    cancel_check()
                chunk = source_stream.read(chunk_size)
                if not chunk:
                    break
                destination_stream.write(chunk)
                copied_bytes += len(chunk)
                if progress_callback is not None:
                    progress_callback(
                        min(copied_bytes, total_bytes), total_bytes,
                        f"{label}: {src_path.name}", "bundle_copy",
                    )
        shutil.copystat(src_path, dst_path)
        if progress_callback is not None:
            progress_callback(
                min(copied_bytes, total_bytes), total_bytes,
                f"{label}: {src_path.name}", "bundle_copy",
            )
        return str(dst_path)

    if cancel_check is not None:
        cancel_check()
    shutil.copytree(source_path, destination_path, symlinks=False, copy_function=copy_file)
    if progress_callback is not None:
        progress_callback(total_bytes, total_bytes, label, "bundle_copy")


def _vortex_coerce_to_semver(value: Any) -> str | None:
    """Mirror Vortex's coerceToSemver() for makeModReference()."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not text:
        return None
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)(.*)$", text)
    if match:
        major, minor, patch, suffix = match.groups()
        suffix = re.sub(r"^[.\-+]", "", suffix.strip())
        return f"{major}.{minor}.{patch}" + (f"-{suffix}" if suffix else "")
    if re.fullmatch(r"v?[0-9.]+", text):
        numeric = text[1:] if text.startswith("v") else text
        numeric = re.sub(r"\b0+(\d)", r"\1", numeric)
        pieces = [part for part in numeric.split(".") if part != ""]
        if not pieces:
            return None
        pieces = (pieces + ["0", "0"])[:3]
        return ".".join(pieces)
    return None


def _vortex_sanitize_file_expression(file_name: Any) -> str | None:
    """Mirror Vortex sanitizeExpression() used by makeModReference()."""
    if file_name in (None, ""):
        return None
    basename = Path(str(file_name).replace("\\", "/")).name
    expression = Path(basename).stem
    expression = re.sub(r"\.\d+$", "", expression)
    expression = re.sub(r" \(\d+\)$", "", expression)
    return expression or None


def _vortex_make_mod_reference(attributes: dict[str, Any]) -> dict[str, Any]:
    """Build the exact portable fields emitted by Vortex makeModReference()."""
    attrs = _mapping(attributes)
    file_md5 = attrs.get("fileMD5")
    logical_name = attrs.get("logicalFileName")
    file_name = attrs.get("fileName")
    if not file_md5 and not logical_name and not file_name:
        name = attrs.get("name")
        return sanitize_collection_value({"fileExpression": str(name)}) if name not in (None, "") else {}

    result: dict[str, Any] = {}
    if file_name is not None:
        expression = _vortex_sanitize_file_expression(file_name)
        if expression:
            result["fileExpression"] = expression
    if file_md5:
        result["fileMD5"] = file_md5
    version = attrs.get("version")
    if version not in (None, ""):
        result["versionMatch"] = _vortex_coerce_to_semver(version) or version
    if logical_name:
        result["logicalFileName"] = logical_name
    return sanitize_collection_value(result)


def _has_vortex_portable_reference_identity(reference: dict[str, Any]) -> bool:
    ref = _mapping(reference)
    return any(ref.get(field) not in (None, "") for field in ("fileMD5", "logicalFileName", "fileExpression"))


def _safe_id(value: Any, fallback: str = "item") -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "")).strip("-._")
    return (text or fallback)[:100]


def _game_domain(game_id: str, metadata: dict[str, Any] | None = None) -> str:
    from .vortex_direct import _vortex_game_domain
    return _vortex_game_domain(game_id, metadata or {})


def _scanner_report_state(data: dict[str, Any], logger: logging.Logger) -> dict[str, Any]:
    """Rebuild the collection-relevant LevelDB hives from the read-only scanner."""
    if data.get("app") != "Vortex Collection Scanner":
        raise CollectionTransferError("The selected JSON is not a Vortex Collection Scanner report.")
    records = data.get("collection_records")
    if not isinstance(records, list):
        raise CollectionTransferError("Scanner report has no collection_records array.")
    rows: dict[str, str] = {}
    for item in records:
        if not isinstance(item, dict):
            continue
        key = item.get("database_key")
        if not isinstance(key, str) or not key.startswith(("persistent###mods###", "persistent###profiles###")):
            continue
        # Do not hydrate unrelated history stacks or remote Nexus collections.
        rows[key] = json.dumps(item.get("decoded_value"), ensure_ascii=False, separators=(",", ":"))
    hydrated = parse_flat_dict(rows)
    persistent = hydrated.get("persistent")
    if not isinstance(persistent, dict):
        raise CollectionTransferError("Scanner report did not contain local persistent collection records.")
    persistent.setdefault("mods", {})
    persistent.setdefault("profiles", {})
    logger.info("Reconstructed collection state from scanner report: rows=%d collections=%d", len(rows), len(data.get("collection_ids") or []))
    # Scanner paths and Python executable metadata are intentionally not kept:
    # only the reconstructed manager records are needed for transfer.
    return {"persistent": persistent, "settings": {}, "_scanner": {"read_only": bool(data.get("read_only", True))}}


def load_collection_state(source: str | Path, access_method: str, logger: logging.Logger,
                          *, db_factory: Callable[..., Any] | None = None,
                          scan_only: bool = False) -> tuple[dict[str, Any], Path | None, str]:
    """Load live Vortex LevelDB, a Vortex JSON snapshot, or a Collection Scanner report."""
    path = Path(source).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"Collection source does not exist: {path}")
    if path.is_file() and path.suffix.casefold() == ".json":
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict) and data.get("app") == "Vortex Collection Scanner":
            return _scanner_report_state(data, logger), None, "scanner-json"
        snapshot = discover_vortex_state_file(path.parent, logger=logger, explicit_file=path)
        # An explicitly selected full-state snapshot can live several levels
        # below --user-data (normally temp/state_backups_full). Walk only its
        # ancestors, nearest first, so the reported root and all related path
        # discovery use the same Vortex instance.
        for ancestor in (path.parent, *path.parent.parents):
            if is_vortex_user_data_folder(ancestor):
                root = resolve_vortex_user_data_folder(ancestor)
                snapshot = replace(snapshot, root=root)
                break
        state = load_vortex_state(snapshot, logger)
        return state, snapshot.root, "json-snapshot"
    # Both access methods consume the same normalized --user-data root.
    # Previously only Direct DB normalized a selected outer/profile/state.v2
    # folder, while JSON snapshot discovery used the raw selection.
    user_data = resolve_vortex_user_data_folder(path)
    if access_method == "direct_db":
        from .vortex_direct import clear_stale_vortex_leveldb_lock
        # clear_stale_vortex_leveldb_lock performs the required process check
        # before the database is opened. Do not separately call
        # ensure_mod_managers_closed here: that used to run the same Windows
        # tasklist/CIM process enumeration twice for every scan.
        clear_stale_vortex_leveldb_lock(user_data, logger)
        state = (
            load_vortex_leveldb_discovery_state(user_data, logger, db_factory=db_factory)
            if scan_only else
            load_vortex_leveldb_state(user_data, logger, db_factory=db_factory)
        )
        return state, user_data, "direct-leveldb"
    snapshot = discover_vortex_state_file(vortex_dir=user_data, logger=logger)
    state = load_vortex_state(snapshot, logger)
    return state, snapshot.root, "json-snapshot"


def find_vortex_collection_by_name(
    state: dict[str, Any], game_id: str, collection_name: str,
) -> tuple[str, dict[str, Any]] | None:
    """Find one same-name native Collection in a game's Vortex mod records.

    Collection names are case-insensitive in the Vortex UI. Multiple matching
    records are treated as an unsafe ambiguous target instead of choosing one.
    """
    wanted = str(collection_name or "").strip().casefold()
    if not wanted:
        return None
    game_mods = _mapping(
        _mapping(_mapping(state.get("persistent")).get("mods")).get(str(game_id))
    )
    matches: list[tuple[str, dict[str, Any]]] = []
    for key, raw in game_mods.items():
        record = _mapping(raw)
        if (str(record.get("type") or "").casefold() != "collection"
                and not str(key).startswith("vortex_collection_")):
            continue
        name = str(_mapping(record.get("attributes")).get("name") or "").strip()
        if name.casefold() == wanted:
            matches.append((str(key), record))
    if len(matches) > 1:
        ids = ", ".join(key for key, _record in matches[:8])
        raise CollectionTransferError(
            f"More than one Vortex Collection is named '{collection_name}' for {game_id}; "
            f"the overwrite target is ambiguous ({ids}). Rename or remove the duplicates in Vortex first."
        )
    return matches[0] if matches else None


def list_vortex_collections(state: dict[str, Any]) -> list[dict[str, Any]]:
    persistent = _mapping(state.get("persistent"))
    mods_root = _mapping(persistent.get("mods"))
    profiles_root = _mapping(persistent.get("profiles"))
    associations: dict[tuple[str, str], list[dict[str, Any]]] = {}
    # Build collection membership once. The previous nested loop walked every
    # profile for every collection (O(collections * profiles)); large Vortex
    # instances commonly have enough profiles/collections for that to become
    # visible in the Scan button latency.
    for profile_id, profile_raw in profiles_root.items():
        profile = _mapping(profile_raw)
        game_id = str(profile.get("gameId") or "")
        if not game_id:
            continue
        mod_state = _mapping(profile.get("modState"))
        for collection_key, raw_status in mod_state.items():
            key = str(collection_key)
            status = _mapping(raw_status)
            associations.setdefault((game_id.casefold(), key), []).append({
                "id": str(profile.get("id") or profile_id),
                "name": str(profile.get("name") or profile_id),
                "enabled": bool(status.get("enabled")),
            })
    result: list[dict[str, Any]] = []
    for game_id, game_mods_raw in mods_root.items():
        game_mods = _mapping(game_mods_raw)
        for collection_id, record_raw in game_mods.items():
            record = _mapping(record_raw)
            attributes = _mapping(record.get("attributes"))
            if str(record.get("type") or "").casefold() != "collection" and not str(collection_id).startswith("vortex_collection_"):
                continue
            associated = associations.get((str(game_id).casefold(), str(collection_id)), [])
            result.append({
                "id": str(record.get("id") or collection_id),
                "key": str(collection_id),
                "gameId": str(game_id),
                "name": str(attributes.get("name") or collection_id),
                "version": str(attributes.get("version") or ""),
                "state": str(record.get("state") or ""),
                "rules": deepcopy(record.get("rules") if isinstance(record.get("rules"), list) else []),
                "attributes": deepcopy(attributes),
                "record": deepcopy(record),
                "profiles": deepcopy(associated),
            })
    return sorted(result, key=lambda item: (item["gameId"].casefold(), item["name"].casefold(), item["id"].casefold()))


def _vortex_mod_download_details(state: dict[str, Any], record: dict[str, Any]) -> tuple[str | None, dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Return download details using the same explicit link as Profile Transfer."""
    archive_id, download = _download_for_mod(state, record)
    attrs = _mapping(record.get("attributes"))
    info = _mapping(download.get("modInfo"))
    meta = _mapping(info.get("meta"))
    details = _mapping(meta.get("details"))
    return archive_id, download, attrs, {**meta, "details": details, "source": info.get("source")}


def _vortex_mod_reference_from_record(state: dict[str, Any], game_id: str,
                                      mod_key: str, record: dict[str, Any]) -> dict[str, Any]:
    """Return the portable IModReference emitted by Vortex makeModReference().

    Vortex derives this object from the mod's attributes only. Local record keys,
    archive IDs, Nexus repository metadata and display descriptions are not part
    of the portable reference unless they are already represented by one of the
    native identity fields in those attributes.
    """
    del state, game_id, mod_key
    return _vortex_make_mod_reference(_mapping(record.get("attributes")))


def _find_vortex_mod_record_by_reference(state: dict[str, Any], game_id: str,
                                         reference: dict[str, Any]) -> tuple[str | None, dict[str, Any], dict[str, Any]]:
    """Resolve a rule endpoint against all source-game mods using Vortex identities."""
    game_mods = _mapping(_mapping(_mapping(state.get("persistent")).get("mods")).get(game_id))
    ref = _mapping(reference)
    pointer_values = [str(ref.get(field) or "").strip() for field in ("idHint", "id")]
    for pointer in pointer_values:
        if pointer and pointer in game_mods:
            record = _mapping(game_mods.get(pointer))
            if record and str(record.get("type") or "").casefold() != "collection":
                archive_id, download = _download_for_mod(state, record)
                return pointer, record, download
    wanted_archive = str(ref.get("archiveId") or "").strip()
    if wanted_archive:
        matches = []
        for key, raw in game_mods.items():
            record = _mapping(raw)
            if str(record.get("type") or "").casefold() == "collection":
                continue
            attrs = _mapping(record.get("attributes"))
            if wanted_archive in {str(record.get("archiveId") or ""), str(attrs.get("archiveId") or "")}:
                matches.append((str(key), record))
        if len(matches) == 1:
            key, record = matches[0]
            _archive_id, download = _download_for_mod(state, record)
            return key, record, download
    repo = _mapping(ref.get("repo"))
    want_mod = str(repo.get("modId") or ref.get("modId") or "").strip()
    want_file = str(repo.get("fileId") or ref.get("fileId") or "").strip()
    want_md5 = str(ref.get("fileMD5") or ref.get("md5Hint") or "").strip().casefold()
    want_logical = str(ref.get("logicalFileName") or ref.get("logicalFilename") or "").replace("\\", "/").casefold()
    matches: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for key, raw in game_mods.items():
        record = _mapping(raw)
        if str(record.get("type") or "").casefold() == "collection":
            continue
        archive_id, download, attrs, meta = _vortex_mod_download_details(state, record)
        details = _mapping(meta.get("details"))
        actual_mod = str(attrs.get("modId") or details.get("modId") or "").strip()
        actual_file = str(attrs.get("fileId") or details.get("fileId") or "").strip()
        actual_md5 = str(attrs.get("fileMD5") or download.get("fileMD5") or download.get("fileMd5") or meta.get("fileMD5") or "").strip().casefold()
        actual_logical = str(attrs.get("logicalFileName") or attrs.get("logicalFilename") or meta.get("logicalFileName") or meta.get("logicalFilename") or "").replace("\\", "/").casefold()
        if want_mod and want_file:
            matched = actual_mod == want_mod and actual_file == want_file
        elif want_file:
            matched = actual_file == want_file
        elif want_mod:
            matched = actual_mod == want_mod
        elif want_md5:
            matched = bool(actual_md5 and actual_md5 == want_md5)
        elif want_logical:
            matched = bool(actual_logical and actual_logical == want_logical)
        else:
            matched = False
        if matched:
            matches.append((str(key), record, download))
    if len(matches) == 1:
        return matches[0]
    # Last-resort filename expressions are accepted only when they identify a
    # single mod record in the source Vortex state.
    expression = str(ref.get("fileExpression") or "").strip().casefold()
    if expression:
        expression_matches = []
        for key, raw in game_mods.items():
            record = _mapping(raw)
            if str(record.get("type") or "").casefold() == "collection":
                continue
            _archive_id, download, attrs, meta = _vortex_mod_download_details(state, record)
            file_name = str(attrs.get("fileName") or meta.get("fileName") or _download_filename(download) or "")
            if not file_name:
                continue
            stem = Path(file_name.replace("\\", "/")).stem
            stem = re.sub(r"\.[0-9]+$", "", stem)
            stem = re.sub(r" \([0-9]+\)$", "", stem).casefold()
            if stem == expression:
                expression_matches.append((str(key), record, download))
        if len(expression_matches) == 1:
            return expression_matches[0]
    return None, {}, {}


def _vortex_collection_mod_from_member(state: dict[str, Any], game_id: str,
                                       source_mod_key: str, source_mod_record: dict[str, Any],
                                       download: dict[str, Any], display_name: str,
                                       version: Any, optional: bool, phase: int,
                                       membership_reference: dict[str, Any],
                                       collection_attributes: dict[str, Any]) -> dict[str, Any] | None:
    """Build one ICollectionMod using extension-collections' native field names."""
    attrs = _mapping(source_mod_record.get("attributes"))
    meta = _mapping(_mapping(download.get("modInfo")).get("meta"))
    details = _mapping(meta.get("details"))
    configured_source = _mapping(_mapping(collection_attributes.get("source")).get(source_mod_key))
    source_type = str(configured_source.get("type") or "").strip().casefold()
    download_source = str(meta.get("source") or "").strip().casefold()
    source_candidates = (configured_source.get("url"), attrs.get("homepage"), attrs.get("url"),
                         attrs.get("website"), attrs.get("sourceUrl"),
                         _mapping(_mapping(download.get("modInfo")).get("meta")).get("sourceURI"),
                         details.get("url"), details.get("homepage"))
    homepage = next((value for value in source_candidates
                     if isinstance(value, str) and value.strip().startswith(("https://", "http://"))), None)
    valid_homepage = isinstance(homepage, str)
    if not source_type:
        has_nexus_pair = (
            str(attrs.get("modId") or details.get("modId") or "").isdigit()
            and int(attrs.get("modId") or details.get("modId") or 0) > 0
            and str(attrs.get("fileId") or details.get("fileId") or "").isdigit()
            and int(attrs.get("fileId") or details.get("fileId") or 0) > 0
        )
        source_type = ("nexus" if has_nexus_pair and (download_source == "nexus" or attrs.get("modId"))
                       else "direct" if download_source in {"direct", "direct-download", "direct_download"} and valid_homepage
                       else "browse" if valid_homepage else "manual")
    source: dict[str, Any] = {"type": source_type}
    for field in ("url", "instructions", "updatePolicy", "adultContent", "tag"):
        if configured_source.get(field) not in (None, ""):
            source[field] = deepcopy(configured_source[field])
    if source_type == "browse" and "url" not in source and valid_homepage:
        source["url"] = homepage.strip()
    if source_type == "nexus":
        mod_id = attrs.get("modId") or details.get("modId")
        file_id = attrs.get("fileId") or details.get("fileId")
        if (not str(mod_id or "").isdigit() or int(mod_id or 0) <= 0
                or not str(file_id or "").isdigit() or int(file_id or 0) <= 0):
            # ICollection requires a complete Nexus mod/file pair.  Vortex
            # accepts manual sources without those identifiers, so downgrade
            # an incomplete Nexus descriptor rather than dropping the member.
            if valid_homepage:
                source_type = "browse"
                source["type"] = "browse"
                source.setdefault("url", homepage.strip())
            else:
                source_type = "manual"
                source["type"] = "manual"
                source.setdefault("instructions", "Download and install this mod manually; the source has no complete Nexus mod/file identity.")
        else:
            source["modId"] = int(mod_id)
            source["fileId"] = int(file_id)
    if source_type in {"browse", "direct"} and not source.get("url"):
        source_type = "manual"
        source["type"] = "manual"
        source.setdefault("instructions", "Download and install this mod manually.")
    if source_type != "bundle":
        md5 = attrs.get("fileMD5") or download.get("fileMD5") or download.get("fileMd5") or meta.get("fileMD5")
        if md5:
            source.setdefault("md5", str(md5))
    file_size = attrs.get("fileSize") or download.get("fileSize") or meta.get("fileSizeBytes")
    if file_size not in (None, ""):
        try:
            source.setdefault("fileSize", int(file_size))
        except (TypeError, ValueError, OverflowError):
            pass
    logical = attrs.get("logicalFileName") or attrs.get("logicalFilename") or meta.get("logicalFileName") or meta.get("logicalFilename")
    if logical:
        source.setdefault("logicalFilename", str(logical))
    if (source_type != "bundle" and source.get("md5") is None
            and source.get("logicalFilename") is None and source.get("fileExpression") is None):
        file_name = attrs.get("fileName") or meta.get("fileName") or _download_filename(download)
        if file_name:
            stem = Path(str(file_name).replace("\\", "/")).stem
            stem = re.sub(r"\.[0-9]+$", "", stem)
            stem = re.sub(r" \([0-9]+\)$", "", stem)
            if stem:
                source["fileExpression"] = stem
    # Vortex's membership rule versionMatch maps to updatePolicy when no explicit
    # collection source policy was saved.
    if "updatePolicy" not in source:
        version_match = str(membership_reference.get("versionMatch") or "")
        if version_match == "*":
            source["updatePolicy"] = "latest"
        elif version_match.endswith("+prefer") or version_match.startswith(">="):
            source["updatePolicy"] = "prefer"
        else:
            source["updatePolicy"] = "exact"
    domain = _game_domain(str(attrs.get("downloadGame") or game_id))
    mod: dict[str, Any] = {
        "name": str(display_name),
        "version": str(version or attrs.get("version") or "1.0.0"),
        "optional": bool(optional),
        "domainName": domain,
        "source": source,
        "details": {
            "type": str(source_mod_record.get("type") or "") or None,
            "category": attrs.get("categoryName") or attrs.get("category"),
        },
        "phase": int(phase or 0),
    }
    if attrs.get("author"):
        mod["author"] = str(attrs.get("author"))
    if attrs.get("installerChoices") not in (None, {}, []):
        mod["choices"] = sanitize_collection_value(attrs.get("installerChoices"))
    if attrs.get("fileList") not in (None, {}, []):
        mod["hashes"] = sanitize_collection_value(attrs.get("fileList"))
    if attrs.get("patches") not in (None, {}, []):
        mod["patches"] = sanitize_collection_value(attrs.get("patches"))
    if source_type == "manual" and not source.get("instructions") and source.get("url"):
        source["instructions"] = "Download and install this mod manually."
    return sanitize_collection_value(mod)


def _build_native_collection_mod_rules(
    state: dict[str, Any], game_id: str, member_rows: list[dict[str, Any]],
    collection: dict[str, Any], collection_attributes: dict[str, Any],
    logger: logging.Logger,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Mirror extension-collections.extractModRules() for local Vortex data."""
    game_mods = _mapping(_mapping(_mapping(state.get("persistent")).get("mods")).get(game_id))
    membership_refs: dict[str, dict[str, Any]] = {}
    for item in (collection.get("rules") if isinstance(collection.get("rules"), list) else []):
        if not isinstance(item, dict):
            continue
        reference = _mapping(item.get("reference"))
        key, record, _download = _find_vortex_mod_record_by_reference(state, game_id, reference)
        if key:
            membership_refs[key] = reference
    native_mod_rules: list[dict[str, Any]] = []
    skipped_automatic = 0
    skipped_unportable = 0
    for member in member_rows:
        source_key = str(member.get("sourceModKey") or "")
        source_record = _mapping(member.get("sourceModRecord"))
        if not source_key or not source_record:
            continue
        source_ref = _vortex_mod_reference_from_record(state, game_id, source_key, source_record)
        member_rule = membership_refs.get(source_key, {})
        if str(member_rule.get("versionMatch") or "") in {"", "*"} or str(member_rule.get("versionMatch") or "").startswith(">="):
            source_ref["versionMatch"] = "*"
        attrs = _mapping(source_record.get("attributes"))
        if str(_mapping(_mapping(collection_attributes.get("source")).get(source_key)).get("type") or "").casefold() == "bundle":
            source_ref.pop("fileMD5", None)
            source_ref["tag"] = str(_mapping(collection_attributes.get("source")).get(source_key, {}).get("tag") or source_key)
        rules = source_record.get("rules") if isinstance(source_record.get("rules"), list) else []
        for raw_rule in rules:
            if not isinstance(raw_rule, dict):
                continue
            rule_type = str(raw_rule.get("type") or "").strip().casefold()
            if rule_type in {"requires", "recommends"}:
                continue
            if _mapping(raw_rule.get("extra")).get("automatic") is True:
                skipped_automatic += 1
                continue
            raw_reference = raw_rule.get("reference")
            raw_reference = _mapping(raw_reference) if isinstance(raw_reference, dict) else ({"id": str(raw_reference)} if raw_reference not in (None, "") else {})
            target_key, target_record, _target_download = _find_vortex_mod_record_by_reference(state, game_id, raw_reference)
            target_ref = deepcopy(raw_reference)
            has_portable_identity = any(raw_reference.get(field) not in (None, "") for field in ("fileMD5", "logicalFileName", "fileExpression"))
            if not has_portable_identity:
                if target_key and target_record:
                    target_ref = _vortex_mod_reference_from_record(state, game_id, target_key, target_record)
                else:
                    # This is exactly Vortex makeTransferrable(): an id-only rule
                    # whose target is not installed cannot travel to another PC.
                    skipped_unportable += 1
                    continue
            if target_key and target_key in membership_refs:
                target_policy = str(membership_refs[target_key].get("versionMatch") or "")
                if target_policy in {"", "*"} or target_policy.startswith(">="):
                    target_ref["versionMatch"] = "*"
            # Collection modRules is a distinct ICollection array, one bidirectional
            # record for each per-mod rule, not a local persistent.mods rule copy.
            item: dict[str, Any] = {
                "type": rule_type,
                "source": deepcopy(source_ref),
                "reference": target_ref,
            }
            if item not in native_mod_rules:
                native_mod_rules.append(item)
    logger.info(
        "Vortex-native ICollection.modRules exported: rules=%d automatic_skipped=%d unportable_id_only_skipped=%d source_members=%d",
        len(native_mod_rules), skipped_automatic, skipped_unportable, len(member_rows),
    )
    return native_mod_rules, [
        {"sourceModKey": str(member.get("sourceModKey") or ""),
         "nativeMod": deepcopy(member.get("nativeMod"))}
        for member in member_rows if isinstance(member, dict) and isinstance(member.get("nativeMod"), dict)
    ]


def _find_related_mod_record(state: dict[str, Any], game_id: str, reference: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    persistent = _mapping(state.get("persistent"))
    game_mods = _mapping(_mapping(persistent.get("mods")).get(game_id))
    # Profile-derived Collection rules can refer to an installed Vortex mod
    # even when Vortex no longer has a matching entry in downloads.files.
    # This private key is only used while converting the source profile; it is
    # not emitted as a Vortex Nexus identity or download record.
    source_mod_key = str(reference.get("mvtbSourceModKey") or "")
    if source_mod_key and source_mod_key in game_mods:
        record = _mapping(game_mods.get(source_mod_key))
        if record and str(record.get("type") or "").casefold() != "collection":
            return source_mod_key, record
    archive_id = str(reference.get("archiveId") or "")
    reference_id = str(reference.get("id") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
    for mod_key, value in game_mods.items():
        record = _mapping(value)
        if str(record.get("type") or "").casefold() == "collection":
            continue
        linked_archive_id = _profile_transfer_archive_id(record)
        if archive_id and linked_archive_id is not None and archive_id == str(linked_archive_id):
            return str(mod_key), record
    for mod_key, value in game_mods.items():
        record = _mapping(value)
        if str(record.get("type") or "").casefold() == "collection":
            continue
        attrs = _mapping(record.get("attributes"))
        names = [record.get("id"), attrs.get("fileName"), attrs.get("customFileName"),
                 attrs.get("modName"), attrs.get("name")]
        if reference_id and any(str(item or "").replace("\\", "/").rsplit("/", 1)[-1].casefold() == reference_id for item in names):
            return str(mod_key), record
    return None, {}


def _find_download(state: dict[str, Any], archive_id: str | None) -> dict[str, Any]:
    files = _mapping(_mapping(_mapping(state.get("persistent")).get("downloads")).get("files"))
    return _mapping(files.get(str(archive_id))) if archive_id else {}


def _download_filename(download: dict[str, Any]) -> str | None:
    info = _mapping(download.get("modInfo"))
    meta = _mapping(info.get("meta"))
    value = meta.get("fileName") or download.get("localPath")
    return Path(str(value).replace("\\", "/")).name if value else None


def _mod_record_for_profile(state: dict[str, Any], game_id: str, mod_key: str) -> dict[str, Any]:
    mods = _mapping(_mapping(_mapping(state.get("persistent")).get("mods")).get(game_id))
    return _mapping(mods.get(mod_key))


def _profile_transfer_archive_id(mod_record: dict[str, Any]) -> Any:
    """Return the download ID using Profile Transfer's exact field precedence.

    This intentionally does not infer a download from installed.modId, Nexus
    IDs, archive names, MD5 values, or any other secondary evidence. Profile
    Transfer uses the first populated archiveId/downloadId field from the mod
    record, then its attributes; Collections must do the same.
    """
    record = _mapping(mod_record)
    attrs = _mapping(record.get("attributes"))
    archive_id, _source_field = _pick([record, attrs], ("archiveId", "downloadId"))
    return archive_id


def _download_for_mod(state: dict[str, Any], mod_record: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    """Resolve only the explicitly linked Vortex download, as Profile Transfer does."""
    archive_id = _profile_transfer_archive_id(mod_record)
    archive_key = str(archive_id) if archive_id is not None else None
    download = _find_download(state, archive_key)
    return archive_key, download


def _collection_rule_phase(rule: dict[str, Any]) -> int:
    """Return the Vortex install phase, including its legacy extra.phase form."""
    extra = _mapping(rule.get("extra"))
    value = rule.get("phase", extra.get("phase", 0))
    try:
        phase = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(phase, 1_000_000))


def _collection_dependency_kind(rule: dict[str, Any]) -> str | None:
    kind = str(rule.get("type") or "").strip().casefold()
    if kind in {"requires", "required"}:
        return "requires"
    if kind in {"recommends", "recommend", "recommended"}:
        return "recommends"
    return None


def _manifest_for_collection(state: dict[str, Any], collection: dict[str, Any],
                             selection: dict[str, bool] | None, logger: logging.Logger,
                             *, profile_override: dict[str, Any] | None = None) -> dict[str, Any]:
    chosen = normalize_selection(selection)
    game_id = str(collection["gameId"])
    attrs = _mapping(collection.get("attributes"))
    name = str(profile_override.get("name") if profile_override else attrs.get("name") or collection.get("name") or "Vortex Collection")
    metadata = _mapping(attrs.get("metadata"))
    domain = _game_domain(game_id, metadata)
    manifest = _manifest_base(domain, domain, "vortex", name,
                              "Vortex Collection converted to the Mod Manager Toolkit profile data format.")
    manifest["source"]["externalId"] = str(collection.get("id") or collection.get("key") or "")
    manifest["source"]["revision"] = str(attrs.get("version") or "")
    install_mode = _mapping(_mapping(attrs.get("collection")).get("installMode"))
    raw_rules = collection.get("rules") if isinstance(collection.get("rules"), list) else []
    preserved_raw_rules = sanitize_collection_value(raw_rules) if chosen["mod_rules"] else []
    if chosen["mod_rules"] and not chosen["fomod"]:
        # FOMOD/install-option selection also governs rule-level install specs;
        # otherwise those fields would leak through the raw rules payload even
        # while the dedicated FOMOD export switch was off.
        for preserved in preserved_raw_rules:
            if not isinstance(preserved, dict):
                continue
            for field in ("installerChoices", "fileList", "patches"):
                preserved.pop(field, None)
            extra = _mapping(preserved.get("extra"))
            if "patches" in extra:
                extra.pop("patches", None)
                if extra:
                    preserved["extra"] = extra
                else:
                    preserved.pop("extra", None)
    collection_attributes = _mapping(attrs.get("collection"))
    preserved_native_mod_rules = (
        sanitize_collection_value(collection_attributes.get("modRules"))
        if chosen["mod_rules"] and isinstance(collection_attributes.get("modRules"), list)
        else []
    )
    preserved_native_collection = (
        sanitize_collection_value(collection_attributes.get("nativeCollection"))
        if isinstance(collection_attributes.get("nativeCollection"), dict) else None
    )
    collection_ext = {
        "collectionId": str(collection.get("id") or collection.get("key") or ""),
        "gameId": game_id,
        "name": str(attrs.get("name") or name),
        "version": attrs.get("version"),
        # Local creator/uploader fields can identify the Windows/Vortex user.
        # Collection semantics do not depend on them, so exports use anonymous values.
        "author": "Anonymous",
        "uploader": "Anonymous",
        "source": sanitize_collection_value(attrs.get("source"), key="source"),
        "editable": attrs.get("editable"),
        "recommendNewProfile": attrs.get("recommendNewProfile"),
        "installMode": sanitize_collection_value(install_mode) if chosen["fomod"] else {},
        "rules": preserved_raw_rules,
        # Vortex stores collection-to-collection-member ordering constraints
        # separately from the required/recommended membership rules.
        "nativeModRules": preserved_native_mod_rules,
        **({"nativeCollection": preserved_native_collection}
           if preserved_native_collection is not None else {}),
        "privacy": {"localPathsRemoved": True, "personalIdentityFieldsRemoved": True},
    }
    # Vortex Collections can contain both required and recommended entries.
    # Keep original indexes so rule-level metadata (phase, ignored, installer
    # options and future Vortex fields) can be reattached without guesswork.
    rules = [
        (index, item, _collection_dependency_kind(item))
        for index, item in enumerate(raw_rules)
        if isinstance(item, dict) and _collection_dependency_kind(item) is not None
    ] if chosen["mod_rules"] else []
    if not rules and profile_override is None:
        raise CollectionTransferError(f"Collection '{name}' has no transferable 'requires' or 'recommends' rules.")
    mods: list[dict[str, Any]] = []
    profile_entries: list[dict[str, Any]] = []
    rule_map: list[dict[str, Any]] = []
    native_member_rows: list[dict[str, Any]] = []
    staging_root: Path | None = None
    if profile_override and isinstance(profile_override.get("stagingRoot"), str):
        staging_root = Path(profile_override["stagingRoot"])
    for ordinal, (rule_index, rule, rule_kind) in enumerate(rules, start=1):
        ref = _mapping(rule.get("reference"))
        archive_id = str(ref.get("archiveId") or "") or None
        source_mod_key, source_mod_record = _find_related_mod_record(state, game_id, ref)
        attrs_mod = _mapping(source_mod_record.get("attributes"))
        download = _find_download(state, archive_id)
        if not download and source_mod_record:
            resolved_archive_id, resolved_download = _download_for_mod(state, source_mod_record)
            if resolved_archive_id and resolved_download:
                archive_id, download = resolved_archive_id, resolved_download
        archive_name = str(_download_filename(download) or attrs_mod.get("fileName") or ref.get("fileName") or "").strip()
        # A local Vortex mod key is not an archive filename. Only retain the
        # old reference-id fallback for Collection rules that did not resolve
        # to an installed mod record.
        if not archive_name and not source_mod_record:
            archive_name = str(ref.get("id") or "").strip()
        archive_name = Path(archive_name.replace("\\", "/")).name if archive_name else ""
        display_name = str(
            attrs_mod.get("customFileName") or attrs_mod.get("modName") or attrs_mod.get("name")
            or source_mod_record.get("name") or ref.get("idHint")
            or (Path(archive_name).stem if archive_name else f"Collection mod {ordinal}")
        ).strip()
        mod_ref = f"vortex-collection-rule-{rule_index:04d}-{_safe_id(display_name, 'mod')}"
        identifiers: dict[str, Any] = {"nexusModId": attrs_mod.get("modId"), "nexusFileId": attrs_mod.get("fileId"), "other": {}}
        version = (attrs_mod.get("version")
                   or _mapping(_mapping(download.get("modInfo")).get("meta")).get("fileVersion")
                   or ref.get("version"))
        categories = []
        if chosen["categories"] and attrs_mod.get("category") is not None:
            categories.append({"id": attrs_mod.get("category"), "name": attrs_mod.get("categoryName"), "source": "vortex"})
        fomod_value = install_mode.get(display_name)
        fomod = None
        if chosen["fomod"] and fomod_value is not None:
            # Vortex's 'choices' marker is opaque; do not invent concrete FOMOD selections.
            fomod = {"installerType": "unknown", "moduleConfigSha256": None,
                     "selectionState": "unknown", "selections": [],
                     "rawReference": {"vortexInstallMode": deepcopy(fomod_value)}}
        # A Vortex profile can be converted into a new native Collection as
        # well. Preserve the actual install specification (not only the UI's
        # opaque installMode marker) when the FOMOD/install-options selection
        # is enabled. Vortex evaluates these fields independently from mod
        # identity when it installs a Collection member.
        install_spec: dict[str, Any] = {}
        if chosen["fomod"] and profile_override is not None:
            for field in ("installerChoices", "fileList", "patches"):
                value = attrs_mod.get(field)
                if value not in (None, {}, []):
                    install_spec[field] = sanitize_collection_value(value, key=field)
        mod: dict[str, Any] = {
            "id": mod_ref,
            "name": display_name if chosen["mod_name"] else f"Vortex Collection Mod {ordinal}",
            "archive": ({"fileName": archive_name, "format": Path(archive_name).suffix.lstrip(".") or None,
                         "sha256": None, "sizeBytes": None, "includedInBundle": False,
                         "relativePath": None} if chosen["archive"] and archive_name else None),
            "identifiers": identifiers if chosen["identifiers"] else {"nexusModId": None, "nexusFileId": None, "other": {}},
            "version": str(version) if chosen["version"] and version is not None else None,
            "categories": categories if chosen["categories"] else [],
            "modType": attrs_mod.get("modType") if chosen["mod_type"] else None,
            "source": None,
            "dependencies": [],
            "fomod": fomod,
            "pluginFiles": [], "fileOverrides": [], "notes": [],
            "extensions": {"vortex": {
                "archiveId": archive_id,
                "vortexModKey": source_mod_key,
                # Per-mod before/after rules live on persistent.mods records,
                # not in the Collection membership rule array. Preserve them
                # independently so a Collection round-trip cannot silently
                # lose the active profile's load-order relationships.
                "modRules": (sanitize_collection_value(
                    source_mod_record.get("rules") if isinstance(source_mod_record.get("rules"), list) else []
                ) if chosen["mod_rules"] else []),
                "provenance": {
                    "sourceInstallationPath": safe_relative_install_path(
                        source_mod_record.get("installationPath") or source_mod_key
                    ) if chosen["mod_files"] else None,
                    "sourceCollectionId": collection_ext["collectionId"],
                },
                "collectionReference": sanitize_collection_value(ref),
                "collectionRuleIndex": rule_index,
                "collectionRuleType": rule_kind,
                "collectionRulePhase": _collection_rule_phase(rule),
                "collectionRuleIgnored": bool(rule.get("ignored", False)),
                "installSpec": install_spec,
                "downloadMetadata": _safe_vortex_download_metadata(download) if chosen["archive"] else {},
            }},
        }
        if chosen["source"]:
            mod_id = identifiers.get("nexusModId")
            file_id = identifiers.get("nexusFileId")
            has_nexus_pair = (
                str(mod_id or "").isdigit() and int(mod_id or 0) > 0
                and str(file_id or "").isdigit() and int(file_id or 0) > 0
            )
            homepage = attrs_mod.get("homepage") or attrs_mod.get("url") or attrs_mod.get("website")
            valid_homepage = isinstance(homepage, str) and homepage.strip().startswith(("https://", "http://"))
            source_kind = "nexus" if has_nexus_pair else "browse" if valid_homepage else "manual"
            source_value = {
                "kind": source_kind,
                "name": attrs_mod.get("source") if isinstance(attrs_mod.get("source"), str) else source_kind,
                "url": homepage.strip() if source_kind == "browse" else None,
                "site": "nexusmods.com" if source_kind == "nexus" else None,
                "externalId": mod_id if source_kind == "nexus" else None,
            }
            mod["source"] = {key: value for key, value in source_value.items() if value not in (None, "")}
        mods.append(mod)
        rule_map.append({"ruleIndex": rule_index, "modRef": mod_ref})
        if True:
            native_mod = _vortex_collection_mod_from_member(
                state, game_id, source_mod_key, source_mod_record, download,
                display_name, version, rule_kind == "recommends",
                _collection_rule_phase(rule), _mapping(ref), collection_attributes,
            )
            if native_mod is not None:
                native_member_rows.append({
                    "sourceModKey": source_mod_key,
                    "sourceModRecord": deepcopy(source_mod_record),
                    "modRef": mod_ref,
                    "nativeMod": native_mod,
                })
        if chosen["profile_membership"]:
            # Required entries join a normal generated profile by default.
            # Recommendations remain available to native Collection import,
            # but are disabled in ordinary MO2/Vortex profile imports.
            is_required = rule_kind == "requires" and not bool(rule.get("ignored", False))
            profile_entries.append({
                "modRef": mod_ref, "enabled": is_required,
                "priority": ordinal * 10,
                "installPhase": _collection_rule_phase(rule),
                "separator": "Vortex Collection",
                "collectionRuleIndex": rule_index,
                "collectionRuleType": rule_kind,
                "collectionRulePhase": _collection_rule_phase(rule),
                "collectionRuleIgnored": bool(rule.get("ignored", False)),
            })
    # Build the actual Vortex ICollection shape, not an MVTB-only approximation.
    # Vortex's extension-collections export produces { info, mods, modRules };
    # modRules are derived from each installed source member's rules via
    # extractModRules()/makeTransferrable(), independently from membership rules.
    generated_native_rules, _native_member_index = _build_native_collection_mod_rules(
        state, game_id, native_member_rows, collection, collection_attributes, logger,
    ) if chosen["mod_rules"] else ([], [])
    combined_native_rules: list[dict[str, Any]] = []
    for native_rule in [*preserved_native_mod_rules, *generated_native_rules]:
        if isinstance(native_rule, dict) and native_rule not in combined_native_rules:
            combined_native_rules.append(deepcopy(native_rule))
    native_mods: list[dict[str, Any]] = [
        deepcopy(item["nativeMod"]) for item in native_member_rows
        if isinstance(item, dict) and isinstance(item.get("nativeMod"), dict)
    ]
    native_mod_map: list[dict[str, Any]] = [
        {"nativeIndex": index, "modRef": str(item.get("modRef") or "")}
        for index, item in enumerate(native_member_rows)
        if isinstance(item, dict) and isinstance(item.get("nativeMod"), dict)
    ]
    native_info = _mapping(preserved_native_collection.get("info")) if isinstance(preserved_native_collection, dict) else {}
    native_info = {
        **native_info,
        "author": "Anonymous",
        "authorUrl": str(native_info.get("authorUrl") or ""),
        "name": name,
        "description": str(native_info.get("description") or attrs.get("description") or ""),
        "installInstructions": str(native_info.get("installInstructions") or attrs.get("installInstructions") or ""),
        "domainName": domain,
    }
    native_collection_payload = {
        **(deepcopy(preserved_native_collection) if isinstance(preserved_native_collection, dict) else {}),
        "info": native_info,
        "mods": native_mods,
        "modRules": combined_native_rules,
    }
    collection_ext["nativeModRules"] = deepcopy(combined_native_rules)
    collection_ext["nativeCollection"] = native_collection_payload
    collection_ext["nativeModMap"] = native_mod_map
    logger.info(
        "Vortex-native ICollection assembled: info=%s mods=%d modRules=%d (preexisting=%d generated_from_installed_mod_rules=%d)",
        sorted(native_info.keys()), len(native_mods), len(combined_native_rules),
        len(preserved_native_mod_rules), len(generated_native_rules),
    )

    # Profile Transfer enriches every native Vortex modRules reference with a
    # descriptor derived from the exact source record. Collections must use the
    # same enrichment; otherwise references that no longer carry a usable local
    # idHint/id are reduced to a bare key and fail with saved_descriptor_no_match.
    collection_member_refs = {
        str(item.get("id") or "").strip() for item in mods
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    }
    rule_owners, enriched_rule_targets, unresolved_rule_targets = (
        _enrich_preserved_vortex_rule_references(
            mods, logger, active_profile_refs=collection_member_refs,
        )
        if chosen["mod_rules"] else (0, 0, 0)
    )
    if chosen["mod_rules"]:
        logger.info(
            "Collection per-mod Vortex rule descriptors prepared using Profile Transfer enrichment: "
            "owners=%d enriched_collection_endpoints=%d endpoints_outside_collection_or_unresolved=%d",
            rule_owners, enriched_rule_targets, unresolved_rule_targets,
        )
    if rule_map:
        collection_ext["ruleMap"] = rule_map
    if profile_override is not None:
        # Profile-derived source is not a native Collection. Preserve all selected profile members
        # as requires rules and explicitly mark the collection as synthesized.
        collection_ext["origin"] = "vortex-profile"
        # The source profile's local identifier/name are not part of collection semantics.
    profile_id = _safe_id(collection_ext.get("collectionId") or "profile-derived-collection", "collection")
    manifest["mods"] = mods
    manifest["profiles"] = [{
        "id": f"collection-{profile_id}", "name": name, "manager": "vortex",
        "gameDomain": domain, "mods": profile_entries,
        "pluginOrder": [],
        "settings": {"iniTweaks": [], "conflictRules": [], "loadOrderRules": [], "tools": []},
        "extensions": {"vortexCollection": deepcopy(collection_ext)},
    }]
    manifest["extensions"] = {
        "transferSelection": chosen,
        "vortexCollection": deepcopy(collection_ext),
    }
    exported_order_rules = sum(
        1 for mod in mods
        for raw_mod_rule in (_mapping(_mapping(mod.get("extensions")).get("vortex")).get("modRules") or [])
        if isinstance(raw_mod_rule, dict)
        and str(_mapping(raw_mod_rule.get("rule") if isinstance(raw_mod_rule.get("rule"), dict) else raw_mod_rule).get("type") or raw_mod_rule.get("type") or "").casefold() in {"before", "after", "load_before", "load_after", "loadbefore", "loadafter"}
    )
    logger.info("Collection converted to MVTB manifest: name=%s membership_rules=%d mods=%d required=%d recommended=%d exported_per_mod_order_rules=%d collection_native_mod_rules=%d",
                name, len(rules), len(mods),
                sum(1 for _i, rule, kind in rules if kind == "requires" and not rule.get("ignored", False)),
                sum(1 for _i, _rule, kind in rules if kind == "recommends"),
                exported_order_rules, len(preserved_native_mod_rules))
    return manifest


_COLLECTION_MOD_ARCHIVE_FORMAT = "mvtb-collection-mod-files"
_COLLECTION_MOD_ARCHIVE_VERSION = 1
_COLLECTION_MOD_ARCHIVE_MAX_BYTES = 100 * 1024 * 1024 * 1024


def collection_mod_archive_path(bundle_path: str | Path) -> Path:
    """Return the deterministic sidecar path belonging to an MVTB package."""
    bundle = Path(bundle_path).expanduser()
    return bundle.with_name(f"{bundle.stem}.mods.zip")


def _bundle_parts(bundle_path: Path) -> tuple[dict[str, Any], dict[str, bytes]]:
    return read_bundle_contents(bundle_path)


_ROOT_INJECTOR_CONFIG_FORMAT = "mvtb-auto-root-injector-config"
_ROOT_INJECTOR_CONFIG_VERSION = 1
_ROOT_INJECTOR_CONFIG_MEMBER = "auto-root-injector/nexus_mod_ids.txt"


def _validated_root_mod_ids(values: Any) -> set[str]:
    """Accept only numeric Nexus IDs from an embedded or local allowlist."""
    result: set[str] = set()
    if isinstance(values, (list, tuple, set)):
        candidates = values
    elif isinstance(values, str):
        candidates = values.replace(",", " ").replace(";", " ").split()
    else:
        candidates = ()
    for value in candidates:
        item = str(value or "").strip()
        if item.isdigit() and len(item) <= 20:
            result.add(item)
    return result


def attach_collection_root_injector_config(bundle_path: str | Path,
                                           nexus_mod_ids: Any,
                                           logger: logging.Logger) -> dict[str, Any]:
    """Embed the editable Auto Root Injector allowlist in the portable package.

    The list contains only public Nexus mod IDs, never the user's local config
    path. The manifest reference and a readable text member are both stored
    inside the integrity-protected MVTB bundle.
    """
    bundle = Path(bundle_path).expanduser().resolve()
    manifest, extras = _bundle_parts(bundle)
    ids = sorted(_validated_root_mod_ids(nexus_mod_ids), key=lambda value: (len(value), value))
    extensions = manifest.get("extensions")
    if not isinstance(extensions, dict):
        extensions = {}
        manifest["extensions"] = extensions
    extensions["autoRootInjector"] = {
        "format": _ROOT_INJECTOR_CONFIG_FORMAT,
        "schemaVersion": _ROOT_INJECTOR_CONFIG_VERSION,
        "nexusModIds": ids,
        "dataFile": _ROOT_INJECTOR_CONFIG_MEMBER,
    }
    extras[_ROOT_INJECTOR_CONFIG_MEMBER] = (
        "# Auto Root Injector Nexus-ID allowlist exported with this Collection package.\n"
        "# One numeric Nexus mod ID per line.\n"
        + "".join(f"{value}\n" for value in ids)
    ).encode("utf-8")
    create_bundle(bundle, manifest, extra_files=extras, logger=logger)
    logger.info("Auto Root Injector configuration embedded in Collection package: nexus_ids=%d", len(ids))
    return {"autoRootInjectorConfigIncluded": True, "autoRootInjectorNexusIds": len(ids)}


def prepare_collection_bundle_for_root_injector(source_bundle: str | Path,
                                                destination_bundle: str | Path,
                                                local_nexus_mod_ids: Any,
                                                logger: logging.Logger,
                                                *, enabled: bool = True) -> dict[str, Any]:
    """Create an integrity-checked import copy with Auto Root Injector marks.

    Embedded IDs travel with the package; the recipient's own allowlist is
    merged with them. Existing mod metadata is retained and root-mod detection
    follows the same routine as Profile Transfer.
    """
    source = Path(source_bundle).expanduser().resolve()
    destination = Path(destination_bundle).expanduser().resolve()
    source_inspection = inspect_bundle(source, logger)
    manifest, extras = _bundle_parts(source)
    extensions = manifest.get("extensions") if isinstance(manifest.get("extensions"), dict) else {}
    config = extensions.get("autoRootInjector") if isinstance(extensions.get("autoRootInjector"), dict) else {}
    embedded_ids: set[str] = set()
    merged_ids: set[str] = set()
    if enabled:
        embedded_ids = _validated_root_mod_ids(config.get("nexusModIds"))
        member_name = str(config.get("dataFile") or _ROOT_INJECTOR_CONFIG_MEMBER)
        # Never trust a package-provided path outside this fixed member name.
        if member_name == _ROOT_INJECTOR_CONFIG_MEMBER and member_name in extras:
            embedded_ids.update(_validated_root_mod_ids(extras[member_name].decode("utf-8-sig", errors="replace")))
        merged_ids = embedded_ids | _validated_root_mod_ids(local_nexus_mod_ids)
        from .root_injector import annotate_manifest_for_root_mods
        detected = annotate_manifest_for_root_mods(manifest, merged_ids, logger)
        logger.info("Auto Root Injector import scan complete: detected=%d embedded_ids=%d local_ids=%d",
                    detected, len(embedded_ids), len(_validated_root_mod_ids(local_nexus_mod_ids)))
    else:
        source_manager = str(_mapping(manifest.get("source")).get("manager") or "").casefold()
        removed = 0
        for record in manifest.get("mods", []):
            if not isinstance(record, dict):
                continue
            extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
            root_extension = extensions.pop("rootInjector", None)
            if isinstance(root_extension, dict):
                removed += 1
                if source_manager == "mo2" and root_extension.get("originalModTypePresent") is not None:
                    if root_extension.get("originalModTypePresent"):
                        record["modType"] = root_extension.get("originalModType")
                    else:
                        record.pop("modType", None)
        detected = 0
        logger.info("Auto Root Injector explicitly disabled for Collection import; removed %d imported root markers", removed)
    create_bundle(destination, manifest, extra_files=extras, logger=logger,
                  text_format=source_inspection.get("container") == "json")
    return {"detectedRootMods": detected, "embeddedNexusIds": len(embedded_ids),
            "localNexusIds": len(_validated_root_mod_ids(local_nexus_mod_ids)),
            "effectiveNexusIds": len(merged_ids), "enabled": bool(enabled),
            "output": str(destination)}


def _safe_mod_folder_relative(source_root: Path, folder: Path) -> str:
    root = source_root.resolve()
    candidate = folder.resolve()
    try:
        relative = candidate.relative_to(root)
    except ValueError as exc:
        raise CollectionTransferError(f"Mod folder is outside the selected source folder: {folder}") from exc
    if not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
        raise CollectionTransferError(f"Unsafe source mod folder: {folder}")
    return relative.as_posix()


def _collection_mod_folder(record: dict[str, Any], source_type: str,
                           source_root: Path, state: dict[str, Any] | None,
                           game_id: str, logger: logging.Logger) -> tuple[Path, str]:
    from .root_injector import source_folder_for_record
    if source_type == "mo2_profile":
        from .mo2_instance import mo2_instance_paths
        mods_root = Path(mo2_instance_paths(source_root)["mods"])
        folder = source_folder_for_record(record, "mo2", mods_root)
        if folder is None:
            raise FileNotFoundError(f"MO2 source folder is missing for {record.get('name') or record.get('id')}")
        return folder, _safe_mod_folder_relative(mods_root, folder)
    if state is None:
        raise CollectionTransferError("Full Vortex state is required to export installed mod files. Scanner-only reports do not contain enough data.")
    from .vortex_direct import _resolve_staging_folder
    staging_root = _resolve_staging_folder(state, source_root, game_id)
    vortex_ext = _mapping(_mapping(record.get("extensions")).get("vortex"))
    provenance = _mapping(vortex_ext.get("provenance"))
    mod_key = str(vortex_ext.get("vortexModKey") or provenance.get("vortexModKey") or "")
    mod_record = _mod_record_for_profile(state, game_id, mod_key) if mod_key else {}
    raw_install = provenance.get("sourceInstallationPath") or mod_record.get("installationPath") or mod_key
    if not raw_install:
        reference = _mapping(vortex_ext.get("collectionReference"))
        found_key, found_record = _find_related_mod_record(state, game_id, reference)
        raw_install = found_record.get("installationPath") or found_key
    if not raw_install:
        raise FileNotFoundError(f"Vortex installation folder could not be resolved for {record.get('name') or record.get('id')}")
    relative = Path(str(raw_install).replace("\\", "/"))
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        raise CollectionTransferError(f"Unsafe Vortex installation path for {record.get('name') or record.get('id')}: {raw_install}")
    folder = (staging_root / relative).resolve()
    rel = _safe_mod_folder_relative(staging_root, folder)
    if not folder.is_dir():
        raise FileNotFoundError(f"Vortex staging folder is missing for {record.get('name') or record.get('id')}: {folder.name}")
    return folder, rel


def _collection_available_memory_bytes() -> int | None:
    """Return currently available physical RAM without requiring psutil."""
    try:
        import psutil  # type: ignore[import-not-found]
        return max(0, int(psutil.virtual_memory().available))
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return max(0, int(status.ullAvailPhys))
        except Exception:
            return None
    try:
        pages = int(os.sysconf("SC_AVPHYS_PAGES"))
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
        return max(0, pages * page_size)
    except (AttributeError, OSError, ValueError):
        return None


def _collection_7zip_thread_count() -> int:
    """Choose a conservative ZIP worker count from CPU and available RAM.

    7-Zip documents about 32 MiB of buffering per ZIP compression thread.
    We budget 64 MiB per worker and keep at least 512 MiB (or 20% of free
    memory) available for the application, filesystem cache and the OS.
    """
    cpu_count = max(1, int(os.cpu_count() or 1))
    available = _collection_available_memory_bytes()
    if available is None:
        memory_threads = min(cpu_count, 4)
    else:
        reserve = max(512 * 1024 * 1024, int(available * 0.20))
        memory_threads = max(1, (available - reserve) // (64 * 1024 * 1024))
    return max(1, min(cpu_count, 16, int(memory_threads)))


def _iter_collection_mod_files(source_folder: Path, logger: logging.Logger):
    """Yield regular files without following symlinks or Windows reparse points.

    DirEntry.stat(follow_symlinks=False) supplies file type, size and reparse
    metadata in one filesystem query, avoiding the repeated Path.is_* calls
    made by the old os.walk implementation on very large mod trees.
    """
    import stat

    root = Path(source_folder)
    pending = [root]
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as iterator:
                entries = sorted(iterator, key=lambda item: item.name.casefold())
        except OSError as exc:
            logger.warning("Could not scan mod directory; skipped it: %s (%s)", current, exc)
            continue
        directories: list[Path] = []
        files: list[tuple[Path, str, int]] = []
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                logger.warning("Could not inspect mod entry; skipped it: %s (%s)", entry.path, exc)
                continue
            attributes = int(getattr(info, "st_file_attributes", 0) or 0)
            if stat.S_ISLNK(info.st_mode) or attributes & reparse_flag:
                logger.warning("Skipped linked/reparse-point mod entry: %s", entry.name)
                continue
            if stat.S_ISDIR(info.st_mode):
                directories.append(Path(entry.path))
            elif stat.S_ISREG(info.st_mode):
                file_path = Path(entry.path)
                relative = file_path.relative_to(root).as_posix()
                files.append((file_path, relative, max(0, int(info.st_size))))
            else:
                logger.warning("Skipped non-regular mod entry: %s", entry.name)
        # Push in reverse so traversal follows the ascending order above.
        pending.extend(reversed(directories))
        yield from files


def _run_collection_mklink_junction(
    command_processor: str, command: str,
) -> subprocess.CompletedProcess:
    """Run CMD's built-in mklink without Python's list2cmdline quote escaping.

    ``cmd.exe`` is not a normal argv-parsing executable: it treats backslashes
    before quotes differently from the Windows C runtime. Passing ``/c`` and a
    command containing quoted paths as a Python argument list can therefore
    escape the embedded quotes and make ``mklink`` receive malformed paths.
    A raw command line plus ``/s`` gives CMD one explicitly wrapped command;
    CMD strips only that outer pair and preserves the quotes around both paths.
    """
    processor = str(command_processor).strip().strip('"') or "cmd.exe"
    command_line = f'"{processor}" /d /s /c "{command}"'
    from .vortex_files import _archive_subprocess_kwargs
    return subprocess.run(
        command_line, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", check=False,
        **_archive_subprocess_kwargs(),
    )


def _create_collection_7zip_workspace(
    source_root: str | Path, workspace_parent: str | Path, logger: logging.Logger,
) -> Path:
    """Create a temporary ``mods`` alias for any manager-specific staging root.

    MO2 commonly uses a folder named ``mods`` while Vortex staging roots use
    the game ID (for example ``skyrimse``). The ZIP layout must nevertheless
    stay portable and manager-neutral, so a temporary directory junction or
    symlink exposes the selected source as ``mods`` without copying its data.
    """
    source = Path(source_root).expanduser().resolve()
    if not source.is_dir():
        raise FileNotFoundError(f"Collection mod staging folder does not exist: {source}")
    workspace = Path(tempfile.mkdtemp(
        prefix=".mvtb-collection-7zip-work-", dir=str(Path(workspace_parent).resolve()),
    ))
    alias = workspace / "mods"
    try:
        try:
            os.symlink(str(source), str(alias), target_is_directory=True)
            logger.debug("Created temporary Collection 7-Zip source symlink: %s -> %s", alias, source)
        except (OSError, NotImplementedError) as symlink_error:
            if os.name != "nt":
                raise
            # Directory symlinks may require elevated privileges on Windows;
            # an NTFS junction is normally available to standard users.
            command_processor = os.environ.get("COMSPEC") or "cmd.exe"
            command = f'mklink /J "{alias}" "{source}"'
            logger.debug(
                "Attempting temporary Collection 7-Zip junction fallback: "
                "comspec=%r command=%r alias=%r source=%r alias_parent_exists=%s "
                "source_exists=%s source_is_dir=%s symlink_error=%r",
                command_processor, command, str(alias), str(source),
                alias.parent.is_dir(), source.exists(), source.is_dir(), symlink_error,
            )
            command_line = f'"{str(command_processor).strip().strip(chr(34)) or "cmd.exe"}" /d /s /c "{command}"'
            try:
                result = _run_collection_mklink_junction(command_processor, command)
            except Exception as junction_process_error:
                logger.exception(
                    "Could not launch Windows mklink for Collection 7-Zip workspace: "
                    "comspec=%r command=%r command_line=%r alias=%r source=%r",
                    command_processor, command, command_line, str(alias), str(source),
                )
                raise OSError(
                    "Could not launch the Windows junction command "
                    f"(COMSPEC={command_processor!r}, alias={str(alias)!r}, "
                    f"source={str(source)!r}): {junction_process_error!r}; "
                    f"directory-symlink attempt: {symlink_error!r}"
                ) from junction_process_error
            detail = (result.stdout or "").strip()
            alias_exists = alias.exists()
            alias_is_dir = alias.is_dir()
            if result.returncode != 0 or not alias_is_dir:
                logger.error(
                    "Temporary Collection 7-Zip junction creation failed: "
                    "returncode=%s output=%r comspec=%r command=%r command_line=%r alias=%r "
                    "alias_exists=%s alias_is_dir=%s alias_parent=%r "
                    "parent_exists=%s source=%r source_exists=%s source_is_dir=%s "
                    "source_is_symlink=%s source_symlink_error=%r. "
                    "Check path quoting, permissions, filesystem support, and whether "
                    "the temporary workspace and source are on accessible volumes.",
                    result.returncode, detail, command_processor, command, command_line,
                    str(alias), alias_exists, alias_is_dir, str(alias.parent),
                    alias.parent.is_dir(), str(source), source.exists(), source.is_dir(),
                    source.is_symlink(), symlink_error,
                )
                raise OSError(
                    "Could not create a temporary mods directory junction: "
                    f"returncode={result.returncode}; output={detail!r}; "
                    f"comspec={command_processor!r}; command={command!r}; "
                    f"command_line={command_line!r}; "
                    f"alias={str(alias)!r} (exists={alias_exists}, is_dir={alias_is_dir}); "
                    f"source={str(source)!r} (exists={source.exists()}, is_dir={source.is_dir()}); "
                    f"directory-symlink attempt={symlink_error!r}"
                ) from symlink_error
            logger.debug("Created temporary Collection 7-Zip source junction: %s -> %s", alias, source)
        if not alias.is_dir():
            raise OSError(f"Temporary Collection 7-Zip source alias is not accessible: {alias}")
        return workspace
    except Exception:
        _remove_collection_7zip_workspace(workspace, logger)
        raise


def _remove_collection_7zip_workspace(workspace: str | Path | None, logger: logging.Logger) -> None:
    """Remove only the temporary alias itself; never recurse into its target."""
    if workspace in (None, ""):
        return
    root = Path(workspace)
    alias = root / "mods"
    try:
        if alias.is_symlink():
            alias.unlink(missing_ok=True)
        elif alias.exists():
            # os.rmdir removes a Windows directory junction itself rather than
            # traversing and deleting the linked source directory contents.
            os.rmdir(alias)
    except OSError:
        logger.debug("Could not remove temporary Collection 7-Zip source alias: %s", alias, exc_info=True)
    try:
        root.rmdir()
    except OSError:
        logger.debug("Could not remove temporary Collection 7-Zip workspace: %s", root, exc_info=True)


def _collection_7zip_member_from_log_line(
    line: str, member_sizes: dict[str, int],
) -> tuple[str, int] | None:
    """Resolve a 7-Zip ``-bb1`` processed-file line to an inventory entry.

    7-Zip builds can render a relative ``mods\\...`` member or a fully-qualified
    path through the temporary ``...\\mods\\...`` junction. Match the
    portable ``mods`` component at any path boundary, then validate the exact
    normalized member against our inventory.
    """
    value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", str(line or ""))
    value = value.lstrip("\ufeff").strip()
    if not value:
        return None
    # The usual -bb1 Add record is ``+ <path>``. Be tolerant of repeated
    # markers/spacing and simple wrappers used by some console builds.
    value = re.sub(r"^(?:[+*]\s*)+", "", value).strip()
    value = re.sub(r"^(?:compressing|adding)\s+", "", value, flags=re.IGNORECASE).strip()
    value = value.strip().strip('"').strip("'")
    match = re.search(
        r"(?i)(?:^|[\s\\/'\"=])((?:\./|\.\\)?mods[\\/].+?)\s*$",
        value,
    )
    if match is None:
        return None
    member = match.group(1).replace("\\", "/")
    while member.startswith("./"):
        member = member[2:]
    key = member.casefold()
    size = member_sizes.get(key)
    if size is None:
        return None
    return key, int(size)


def _collection_format_bytes(value: int) -> str:
    """Format byte counters compactly for the Collection progress caption."""
    amount = max(0, float(value))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024.0 or unit == "TiB":
            return f"{amount:.1f} {unit}" if unit != "B" else f"{int(amount)} B"
        amount /= 1024.0
    return f"{amount:.1f} TiB"


def _run_collection_7zip_archive(
    executable: str,
    archive_path: Path,
    list_file: Path,
    working_directory: Path,
    total_bytes: int,
    thread_count: int,
    progress_callback: Callable[[int, int, str, str], None] | None,
    logger: logging.Logger,
    *,
    member_sizes: dict[str, int] | None = None,
) -> None:
    """Create the ZIP with 7-Zip and report live byte/file progress.

    ``-bsp1`` exposes 7-Zip's percentage stream. ``-bb1`` independently emits
    each processed file name; that second channel keeps the UI useful on
    Windows builds where the percentage stream is buffered or not forwarded to
    a redirected pipe. File records are resolved both as relative member paths
    and as paths containing the temporary ``mods`` junction. Periodic log
    diagnostics expose received output and parsing counts.
    """
    from .vortex_files import _archive_subprocess_kwargs

    known_members = {
        str(name).replace("\\", "/").casefold(): max(0, int(size))
        for name, size in (member_sizes or {}).items()
    }
    total_files = len(known_members)
    command = [
        str(executable), "a", "-tzip", "-mm=Deflate", "-mx=1",
        f"-mmt={thread_count}", "-mcu=on", "-scsUTF-8", "-sccUTF-8",
        "-bb1", "-bso1", "-bsp1", "-y", str(archive_path), f"@{list_file}",
    ]
    logger.info(
        "Starting 7-Zip Collection archive: threads=%d compression=ZIP/Deflate-1 files=%d bytes=%d progress=file-list+percentage files-list=%s",
        thread_count, total_files, total_bytes, list_file.name,
    )
    process = subprocess.Popen(
        command, cwd=str(working_directory), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=8192,
        **_archive_subprocess_kwargs(),
    )
    output_tail = bytearray()
    output_lock = threading.Lock()
    progress_state = {
        "percent": 0,
        "scan_files": 0,
        "scan_bytes": 0,
        "files_completed": 0,
        "bytes_completed": 0,
        "processed_members": set(),
        "output_bytes": 0,
        "output_lines": 0,
        "file_log_lines": 0,
        "unmatched_file_samples": [],
        "last_output_line": "",
    }

    def drain_output() -> None:
        stream = process.stdout
        if stream is None:
            return
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending_text = ""

        def process_line(line: str) -> None:
            stripped = line.strip()
            if not stripped:
                return
            progress_state["output_lines"] += 1
            progress_state["last_output_line"] = stripped[:240]
            # 7-Zip emits scan status records before compression, e.g.
            # "27429M 75200 Scan mods\...". Count these separately so the
            # user sees real preparation progress rather than a frozen 0%.
            scan_match = re.match(r"^\s*(\d+)M\s+(\d+)\s+Scan(?:\s|$)", stripped, re.IGNORECASE)
            if scan_match is not None:
                progress_state["scan_bytes"] = max(
                    progress_state["scan_bytes"], int(scan_match.group(1)) * 1024 * 1024,
                )
                progress_state["scan_files"] = max(
                    progress_state["scan_files"], int(scan_match.group(2)),
                )
            # Progress is a carriage-return-delimited numeric status line.
            # Anchoring it avoids interpreting a mod filename containing
            # e.g. "100%" as completion.
            percent_match = re.match(r"^\s*(\d{1,3})%(?:\s|$)", stripped)
            if percent_match is not None:
                value = min(100, int(percent_match.group(1)))
                progress_state["percent"] = max(progress_state["percent"], value)
            looks_like_file_record = bool(
                re.match(r"^(?:[+*]\s*|(?:compressing|adding)\s+)", stripped, re.IGNORECASE)
            )
            if looks_like_file_record:
                progress_state["file_log_lines"] += 1
            resolved = _collection_7zip_member_from_log_line(stripped, known_members)
            if resolved is not None:
                key, size = resolved
                processed = progress_state["processed_members"]
                if key not in processed:
                    processed.add(key)
                    progress_state["files_completed"] += 1
                    progress_state["bytes_completed"] += size
            elif looks_like_file_record and len(progress_state["unmatched_file_samples"]) < 4:
                progress_state["unmatched_file_samples"].append(stripped[:240])

        try:
            while True:
                # read1 returns available pipe data immediately; unlike read()
                # it does not wait for a full 8-KiB block on a busy pipe.
                chunk = stream.read1(8192) if hasattr(stream, "read1") else stream.read(8192)
                if not chunk:
                    break
                with output_lock:
                    progress_state["output_bytes"] += len(chunk)
                    output_tail.extend(chunk)
                    if len(output_tail) > 16384:
                        del output_tail[:-8192]
                    pending_text += decoder.decode(chunk)
                    lines = re.split(r"[\r\n]", pending_text)
                    pending_text = lines.pop() if lines else ""
                    for line in lines:
                        process_line(line)
            pending_text += decoder.decode(b"", final=True)
            if pending_text:
                with output_lock:
                    process_line(pending_text)
        except (OSError, ValueError):
            logger.debug("Could not fully read 7-Zip Collection progress output", exc_info=True)

    reader = threading.Thread(target=drain_output, name="mvtb-7zip-output", daemon=True)
    reader.start()
    started = time.monotonic()
    last_reported = (-1, -1, -1)
    last_callback_at = 0.0
    last_logged_bucket = -1
    last_logged_at = started
    timed_out = False
    try:
        while process.poll() is None:
            if time.monotonic() - started > 12 * 60 * 60:
                timed_out = True
                raise TimeoutError("7-Zip Collection archive creation exceeded the 12-hour safety timeout.")
            with output_lock:
                percent = int(progress_state["percent"])
                scan_files = int(progress_state["scan_files"])
                scan_bytes = int(progress_state["scan_bytes"])
                files_completed = int(progress_state["files_completed"])
                completed_file_bytes = int(progress_state["bytes_completed"])
                received_output_bytes = int(progress_state["output_bytes"])
                output_lines = int(progress_state["output_lines"])
                file_log_lines = int(progress_state["file_log_lines"])
                unmatched_samples = tuple(progress_state["unmatched_file_samples"])
                last_output_line = str(progress_state["last_output_line"])
            # Percentage output is the most granular source. Completed-file
            # byte totals are the independent fallback; both are monotonic.
            # Reserve the first 10% of the archive phase for 7-Zip's real
            # pre-compression scan. Compression then advances through the
            # remaining 90%, keeping the bar monotonic across both phases.
            if percent == 0 and files_completed == 0 and scan_files > 0:
                scan_ratio = min(1.0, scan_files / max(1, total_files))
                phase_percent = int(round(scan_ratio * 10))
                processed_bytes = int(max(0, total_bytes) * phase_percent / 100)
            else:
                compression_ratio = max(
                    min(1.0, percent / 100),
                    min(1.0, completed_file_bytes / max(1, total_bytes)),
                )
                phase_percent = 10 + int(round(compression_ratio * 90))
                processed_bytes = int(max(0, total_bytes) * phase_percent / 100)
            processed_bytes = min(max(0, total_bytes), processed_bytes)
            display_percent = int(round(processed_bytes * 100 / max(1, total_bytes)))
            now = time.monotonic()
            signature = (processed_bytes, files_completed, percent)
            if progress_callback is not None and (
                signature != last_reported or now - last_callback_at >= 0.5
            ):
                base_label = _tr_source(
                    "Creating installed mod-files ZIP archive ({threads} threads)",
                    threads=thread_count,
                )
                if percent == 0 and scan_files > 0:
                    activity = _tr_source("7-Zip is scanning and preparing the input file list")
                    label = (
                        f"{base_label} · {activity} · scanned {scan_files}/{total_files} files · "
                        f"{_collection_format_bytes(scan_bytes)} scanned"
                    )
                else:
                    activity = _tr_source("7-Zip is compressing installed files")
                    label = (
                        f"{base_label} · {activity} · {files_completed}/{total_files} files · "
                        f"{_collection_format_bytes(completed_file_bytes)}/"
                        f"{_collection_format_bytes(total_bytes)}"
                    )
                progress_callback(
                    processed_bytes, max(1, total_bytes), label, "archive_create",
                )
                last_reported = signature
                last_callback_at = now

            bucket = display_percent // 5
            if bucket > last_logged_bucket or now - last_logged_at >= 15.0:
                logger.info(
                    "7-Zip Collection archive progress: %d%%; files=%d/%d; data=%s/%s; "
                    "elapsed=%.1fs; output_bytes=%d; output_lines=%d; file_log_lines=%d; "
                    "scan_files=%d/%d; scan_data=%s; unmatched_file_log_samples=%r; last_output=%r",
                    display_percent, files_completed, total_files,
                    _collection_format_bytes(processed_bytes),
                    _collection_format_bytes(total_bytes), now - started,
                    received_output_bytes, output_lines, file_log_lines,
                    scan_files, total_files, _collection_format_bytes(scan_bytes),
                    unmatched_samples, last_output_line,
                )
                last_logged_bucket = max(last_logged_bucket, bucket)
                last_logged_at = now
            time.sleep(0.20)
        return_code = process.wait()
    except OperationCancelled:
        try:
            process.terminate()
            process.wait(timeout=5)
        except Exception:
            try:
                process.kill()
                process.wait(timeout=5)
            except Exception:
                pass
        raise
    except Exception:
        try:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
        except Exception:
            try:
                process.kill()
                process.wait(timeout=5)
            except Exception:
                pass
        raise
    finally:
        reader.join(timeout=3)
        try:
            if process.stdout is not None:
                process.stdout.close()
        except Exception:
            pass

    with output_lock:
        detail = bytes(output_tail).decode("utf-8", errors="replace").strip()
        final_files_completed = int(progress_state["files_completed"])
        final_bytes_completed = int(progress_state["bytes_completed"])
        final_percent = int(progress_state["percent"])
    if timed_out or return_code != 0:
        raise RuntimeError(
            f"7-Zip failed with exit code {return_code}; output: {detail[-2000:]}"
        )
    if progress_callback is not None:
        progress_callback(
            max(1, total_bytes), max(1, total_bytes),
            _tr_source(
                "Creating installed mod-files ZIP archive ({threads} threads)",
                threads=thread_count,
            ) + f" · {max(total_files, final_files_completed)}/{total_files} files · "
                f"{_collection_format_bytes(total_bytes)}/{_collection_format_bytes(total_bytes)}",
            "archive_create",
        )
    reported_final_bytes = min(
        max(0, total_bytes),
        max(final_bytes_completed, int(max(0, total_bytes) * final_percent / 100)),
    )
    logger.info(
        "7-Zip Collection archive process finished: exit_code=%d files_reported=%d/%d bytes_reported=%s/%s percentage_reported=%d%%; archive member validation follows",
        return_code, final_files_completed, total_files,
        _collection_format_bytes(reported_final_bytes),
        _collection_format_bytes(total_bytes), final_percent,
    )


def attach_collection_mod_files_archive(bundle_path: str | Path, source_type: str,
                                        source_root: str | Path,
                                        state: dict[str, Any] | None,
                                        game_id: str,
                                        logger: logging.Logger,
                                        *, archive_output_path: str | Path | None = None,
                                        progress_callback: Callable[[int, int, str, str], None] | None = None) -> dict[str, Any]:
    """Create one ZIP sidecar, preferring multithreaded 7-Zip when available.

    7-Zip reads a UTF-8 list of already-validated relative ``mods/...`` paths.
    It writes the same portable member layout as the Python fallback, without
    copying source files into an intermediate staging directory. Python's
    zipfile implementation remains the automatic fallback when 7-Zip is not
    available or cannot safely represent the selected source path layout.
    """
    bundle = Path(bundle_path).expanduser().resolve()
    manifest, extras = _bundle_parts(bundle)
    root = Path(source_root).expanduser().resolve()
    manager = str(_mapping(manifest.get("source")).get("manager") or "").casefold()
    manifest_extensions = _mapping(manifest.get("extensions"))
    transfer_selection = normalize_selection(_mapping(manifest_extensions.get("transferSelection")))
    include_dependency_metadata = transfer_selection["dependencies"]
    if source_type == "mo2_profile":
        if manager != "mo2":
            raise CollectionTransferError("The selected package is not an MO2 profile export.")
        from .mo2_instance import mo2_instance_paths
        archive_source_root = Path(mo2_instance_paths(root)["mods"]).resolve()
    elif manager != "vortex":
        raise CollectionTransferError("The selected package is not a Vortex profile/Collection export.")
    else:
        if state is None:
            raise CollectionTransferError("Full Vortex state is required to export installed mod files. Scanner-only reports do not contain enough data.")
        from .vortex_direct import _resolve_staging_folder
        archive_source_root = _resolve_staging_folder(state, root, game_id).resolve()

    sidecar = (
        Path(archive_output_path).expanduser().resolve()
        if archive_output_path not in (None, "")
        else collection_mod_archive_path(bundle).resolve()
    )
    if sidecar == bundle:
        raise CollectionTransferError("The mod-file archive must be a separate file from the profile metadata package.")
    if sidecar.suffix.casefold() != ".zip":
        raise CollectionTransferError("The installed mod-files archive must use the .zip extension.")
    if sidecar.exists():
        raise FileExistsError(f"The selected mod-files archive already exists: {sidecar}")
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{sidecar.name}.", suffix=".tmp", dir=sidecar.parent)
    os.close(fd)
    temporary = Path(temp_name)
    temporary.unlink(missing_ok=True)  # 7-Zip must create a new archive, not update an empty temp file.

    files_index: list[dict[str, Any]] = []
    mods_index: list[dict[str, Any]] = []
    included_refs: set[str] = set()
    included_folders: set[str] = set()
    included_members: set[str] = set()
    file_sources: list[tuple[Path, str, int]] = []
    total_bytes = 0
    source_records = [
        record for record in manifest.get("mods", [])
        if isinstance(record, dict) and record.get("id")
    ]

    def report_progress(current: int, total: int, label: str, unit: str = "mod_files") -> None:
        if progress_callback is not None:
            try:
                progress_callback(current, total, label, unit)
            except OperationCancelled:
                raise
            except Exception:
                logger.debug("Collection mod-file packing progress callback failed", exc_info=True)

    report_progress(0, len(source_records), "Preparing installed mod files")
    try:
        for record_index, record in enumerate(source_records, start=1):
            mod_ref = str(record["id"])
            report_progress(
                record_index - 1, len(source_records),
                f"Preparing mod {record_index}/{len(source_records)}: {record.get('name') or mod_ref}",
            )
            try:
                source_folder, folder_relative = _collection_mod_folder(
                    record, source_type, root, state, game_id, logger,
                )
            except FileNotFoundError as exc:
                logger.warning("Mod files not exported: %s", exc)
                continue

            # Parse Bethesda plugin headers before packaging. The result remains
            # profile metadata and is therefore attached to the manifest.
            if isinstance(record, dict):
                plugin_scan = (
                    scan_mod_plugin_masters(source_folder, logger)
                    if include_dependency_metadata
                    else {"pluginFiles": [], "pluginMasterDependencies": []}
                )
                record["pluginFiles"] = plugin_scan.get("pluginFiles", [])
                record["pluginMasterDependencies"] = plugin_scan.get("pluginMasterDependencies", [])


            folder_identity = folder_relative.casefold()
            if folder_identity in included_folders:
                logger.warning("Duplicate source mod folder referenced by multiple records; packed only once: %s", folder_relative)
                continue
            file_count = 0
            mod_bytes = 0
            for file_path, relative_file, file_size in _iter_collection_mod_files(source_folder, logger):
                member = f"mods/{folder_relative}/{relative_file}"
                from .bundle import _safe_member_name
                member = _safe_member_name(member)
                member_identity = member.casefold()
                if member_identity in included_members:
                    raise CollectionTransferError(f"Duplicate mod-file path would be created in the sidecar archive: {member}")
                included_members.add(member_identity)
                file_sources.append((file_path, member, file_size))
                files_index.append({"path": member, "sizeBytes": file_size})
                file_count += 1
                mod_bytes += file_size
                total_bytes += file_size
                if total_bytes > _COLLECTION_MOD_ARCHIVE_MAX_BYTES:
                    raise CollectionTransferError("The selected mod folders exceed the 100 GiB Collection sidecar limit.")
            if file_count:
                included_refs.add(mod_ref)
                included_folders.add(folder_identity)
                mods_index.append({"id": mod_ref, "name": str(record.get("name") or mod_ref),
                                   "folder": folder_relative, "fileCount": file_count,
                                   "sizeBytes": mod_bytes})
                logger.info("Prepared mod-file list: %s files=%d bytes=%d", record.get("name") or mod_ref, file_count, mod_bytes)
            else:
                logger.warning("No regular files found in source mod folder: %s", record.get("name") or mod_ref)

        report_progress(len(source_records), len(source_records), "Installed mod files inventoried")
        if not files_index:
            raise CollectionTransferError("No installed mod files were found to export. Check the source staging/mods folder and try again.")

        annotate_plugin_master_targets(
            [record for record in manifest.get("mods", []) if isinstance(record, dict)], logger, game_id=game_id
        )
        manifest_extensions = _mapping(manifest.get("extensions"))
        manifest_extensions.pop("nexusFileRequirementCache", None)
        manifest["extensions"] = manifest_extensions

        # Archive creation has its own progress phase, separate from the
        # preceding directory/file inventory phase.
        report_progress(
            0, max(1, total_bytes), _tr_source("Creating installed mod-files ZIP archive"),
            "archive_create",
        )

        # 7-Zip receives paths relative to the parent of the actual mods root.
        # The archive's portable top-level folder is always named "mods".
        seven_zip = None
        fallback_reason = None
        list_file: Path | None = None
        list_paths: list[str] = []
        seven_zip_workspace: Path | None = None
        try:
            from .vortex_files import _find_seven_zip_executable
            seven_zip = _find_seven_zip_executable()
        except Exception as exc:
            fallback_reason = f"7-Zip detection failed: {exc}"
        if not seven_zip:
            fallback_reason = fallback_reason or "7-Zip executable was not found"

        if seven_zip:
            try:
                # Expose any source root (including Vortex's ``skyrimse``)
                # through a temporary ``mods`` alias. This preserves the
                # portable archive layout without staging or copying 73 GB.
                seven_zip_workspace = _create_collection_7zip_workspace(
                    archive_source_root, sidecar.parent, logger,
                )
                working_directory = seven_zip_workspace
                for file_path, member, _size in file_sources:
                    relative_inside_root = file_path.resolve().relative_to(archive_source_root).as_posix()
                    relative_from_alias = f"mods/{relative_inside_root}"
                    if relative_from_alias.casefold() != member.casefold():
                        raise ValueError(
                            f"source path cannot be represented with the portable archive name: {file_path}"
                        )
                    if "\n" in relative_from_alias or "\r" in relative_from_alias:
                        raise ValueError("a source file path contains a newline and cannot be represented in a 7-Zip list file")
                    list_paths.append(relative_from_alias)
                list_fd, list_name = tempfile.mkstemp(
                    prefix=".mvtb-collection-7zip-", suffix=".txt", dir=sidecar.parent,
                )
                list_file = Path(list_name)
                with os.fdopen(list_fd, "w", encoding="utf-8", newline="\n") as stream:
                    for entry in list_paths:
                        stream.write(entry)
                        stream.write("\n")
                thread_count = _collection_7zip_thread_count()
                member_sizes = {
                    member.replace("\\", "/").casefold(): size
                    for _file_path, member, size in file_sources
                }
                _run_collection_7zip_archive(
                    seven_zip, temporary, list_file, working_directory,
                    total_bytes, thread_count, report_progress, logger,
                    member_sizes=member_sizes,
                )
                # Confirm that every requested entry is present exactly once and
                # with the expected uncompressed length before adding our index.
                with zipfile.ZipFile(temporary, "r") as archive:
                    archive_infos = {
                        info.filename.replace("\\", "/"): info
                        for info in archive.infolist() if not info.is_dir()
                    }
                    expected_member_paths = {item["path"] for item in files_index}
                    if set(archive_infos) != expected_member_paths:
                        missing = len(expected_member_paths - set(archive_infos))
                        unexpected = len(set(archive_infos) - expected_member_paths)
                        raise RuntimeError(
                            f"7-Zip archive member validation failed (missing={missing}, unexpected={unexpected})."
                        )
                    for item in files_index:
                        info = archive_infos[item["path"]]
                        if int(info.file_size) != int(item["sizeBytes"]):
                            raise RuntimeError(f"7-Zip archive member size mismatch: {item['path']}")
                        # ZIP's CRC-32 is verified by zipfile while extracting;
                        # the sidecar's package-level SHA-256 protects the full ZIP.
                        item["crc32"] = f"{int(info.CRC) & 0xFFFFFFFF:08x}"
                with zipfile.ZipFile(temporary, "a", compression=zipfile.ZIP_STORED,
                                     allowZip64=True) as archive:
                    index_payload = {
                        "format": _COLLECTION_MOD_ARCHIVE_FORMAT,
                        "schemaVersion": _COLLECTION_MOD_ARCHIVE_VERSION,
                        "archiveEngine": "7zip",
                        "fileChecksumAlgorithm": "zip-crc32",
                        "mods": mods_index,
                        "files": files_index,
                    }
                    archive.writestr(
                        "collection-mod-files.json",
                        json.dumps(index_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                        compress_type=zipfile.ZIP_STORED,
                    )
                archive_engine = "7zip"
                compression_threads = thread_count
                logger.info(
                    "Collection sidecar packed with 7-Zip: threads=%d files=%d uncompressed_bytes=%d method=Deflate level=1",
                    thread_count, len(files_index), total_bytes,
                )
            except OperationCancelled:
                raise
            except Exception as exc:
                fallback_reason = f"7-Zip archive creation/validation failed: {exc}"
                logger.warning("7-Zip Collection archive path failed; falling back to Python ZIP: %s", fallback_reason)
                temporary.unlink(missing_ok=True)
                Path(str(temporary) + ".tmp").unlink(missing_ok=True)
                for file_name in files_index:
                    file_name.pop("crc32", None)
                list_paths.clear()
                archive_engine = "python-zipfile"
                compression_threads = 1
            finally:
                if list_file is not None:
                    list_file.unlink(missing_ok=True)
                _remove_collection_7zip_workspace(seven_zip_workspace, logger)
        else:
            archive_engine = "python-zipfile"
            compression_threads = 1
            logger.info("7-Zip is not being used for this Collection export; Python ZIP fallback selected: %s",
                        fallback_reason or "not available")

        if archive_engine == "python-zipfile":
            total_files = len(file_sources)
            packed_bytes = 0
            report_progress(
                0, max(1, total_bytes), _tr_source("Creating installed mod-files ZIP archive"),
                "archive_create",
            )
            try:
                with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED,
                                     compresslevel=1, allowZip64=True) as archive:
                    for file_index, (file_path, member, expected_size) in enumerate(file_sources, start=1):
                        file_hash = hashlib.sha256()
                        size = 0
                        zip_info = zipfile.ZipInfo.from_file(file_path, member)
                        zip_info.compress_type = zipfile.ZIP_DEFLATED
                        with file_path.open("rb") as source_stream, archive.open(
                            zip_info, "w", force_zip64=True,
                        ) as archive_stream:
                            while True:
                                chunk = source_stream.read(1024 * 1024)
                                if not chunk:
                                    break
                                archive_stream.write(chunk)
                                file_hash.update(chunk)
                                size += len(chunk)
                                packed_bytes += len(chunk)
                                report_progress(
                                    packed_bytes, max(1, total_bytes),
                                    _tr_source("Creating installed mod-files ZIP archive: {filename}",
                                               filename=file_path.name),
                                    "archive_create",
                                )
                        if size != expected_size:
                            raise CollectionTransferError(f"Source file changed while packing: {file_path}")
                        files_index[file_index - 1]["sha256"] = file_hash.hexdigest()
                        report_progress(packed_bytes, max(1, total_bytes),
                                        _tr_source("Creating installed mod-files ZIP archive: {filename}",
                                                   filename=file_path.name),
                                        "archive_create")
                    index_payload = {
                        "format": _COLLECTION_MOD_ARCHIVE_FORMAT,
                        "schemaVersion": _COLLECTION_MOD_ARCHIVE_VERSION,
                        "archiveEngine": "python-zipfile",
                        "fileChecksumAlgorithm": "sha256",
                        "mods": mods_index,
                        "files": files_index,
                    }
                    archive.writestr(
                        "collection-mod-files.json",
                        json.dumps(index_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                    )
            except Exception:
                temporary.unlink(missing_ok=True)
                raise

        report_progress(
            max(1, total_bytes), max(1, total_bytes),
            _tr_source("Creating installed mod-files ZIP archive"), "archive_create",
        )
        os.replace(temporary, sidecar)
    except Exception:
        temporary.unlink(missing_ok=True)
        Path(str(temporary) + ".tmp").unlink(missing_ok=True)
        raise

    # Hash the finished archive with a larger buffer. This is the single
    # package-level SHA-256 pass; 7-Zip entry CRCs remain independently checked
    # by zipfile while extracting.
    archive_hash = hashlib.sha256()
    archive_size = sidecar.stat().st_size
    hashed_bytes = 0
    with sidecar.open("rb") as stream:
        while True:
            report_progress(hashed_bytes, max(1, archive_size), "Verifying packed mod-file archive", "archive_verify")
            chunk = stream.read(8 * 1024 * 1024)
            if not chunk:
                break
            archive_hash.update(chunk)
            hashed_bytes += len(chunk)
    report_progress(archive_size, max(1, archive_size), "Mod-file archive verified", "archive_verify")

    extensions = _mapping(manifest.get("extensions"))
    extensions["collectionModFiles"] = {
        "fileName": sidecar.name,
        "format": _COLLECTION_MOD_ARCHIVE_FORMAT,
        "schemaVersion": _COLLECTION_MOD_ARCHIVE_VERSION,
        "compression": "zip-deflate-level-1",
        "archiveEngine": archive_engine,
        "compressionThreads": compression_threads,
        "fileChecksumAlgorithm": "zip-crc32" if archive_engine == "7zip" else "sha256",
        "sha256": archive_hash.hexdigest(),
        "sizeBytes": archive_size,
        "modsIncluded": len(mods_index),
        "modsMissing": max(0, len(manifest.get("mods", [])) - len(included_refs)),
        "filesIncluded": len(files_index),
        "uncompressedBytes": total_bytes,
    }
    manifest["extensions"] = extensions
    try:
        create_bundle(bundle, manifest, extra_files=extras, logger=logger)
    except Exception:
        sidecar.unlink(missing_ok=True)
        raise
    logger.info(
        "Collection mod-file sidecar created: %s engine=%s threads=%d mods=%d files=%d bytes=%d compression=deflate-1",
        sidecar.name, archive_engine, compression_threads, len(mods_index), len(files_index), total_bytes,
    )
    return {"modFilesArchive": str(sidecar), "modsIncluded": len(mods_index),
            "modsMissing": max(0, len(manifest.get("mods", [])) - len(included_refs)),
            "filesIncluded": len(files_index), "uncompressedBytes": total_bytes,
            "archiveBytes": archive_size, "sha256": archive_hash.hexdigest(),
            "archiveEngine": archive_engine, "compressionThreads": compression_threads}

def _run_collection_7zip_extract(
    executable: str,
    archive_path: Path,
    target_root: Path,
    member_names: list[str],
    total_bytes: int,
    logger: logging.Logger,
    *,
    progress_callback: Callable[[int, int, str, str], None] | None = None,
    cancel_check: Callable[[], None] | None = None,
) -> int:
    """Extract an already-preflighted Collection ZIP with multithreaded 7-Zip.

    A UTF-8 list file restricts extraction to the exact, prevalidated members;
    wildcard expansion is disabled. ZIP CRC checks are performed by 7-Zip while
    reading each member. The caller verifies the exact resulting file inventory.
    """
    from .vortex_files import _archive_subprocess_kwargs

    thread_count = _collection_7zip_thread_count()
    list_path: Path | None = None
    process: subprocess.Popen | None = None
    output_tail = bytearray()
    state = {"percent": 0, "output_bytes": 0, "output_lines": 0, "last_line": ""}
    state_lock = threading.Lock()
    started = time.monotonic()
    timed_out = False
    try:
        fd, raw_list_path = tempfile.mkstemp(
            prefix=".mvtb-collection-extract-", suffix=".txt", dir=str(target_root.parent),
        )
        list_path = Path(raw_list_path)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write("collection-mod-files.json\n")
            for name in member_names:
                stream.write(name.replace("\\", "/") + "\n")

        command = [
            str(executable), "x", "-tzip", f"-mmt={thread_count}",
            "-bso1", "-bsp1", "-bb0", "-scsUTF-8", "-sccUTF-8", "-spd", "-y",
            f"-o{target_root}", str(archive_path), f"@{list_path}",
        ]
        logger.info(
            "Starting 7-Zip Collection extraction: threads=%d files=%d bytes=%d "
            "progress=percentage exact_member_list=%s",
            thread_count, len(member_names), total_bytes, list_path.name,
        )
        process = subprocess.Popen(
            command, cwd=str(target_root.parent), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=8192,
            **_archive_subprocess_kwargs(),
        )

        def drain_output() -> None:
            stream = process.stdout if process is not None else None
            if stream is None:
                return
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            pending = ""

            def consume(line: str) -> None:
                stripped = line.strip()
                if not stripped:
                    return
                with state_lock:
                    state["output_lines"] += 1
                    state["last_line"] = stripped[:240]
                    match = re.match(r"^\s*(\d{1,3})%(?:\s|$)", stripped)
                    if match:
                        state["percent"] = max(state["percent"], min(100, int(match.group(1))))

            try:
                while True:
                    chunk = stream.read1(8192) if hasattr(stream, "read1") else stream.read(8192)
                    if not chunk:
                        break
                    with state_lock:
                        state["output_bytes"] += len(chunk)
                        output_tail.extend(chunk)
                        if len(output_tail) > 16384:
                            del output_tail[:-8192]
                    pending += decoder.decode(chunk)
                    lines = re.split(r"[\r\n]", pending)
                    pending = lines.pop() if lines else ""
                    for line in lines:
                        consume(line)
                pending += decoder.decode(b"", final=True)
                if pending:
                    consume(pending)
            except (OSError, ValueError):
                logger.debug("Could not fully read 7-Zip Collection extraction output", exc_info=True)

        reader = threading.Thread(target=drain_output, name="mvtb-7zip-extract-output", daemon=True)
        reader.start()
        last_reported = -1
        last_callback_at = 0.0
        last_logged_bucket = -1
        last_logged_at = started
        while process.poll() is None:
            if cancel_check is not None:
                cancel_check()
            elapsed = time.monotonic() - started
            if elapsed > 12 * 60 * 60:
                timed_out = True
                raise TimeoutError("7-Zip Collection extraction exceeded the 12-hour safety timeout.")
            with state_lock:
                percent = int(state["percent"])
                output_bytes = int(state["output_bytes"])
                output_lines = int(state["output_lines"])
                last_line = str(state["last_line"])
            current = min(max(0, total_bytes), int(max(0, total_bytes) * percent / 100))
            now = time.monotonic()
            if progress_callback is not None and (percent != last_reported or now - last_callback_at >= 0.5):
                label = (
                    _tr_source("Extracting installed mod-files ZIP archive ({threads} threads)", threads=thread_count)
                    + f" · 7-Zip · {percent}% · { _collection_format_bytes(current) }/"
                    + _collection_format_bytes(total_bytes)
                )
                progress_callback(current, max(1, total_bytes), label, "archive_extract")
                last_reported = percent
                last_callback_at = now
            bucket = percent // 10
            if bucket > last_logged_bucket or now - last_logged_at >= 15.0:
                logger.info(
                    "7-Zip Collection extraction progress: %d%%; data=%s/%s; elapsed=%.1fs; "
                    "output_bytes=%d; output_lines=%d; last_output=%r",
                    percent, _collection_format_bytes(current), _collection_format_bytes(total_bytes),
                    elapsed, output_bytes, output_lines, last_line,
                )
                last_logged_bucket = max(last_logged_bucket, bucket)
                last_logged_at = now
            time.sleep(0.20)
        return_code = process.wait()
        reader.join(timeout=3)
        with state_lock:
            final_percent = int(state["percent"])
            detail = bytes(output_tail).decode("utf-8", errors="replace").strip()
        if timed_out or return_code != 0:
            raise CollectionTransferError(
                f"7-Zip could not extract the Collection mod-file archive (exit code {return_code}): {detail[-2000:]}"
            )
        if progress_callback is not None:
            progress_callback(
                max(1, total_bytes), max(1, total_bytes),
                _tr_source("Extracting installed mod-files ZIP archive ({threads} threads)", threads=thread_count)
                + f" · 7-Zip · {max(100, final_percent)}%", "archive_extract",
            )
        logger.info(
            "7-Zip Collection extraction finished: exit_code=%d reported_percent=%d files=%d bytes=%d elapsed=%.1fs",
            return_code, final_percent, len(member_names), total_bytes, time.monotonic() - started,
        )
        return thread_count
    except OperationCancelled:
        if process is not None:
            try:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=5)
                except Exception:
                    pass
        raise
    except Exception:
        if process is not None:
            try:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=5)
                except Exception:
                    pass
        raise
    finally:
        if list_path is not None:
            try:
                list_path.unlink(missing_ok=True)
            except OSError:
                logger.debug("Could not remove temporary Collection extraction list: %s", list_path, exc_info=True)
        if process is not None and process.stdout is not None:
            try:
                process.stdout.close()
            except Exception:
                pass


def _inventory_extracted_collection_tree(target_root: Path) -> dict[str, int]:
    """Return exact extracted relative file paths and sizes without following links."""
    import stat

    files: dict[str, int] = {}
    pending = [target_root]
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    while pending:
        current = pending.pop()
        with os.scandir(current) as iterator:
            for entry in iterator:
                info = entry.stat(follow_symlinks=False)
                attributes = int(getattr(info, "st_file_attributes", 0) or 0)
                if stat.S_ISLNK(info.st_mode) or attributes & reparse_flag:
                    raise CollectionTransferError(
                        f"Extracted Collection archive unexpectedly created a link/reparse point: {entry.path}"
                    )
                entry_path = Path(entry.path)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(entry_path)
                elif stat.S_ISREG(info.st_mode):
                    relative = entry_path.relative_to(target_root).as_posix()
                    files[relative] = max(0, int(info.st_size))
                else:
                    raise CollectionTransferError(
                        f"Extracted Collection archive created an unsupported filesystem entry: {entry.path}"
                    )
    return files


def extract_collection_mod_files_archive(
    bundle_path: str | Path, sidecar_path: str | Path, destination: str | Path,
    logger: logging.Logger, *,
    progress_callback: Callable[[int, int, str, str], None] | None = None,
    cancel_check: Callable[[], None] | None = None,
    include_mod_refs: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Verify and safely extract the optional mod-file sidecar to a temporary mods root.

    Multithreaded 7-Zip is preferred for large sidecars. Python zipfile remains
    the safe fallback if 7-Zip is unavailable. The package SHA-256, ZIP member
    CRCs, archive index, safe paths and exact extracted inventory are all checked.
    """
    bundle = Path(bundle_path).expanduser().resolve()
    sidecar = Path(sidecar_path).expanduser().resolve()
    inspection = inspect_bundle(bundle, logger)
    if not sidecar.is_file():
        raise FileNotFoundError(f"Collection mod-file archive not found: {sidecar}")
    manifest, _extras = _bundle_parts(bundle)
    metadata = _mapping(_mapping(manifest.get("extensions")).get("collectionModFiles"))
    if not metadata:
        raise CollectionTransferError("The selected .mvtb package does not reference a separate mod-file archive.")
    expected_size = metadata.get("sizeBytes")
    if expected_size is not None and sidecar.stat().st_size != int(expected_size):
        raise CollectionTransferError("The mod-file archive size does not match the selected .mvtb package.")

    def report_progress(current: int, total: int, label: str, unit: str = "mod_files") -> None:
        if progress_callback is not None:
            try:
                progress_callback(current, total, label, unit)
            except OperationCancelled:
                raise
            except Exception:
                logger.debug("Collection mod-file extraction progress callback failed", exc_info=True)

    expected_hash = str(metadata.get("sha256") or "").casefold()
    archive_hash_verified = False
    if expected_hash:
        report_progress(0, 1, "Verifying installed mod-files archive", "archive_verify")
        digest = hashlib.sha256()
        verified_bytes = 0
        verification_total = max(1, int(sidecar.stat().st_size))
        with sidecar.open("rb") as stream:
            while True:
                if cancel_check is not None:
                    cancel_check()
                chunk = stream.read(16 * 1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                verified_bytes += len(chunk)
                report_progress(verified_bytes, verification_total, "Verifying installed mod-files archive", "archive_verify")
        if digest.hexdigest().casefold() != expected_hash:
            raise CollectionTransferError("The mod-file archive SHA-256 does not match the selected .mvtb package.")
        archive_hash_verified = True
        report_progress(1, 1, "Installed mod-files archive verified", "archive_verify")

    target_root = Path(destination).expanduser().resolve()
    if target_root.exists() and any(target_root.iterdir()):
        raise CollectionTransferError(f"Collection extraction target is not empty: {target_root}")
    target_root.mkdir(parents=True, exist_ok=True)
    mods_root = target_root / "mods"
    expected_sizes: dict[str, int] = {}
    expected_digests: dict[str, str] = {}
    all_expected_sizes: dict[str, int] = {}
    all_expected_digests: dict[str, str] = {}
    try:
        with zipfile.ZipFile(sidecar, "r") as archive:
            names: set[str] = set()
            total_uncompressed = 0
            for info in archive.infolist():
                from .bundle import _safe_member_name
                safe_name = _safe_member_name(info.filename)
                if info.is_dir():
                    continue
                if safe_name in names:
                    raise CollectionTransferError(f"Duplicate path in mod-file archive: {safe_name}")
                names.add(safe_name)
                if info.file_size < 0:
                    raise CollectionTransferError(f"Invalid file size in mod-file archive: {safe_name}")
                total_uncompressed += info.file_size
                if total_uncompressed > _COLLECTION_MOD_ARCHIVE_MAX_BYTES:
                    raise CollectionTransferError("The mod-file archive exceeds the 100 GiB extraction limit.")
                unix_mode = (info.external_attr >> 16) & 0xFFFF
                if (unix_mode & 0o170000) == 0o120000:
                    raise CollectionTransferError(f"Symbolic links are not allowed in mod-file archives: {safe_name}")
            if "collection-mod-files.json" not in names:
                raise CollectionTransferError("The mod-file archive is missing collection-mod-files.json.")
            if archive.getinfo("collection-mod-files.json").file_size > 128 * 1024 * 1024:
                raise CollectionTransferError("The mod-file archive index is unexpectedly large.")
            index = json.loads(archive.read("collection-mod-files.json").decode("utf-8-sig"))
            if index.get("format") != _COLLECTION_MOD_ARCHIVE_FORMAT or index.get("schemaVersion") != _COLLECTION_MOD_ARCHIVE_VERSION:
                raise CollectionTransferError("Unsupported Collection mod-file archive format/version.")
            listed_files = index.get("files") if isinstance(index.get("files"), list) else []
            indexed_mods = index.get("mods") if isinstance(index.get("mods"), list) else []
            expected_members = {"collection-mod-files.json"}
            for item in listed_files:
                if not isinstance(item, dict):
                    raise CollectionTransferError("Malformed file record in mod-file archive index.")
                from .bundle import _safe_member_name
                member = _safe_member_name(str(item.get("path") or ""))
                if not member.startswith("mods/") or member not in names:
                    raise CollectionTransferError(f"Mod-file index references a missing or invalid member: {member}")
                if member in all_expected_sizes:
                    raise CollectionTransferError(f"Duplicate path in mod-file archive index: {member}")
                member_info = archive.getinfo(member)
                expected_crc = str(item.get("crc32") or "").casefold()
                if expected_crc and expected_crc != f"{int(member_info.CRC) & 0xFFFFFFFF:08x}":
                    raise CollectionTransferError(f"Archive CRC metadata did not match the ZIP directory: {member}")
                size = int(item.get("sizeBytes", -1))
                if size < 0 or size != int(member_info.file_size):
                    raise CollectionTransferError(f"Archive size metadata did not match the ZIP directory: {member}")
                expected_members.add(member)
                all_expected_sizes[member] = size
                expected_digest = str(item.get("sha256") or "").casefold()
                if expected_digest:
                    all_expected_digests[member] = expected_digest
            if names != expected_members:
                raise CollectionTransferError("The mod-file archive contains unindexed files or missing index entries.")

            # Selective extraction is driven by the preflight Mod Matching plan.
            # The entire archive index and directory are still validated above;
            # only the files for mods that need a source folder are written out.
            if include_mod_refs is None:
                selected_mods = [item for item in indexed_mods if isinstance(item, dict)]
            else:
                wanted_refs = {str(value) for value in include_mod_refs if str(value)}
                selected_mods = [
                    item for item in indexed_mods
                    if isinstance(item, dict) and str(item.get("id") or "") in wanted_refs
                ]
            selected_folders = {
                str(item.get("folder") or "") for item in selected_mods
                if str(item.get("folder") or "")
            }
            selected_file_records = []
            for item in listed_files:
                member = str(item.get("path") or "").replace("\\", "/")
                parts = member.split("/")
                if len(parts) >= 3 and parts[0] == "mods" and parts[1] in selected_folders:
                    selected_file_records.append(item)
                    expected_sizes[member] = all_expected_sizes[member]
                    if member in all_expected_digests:
                        expected_digests[member] = all_expected_digests[member]
            expected_extract_bytes = max(1, sum(expected_sizes.values()))
            report_progress(
                0, expected_extract_bytes,
                _tr_source("Extracting installed mod-files ZIP archive"), "archive_extract",
            )

            seven_zip = None
            if expected_sizes:
                try:
                    from .vortex_files import _find_seven_zip_executable
                    seven_zip = _find_seven_zip_executable()
                except Exception:
                    logger.debug("Could not locate 7-Zip for Collection extraction; using Python fallback", exc_info=True)
            else:
                logger.info("Collection sidecar extraction skipped: all selected mods already match installed MO2 targets")

            if seven_zip:
                try:
                    extraction_threads = _run_collection_7zip_extract(
                        seven_zip, sidecar, target_root, sorted(expected_sizes),
                        expected_extract_bytes, logger,
                        progress_callback=progress_callback, cancel_check=cancel_check,
                    )
                    extraction_engine = "7zip"
                except OSError as exc:
                    # If 7-Zip cannot be launched at all, fall back only after
                    # removing any partial output. A started 7-Zip process that
                    # reports archive/CRC errors is not silently bypassed.
                    logger.warning("Could not start 7-Zip Collection extraction; using Python fallback: %s", exc)
                    shutil.rmtree(target_root, ignore_errors=True)
                    target_root.mkdir(parents=True, exist_ok=True)
                    extraction_threads = 1
                    extraction_engine = "python-zipfile"
                    seven_zip = None
            else:
                extraction_threads = 1
                extraction_engine = "python-zipfile"

            if seven_zip is None:
                mods_root.mkdir(parents=True, exist_ok=True)
                extracted_files = 0
                extracted_bytes = 0
                for item in selected_file_records:
                    if cancel_check is not None:
                        cancel_check()
                    member = str(item.get("path") or "")
                    from .bundle import _safe_member_name
                    member = _safe_member_name(member)
                    target = (target_root / Path(*Path(member).parts)).resolve()
                    try:
                        target.relative_to(target_root)
                    except ValueError as exc:
                        raise CollectionTransferError(f"Unsafe extraction target: {member}") from exc
                    target.parent.mkdir(parents=True, exist_ok=True)
                    expected_digest = expected_digests.get(member, "")
                    digest = hashlib.sha256() if expected_digest and not archive_hash_verified else None
                    size = 0
                    member_info = archive.getinfo(member)
                    with archive.open(member, "r") as source, target.open("xb") as output:
                        while True:
                            if cancel_check is not None:
                                cancel_check()
                            chunk = source.read(4 * 1024 * 1024)
                            if not chunk:
                                break
                            output.write(chunk)
                            if digest is not None:
                                digest.update(chunk)
                            size += len(chunk)
                            report_progress(
                                extracted_bytes + size, expected_extract_bytes,
                                _tr_source("Extracting from installed mod-files ZIP archive: {filename}",
                                           filename=Path(member).name),
                                "archive_extract",
                            )
                    if size != expected_sizes[member]:
                        raise CollectionTransferError(f"Extracted file size did not match the archive index: {member}")
                    if digest is not None and digest.hexdigest().casefold() != expected_digest:
                        raise CollectionTransferError(f"Extracted file checksum did not match the archive index: {member}")
                    extracted_files += 1
                    extracted_bytes += size
                    report_progress(
                        extracted_bytes, expected_extract_bytes,
                        _tr_source("Extracting installed mod-files ZIP archive"), "archive_extract",
                    )
                extraction_engine = "python-zipfile"
        index_path = target_root / "collection-mod-files.json"
        if index_path.exists():
            index_path.unlink()
        mods_root.mkdir(parents=True, exist_ok=True)
        actual_files = _inventory_extracted_collection_tree(target_root)
        if actual_files != expected_sizes:
            missing = sorted(set(expected_sizes) - set(actual_files))[:5]
            extra = sorted(set(actual_files) - set(expected_sizes))[:5]
            wrong_size = sorted(
                member for member in set(actual_files).intersection(expected_sizes)
                if actual_files[member] != expected_sizes[member]
            )[:5]
            raise CollectionTransferError(
                "Extracted file inventory did not match the Collection index: "
                f"missing={missing}, extra={extra}, wrong_size={wrong_size}"
            )
        extracted_files = len(actual_files)
        extracted_bytes = sum(actual_files.values())
        if not archive_hash_verified and expected_digests:
            # Legacy packages without a whole-archive digest still receive the
            # per-file SHA-256 validation promised by their embedded index.
            for member, expected_digest in expected_digests.items():
                if cancel_check is not None:
                    cancel_check()
                digest = hashlib.sha256()
                with (target_root / Path(*Path(member).parts)).open("rb") as stream:
                    for chunk in iter(lambda: stream.read(16 * 1024 * 1024), b""):
                        digest.update(chunk)
                if digest.hexdigest().casefold() != expected_digest:
                    raise CollectionTransferError(f"Extracted file checksum did not match the archive index: {member}")
        report_progress(
            expected_extract_bytes, expected_extract_bytes,
            _tr_source("Extracting installed mod-files ZIP archive"), "archive_extract",
        )
    except OperationCancelled:
        raise
    except CollectionTransferError:
        raise
    except zipfile.BadZipFile as exc:
        raise CollectionTransferError("The selected mod-file archive is not a valid ZIP file.") from exc
    except (OSError, RuntimeError) as exc:
        raise CollectionTransferError(f"Could not extract the Collection mod-file archive: {exc}") from exc
    logger.info(
        "Collection mod files extracted and verified: engine=%s threads=%d mods=%d files=%d bytes=%d",
        extraction_engine, extraction_threads, len(index.get("mods") or []), extracted_files, extracted_bytes,
    )
    return {
        "modsRoot": str(mods_root), "mods": selected_mods,
        "filesIncluded": extracted_files, "bytesExtracted": extracted_bytes,
        "archiveModsAvailable": len(index.get("mods") or []),
        "selectedModsAvailable": len(selected_mods),
        "integrity": "verified", "bundleIntegrity": inspection.get("integrity"),
        "extractionEngine": extraction_engine, "extractionThreads": extraction_threads,
    }


def collection_mod_archive_for_bundle(bundle_path: str | Path) -> Path:
    """Resolve the sidecar filename embedded in a bundle, falling back to the standard name."""
    bundle = Path(bundle_path).expanduser()
    # The Collection GUI calls this helper while it is constructing the
    # default *new* export filename. At that point the .mvtb file is expected
    # not to exist yet, so do not feed a missing path into the strict bundle
    # reader. Older ZIP code raised FileNotFoundError (an OSError); the new
    # JSON/ZIP reader raises BundleError instead. Both cases must fall back to
    # the deterministic sidecar name rather than abort GUI startup.
    if not bundle.is_file():
        return collection_mod_archive_path(bundle)
    try:
        manifest, _extras = _bundle_parts(bundle)
        file_name = _mapping(_mapping(manifest.get("extensions")).get("collectionModFiles")).get("fileName")
        if isinstance(file_name, str) and file_name and Path(file_name).name == file_name:
            return bundle.with_name(file_name)
    except (BundleError, OSError, zipfile.BadZipFile, KeyError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    return collection_mod_archive_path(bundle)


def convert_vortex_collection_json_to_bundle(source_json: str | Path, output_bundle: str | Path,
                                             logger: logging.Logger) -> Path:
    """Convert Vortex's native collection.json into an integrity-protected MVTB JSON package.

    This follows the public ICollection shape used by Vortex: info, mods,
    modRules, and optional game-specific sections. Raw Vortex fields are kept
    alongside the normalized mod/rule records so unknown future fields are not
    discarded during an import/export round trip.
    """
    source_path = Path(source_json).expanduser().resolve()
    try:
        suffix = source_path.suffix.casefold()
        if suffix == ".json":
            native_bytes = source_path.read_bytes()
        elif suffix == ".zip":
            with zipfile.ZipFile(source_path, "r") as archive:
                candidates = [info for info in archive.infolist()
                              if Path(info.filename.replace("\\", "/")).name.casefold() == "collection.json"
                              and not info.is_dir()]
                if len(candidates) != 1:
                    raise CollectionTransferError(
                        f"Vortex ZIP must contain exactly one collection.json; found {len(candidates)}."
                    )
                if candidates[0].file_size > 32 * 1024 * 1024:
                    raise CollectionTransferError("Vortex collection.json exceeds the 32 MiB safety limit.")
                native_bytes = archive.read(candidates[0])
        elif suffix == ".7z":
            from .vortex_files import _find_seven_zip_executable
            seven_zip = _find_seven_zip_executable()
            if not seven_zip:
                raise CollectionTransferError(
                    "Importing a native Vortex .7z Collection requires 7-Zip. Select the extracted collection.json instead, or install 7-Zip."
                )
            listing = subprocess.run(
                [seven_zip, "l", "-slt", str(source_path)], capture_output=True,
                text=True, errors="replace", timeout=30, check=False,
            )
            if listing.returncode != 0:
                raise CollectionTransferError("7-Zip could not list the selected Vortex Collection archive.")
            entries: list[tuple[str, int, bool]] = []
            current: dict[str, str] = {}
            for line in listing.stdout.splitlines() + [""]:
                if not line.strip():
                    if current:
                        member = current.get("Path", "")
                        if Path(member.replace("\\", "/")).name.casefold() == "collection.json":
                            try:
                                size = int(current.get("Size", "0"))
                            except ValueError:
                                size = 0
                            entries.append((member, size, current.get("Folder", "-") == "+"))
                        current = {}
                elif " = " in line:
                    key, value = line.split(" = ", 1)
                    current[key.strip()] = value.strip()
            candidates = [item for item in entries if not item[2]]
            if len(candidates) != 1:
                raise CollectionTransferError(
                    f"Vortex 7z archive must contain exactly one collection.json; found {len(candidates)}."
                )
            member, size, _is_dir = candidates[0]
            if size > 32 * 1024 * 1024:
                raise CollectionTransferError("Vortex collection.json exceeds the 32 MiB safety limit.")
            from .bundle import _safe_member_name
            safe_member = _safe_member_name(member)
            extracted = subprocess.run(
                [seven_zip, "e", "-so", str(source_path), safe_member],
                capture_output=True, timeout=60, check=False,
            )
            if extracted.returncode != 0 or len(extracted.stdout) > 32 * 1024 * 1024:
                raise CollectionTransferError("7-Zip could not safely read collection.json from the Vortex archive.")
            native_bytes = extracted.stdout
        else:
            raise CollectionTransferError("Supported native Vortex inputs are collection.json, .zip, or .7z archives.")
        native = json.loads(native_bytes.decode("utf-8-sig"))
    except CollectionTransferError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, zipfile.BadZipFile,
            subprocess.SubprocessError) as exc:
        raise CollectionTransferError(f"Could not read native Vortex Collection data: {exc}") from exc
    if not isinstance(native, dict) or not isinstance(native.get("info"), dict):
        raise CollectionTransferError("The selected JSON is not a Vortex collection.json (missing 'info').")
    info = native["info"]
    native_mods = native.get("mods")
    if not isinstance(native_mods, list) or not native_mods:
        raise CollectionTransferError("Vortex collection.json contains no mod entries.")
    domain = str(info.get("domainName") or "").strip()
    if not domain:
        raise CollectionTransferError("Vortex collection.json does not specify info.domainName.")
    name = str(info.get("name") or source_path.stem or "Vortex Collection").strip()
    manifest = _manifest_base(
        domain, domain, "vortex", name,
        "Native Vortex collection.json converted to the MVTB Collection interchange format.",
    )
    mods: list[dict[str, Any]] = []
    profile_members: list[dict[str, Any]] = []
    raw_rules: list[dict[str, Any]] = []
    rule_map: list[dict[str, Any]] = []
    native_mod_map: list[dict[str, Any]] = []
    seen_refs: set[str] = set()
    for index, raw in enumerate(native_mods):
        if not isinstance(raw, dict):
            continue
        source = _mapping(raw.get("source"))
        source_type = str(source.get("type") or "").casefold()
        mod_id = source.get("modId") if source_type == "nexus" else None
        file_id = source.get("fileId") if source_type == "nexus" else None
        mod_name = str(raw.get("name") or f"Collection mod {index + 1}").strip()
        mod_ref = f"vortex-native-{index:04d}-{_safe_id(mod_name, 'mod')}"
        if mod_ref in seen_refs:
            mod_ref = f"{mod_ref}-{index}"
        seen_refs.add(mod_ref)
        logical_filename = str(source.get("logicalFilename") or "").strip()
        archive = None
        if logical_filename:
            archive = {
                "fileName": Path(logical_filename.replace("\\", "/")).name,
                "format": Path(logical_filename).suffix.lstrip(".") or None,
                "sha256": None,
                "sizeBytes": int(source.get("fileSize") or 0) * 1024 if str(source.get("fileSize") or "").isdigit() else None,
                "includedInBundle": False,
                "relativePath": None,
            }
        identifiers = {"nexusModId": mod_id, "nexusFileId": file_id, "other": {}}
        native_rule_index = len(raw_rules)
        raw_rules.append({
            "type": "recommends" if bool(raw.get("optional", False)) else "requires",
            "reference": {
                "id": logical_filename or mod_name,
                "idHint": mod_name,
                "archiveId": f"vortex-native-collection-{index}",
                "logicalFilename": logical_filename or None,
            },
            "phase": max(0, int(raw.get("phase") or 0)) if str(raw.get("phase") or "0").lstrip("-").isdigit() else 0,
        })
        rule_map.append({"ruleIndex": native_rule_index, "modRef": mod_ref})
        install_spec = {}
        for field in ("choices", "patches", "instructions", "fileOverrides", "hashes"):
            if raw.get(field) not in (None, {}, []):
                install_spec[field] = sanitize_collection_value(raw.get(field), key=field)
        mod_record = {
            "id": mod_ref,
            "name": mod_name,
            "archive": archive,
            "identifiers": identifiers,
            "version": str(raw.get("version") or "") or None,
            "categories": [],
            "modType": str(_mapping(raw.get("details")).get("type") or "") or None,
            "source": {"kind": source_type or "unknown", "name": source_type or None,
                       "url": source.get("url"), "site": "nexusmods.com" if mod_id else None,
                       "externalId": mod_id},
            "dependencies": [], "fomod": None, "pluginFiles": [], "fileOverrides": [], "notes": [],
            "extensions": {"vortex": {
                "collectionReference": {
                    "idHint": mod_name,
                    **({"tag": source.get("tag")} if source.get("tag") else {}),
                    **({"versionMatch": source.get("versionMatch")} if source.get("versionMatch") else {}),
                },
                "installSpec": install_spec,
                "nativeCollectionMod": sanitize_collection_value(raw),
            }},
        }
        mods.append(mod_record)
        native_mod_map.append({"nativeIndex": index, "modRef": mod_ref})
        try:
            phase = max(0, min(int(raw.get("phase") or 0), 1_000_000))
        except (TypeError, ValueError, OverflowError):
            phase = 0
        profile_members.append({
            "modRef": mod_ref, "enabled": not bool(raw.get("optional", False)),
            "priority": (index + 1) * 10, "installPhase": phase,
            "separator": "Vortex Collection", "collectionRuleIndex": native_rule_index,
            "collectionRuleType": "recommends" if bool(raw.get("optional", False)) else "requires",
            "collectionRulePhase": phase, "collectionRuleIgnored": False,
        })
    if not mods:
        raise CollectionTransferError("Vortex collection.json contains no usable mod records.")
    collection_ext = {
        "origin": "vortex-native-json",
        "name": name,
        "version": str(info.get("version") or info.get("revision") or "0"),
        "author": "Anonymous", "uploader": "Anonymous",
        "rules": raw_rules, "ruleMap": rule_map,
        "nativeModMap": native_mod_map,
        "nativeCollection": sanitize_collection_value(native),
        "nativeModRules": sanitize_collection_value(native.get("modRules", [])),
        "privacy": {"localPathsRemoved": True, "personalIdentityFieldsRemoved": True},
    }
    manifest["mods"] = mods
    manifest["profiles"] = [{
        "id": f"vortex-native-{_safe_id(name, 'collection')}", "name": name,
        "manager": "vortex", "gameDomain": domain, "mods": profile_members,
        "pluginOrder": [],
        "settings": {"iniTweaks": [], "conflictRules": [], "loadOrderRules": [], "tools": []},
        "extensions": {"vortexCollection": deepcopy(collection_ext)},
    }]
    manifest["extensions"] = {
        "transferSelection": normalize_selection(None),
        "vortexCollection": deepcopy(collection_ext),
    }
    result = create_bundle(output_bundle, manifest, logger=logger, text_format=True)
    checked = inspect_bundle(result, logger)
    logger.info("Native Vortex collection.json converted: name=%s mods=%d required=%d optional=%d",
                name, len(mods), sum(1 for item in profile_members if item["enabled"]),
                sum(1 for item in profile_members if not item["enabled"]))
    return result



def _portable_fomod_check_summary(value: Any) -> Any:
    """Remove machine-local paths from the FOMOD verification payload."""
    if isinstance(value, dict):
        hidden = {
            "moduleConfigPath", "fomodFolderPath", "candidateLocationsTried",
            "archivePath", "localPath", "sourcePath", "rawReference",
        }
        return {
            str(key): _portable_fomod_check_summary(item)
            for key, item in value.items()
            if str(key) not in hidden
        }
    if isinstance(value, list):
        return [_portable_fomod_check_summary(item) for item in value]
    return value


def _apply_collection_fomod_archive_check(
    state: dict[str, Any], game_id: str, source_root: str | Path | None,
    manifest: dict[str, Any], logger: logging.Logger,
    progress_callback: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run the same original-archive FOMOD verification used by Profile Transfer.

    This is deliberately limited to Vortex-backed Collections. A portable
    MO2-source package does not have Vortex's local download database and
    therefore must not pretend that its archive verification used the same
    evidence.
    """
    if source_root is None:
        raise CollectionTransferError(
            "FOMOD archive verification requires the selected Vortex user-data folder. "
            "Scan the live Vortex instance again and retry the export."
        )

    from .vortex_files import _find_installer_choices, _run_fomod_archive_countercheck

    root = resolve_vortex_user_data_folder(Path(source_root).expanduser())
    game_mods = _mapping(_mapping(_mapping(state.get("persistent")).get("mods")).get(game_id))
    records = manifest.get("mods") if isinstance(manifest.get("mods"), list) else []
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for record in records:
        if not isinstance(record, dict):
            continue
        vortex_ext = _mapping(_mapping(record.get("extensions")).get("vortex"))
        mod_key = str(vortex_ext.get("vortexModKey") or "").strip()
        source_mod = _mapping(game_mods.get(mod_key)) if mod_key else {}
        attrs = _mapping(source_mod.get("attributes"))
        archive_id = str(
            vortex_ext.get("archiveId") or source_mod.get("archiveId") or attrs.get("archiveId") or ""
        ).strip()
        download = _find_download(state, archive_id)
        if not download and source_mod:
            resolved_id, resolved_download = _download_for_mod(state, source_mod)
            if resolved_id:
                archive_id, download = resolved_id, resolved_download
        if not download:
            logger.info(
                "Collection FOMOD archive check skipped: no Vortex download record for mod=%s archiveId=%s",
                record.get("name") or mod_key or record.get("id"), archive_id or "unknown",
            )
            continue

        # Native Vortex profile exports keep installerChoices on the installed
        # mod attributes. Collection exports may only retain them in the
        # manifest's installSpec; use that as a safe fallback.
        install_spec = _mapping(vortex_ext.get("installSpec"))
        raw_fomod, _raw_fomod_source = _find_installer_choices(source_mod) if source_mod else (None, None)
        if raw_fomod in (None, {}, []):
            raw_fomod = install_spec.get("installerChoices")
        if raw_fomod in (None, {}, []):
            raw_fomod = attrs.get("fomod")
        archive_name = _download_filename(download) or str(attrs.get("fileName") or "")
        marker = (str(archive_id or ""), str(mod_key or record.get("id") or ""))
        if marker in seen:
            continue
        seen.add(marker)
        # For collection members that are downloads but not installed, the
        # download record itself remains sufficient for archive lookup.
        mod_for_check = source_mod or {
            "id": mod_key or str(record.get("id") or "collection-member"),
            "attributes": {
                "fileName": archive_name,
                "installerChoices": raw_fomod,
            },
        }
        candidates.append({
            "record": record,
            "mod": mod_for_check,
            "download": download,
            "modId": mod_key or str(record.get("id") or archive_id),
            "name": str(record.get("name") or attrs.get("modName") or attrs.get("customFileName") or mod_key or archive_name or "Collection mod"),
            "archiveName": archive_name or None,
            "rawFomod": raw_fomod,
            # Never persist a machine-local staging/install path in the
            # portable package. The FOMOD verifier only uses snapshot.root.
            "sourcePath": None,
        })

    snapshot = VortexStateFile(
        path=root / "state.v2", root=root, kind="live",
        modified_at=datetime.now(timezone.utc), age_seconds=0.0,
    )
    summary = _run_fomod_archive_countercheck(
        state, str(game_id), snapshot, candidates, logger,
        progress_callback=progress_callback,
    )
    # The normalized FOMOD evidence belongs in the Collection package, but
    # absolute archive/module-config paths are local-machine details.
    for record in records:
        if isinstance(record, dict) and isinstance(record.get("fomod"), dict):
            record["fomod"] = _portable_fomod_check_summary(record["fomod"])
    portable_summary = _portable_fomod_check_summary(summary)
    extensions = manifest.setdefault("extensions", {})
    desktop = extensions.setdefault("desktopGui", {})
    desktop["fomodArchiveCheck"] = portable_summary
    logger.info(
        "Collection FOMOD archive verification complete: checked=%d found=%d missing=%d unverified=%d",
        summary.get("checkedModCount", 0), summary.get("archiveConfigFoundCount", 0),
        summary.get("archiveConfigMissingCount", 0), summary.get("archiveUnverifiedCount", 0),
    )
    return summary

def export_vortex_collection_bundle(state: dict[str, Any], collection_id: str, output: str | Path,
                                    logger: logging.Logger, selection: dict[str, bool] | None = None,
                                    *, source_root: str | Path | None = None,
                                    progress_callback: Callable[..., Any] | None = None) -> dict[str, Any]:
    matches = [item for item in list_vortex_collections(state) if item["id"] == collection_id or item["key"] == collection_id]
    if not matches:
        raise CollectionTransferError(f"Vortex collection not found: {collection_id}")
    collection = matches[0]
    manifest = _manifest_for_collection(state, collection, selection, logger)
    chosen = normalize_selection(selection)
    fomod_summary = None
    if chosen.get("fomod_archive_check"):
        fomod_summary = _apply_collection_fomod_archive_check(
            state, str(collection.get("gameId") or ""), source_root,
            manifest, logger, progress_callback=progress_callback,
        )
    output_path = create_bundle(output, manifest, logger=logger, text_format=True)
    checked = inspect_bundle(output_path, logger)
    if checked.get("modCount") != len(manifest["mods"]):
        raise CollectionTransferError("Collection export verification failed: exported mod count differs.")
    return {"output": str(output_path), "collectionId": collection_id,
            "collectionName": collection["name"], "rules": len(collection["rules"]),
            "mods": len(manifest["mods"]), "integrity": checked.get("integrity"),
            "fomodArchiveCheckSummary": fomod_summary}



def _manifest_record_vortex_attributes(record: dict[str, Any]) -> dict[str, Any]:
    """Collect only source metadata that Vortex's ICollection can represent."""
    record = _mapping(record)
    vortex = _mapping(_mapping(record.get("extensions")).get("vortex"))
    attrs = deepcopy(_mapping(vortex.get("modAttributes")))
    download = _mapping(vortex.get("downloadMetadata"))
    info = _mapping(download.get("modInfo"))
    meta = _mapping(info.get("meta"))
    details = _mapping(meta.get("details"))
    archive = _mapping(record.get("archive"))
    identifiers = _mapping(record.get("identifiers"))
    attrs.setdefault("fileName", archive.get("fileName") or meta.get("fileName") or download.get("fileName"))
    attrs.setdefault("fileMD5", archive.get("fileMD5") or record.get("metadata", {}).get("fileMD5")
                      if isinstance(record.get("metadata"), dict) else archive.get("fileMD5"))
    attrs.setdefault("logicalFileName", meta.get("logicalFileName") or meta.get("logicalFilename"))
    attrs.setdefault("version", record.get("version") or meta.get("fileVersion") or meta.get("version"))
    attrs.setdefault("modId", identifiers.get("nexusModId") or details.get("modId"))
    attrs.setdefault("fileId", identifiers.get("nexusFileId") or details.get("fileId"))
    attrs.setdefault("author", record.get("metadata", {}).get("author") if isinstance(record.get("metadata"), dict) else None)
    attrs.setdefault("fileSize", archive.get("sizeBytes") or meta.get("fileSizeBytes"))
    attrs.setdefault("name", record.get("name") or attrs.get("customFileName") or attrs.get("modName"))
    return {key: value for key, value in attrs.items() if value not in (None, "")}


def _native_collection_mod_from_manifest_record(record: dict[str, Any], game_domain: str,
                                                *, optional: bool = False, phase: int = 0) -> dict[str, Any]:
    """Build a Vortex ICollectionMod from an MVTB row without requiring Nexus IDs.

    Vortex's ICollection requires name/version/domainName/source, but the source
    may be manual. Nexus is used only when both numeric modId and fileId exist.
    """
    record = _mapping(record)
    # Do not consume Vortex sidecar fields while exporting an MO2-selected
    # source. The MO2 manifest's own records are authoritative for this path.
    source_meta = _mapping(record.get("source"))
    name = str(record.get("name") or "Unnamed mod").strip()
    version = str(record.get("version") or "1.0.0").strip() or "1.0.0"
    # MO2 export is deliberately self-contained: only MO2 meta.ini / archive
    # metadata and its own preserved sidecars are consulted here. Never borrow
    # data from a separately configured Vortex instance.
    identifiers = _mapping(record.get("identifiers"))
    mod_id = identifiers.get("nexusModId")
    file_id = identifiers.get("nexusFileId")
    has_complete_nexus_identity = (str(mod_id or "").isdigit() and int(mod_id or 0) > 0
                                    and str(file_id or "").isdigit() and int(file_id or 0) > 0)
    declared_source = str(source_meta.get("kind") or "").casefold()
    metadata = _mapping(record.get("metadata"))
    url = source_meta.get("url")
    valid_external_url = isinstance(url, str) and url.strip().startswith(("https://", "http://"))
    if has_complete_nexus_identity and declared_source == "nexus":
        source_type = "nexus"
    elif declared_source in {"direct", "direct-download", "direct_download"} and valid_external_url:
        source_type = "direct"
    elif valid_external_url:
        source_type = "browse"
    else:
        source_type = "manual"
    source: dict[str, Any] = {"type": source_type, "updatePolicy": "exact"}
    if source_type == "nexus":
        source["modId"] = int(mod_id)
        source["fileId"] = int(file_id)
    elif source_type in {"browse", "direct"}:
        source["url"] = url
    else:
        source["instructions"] = "Install this mod manually; no external download source was supplied."
    archive = _mapping(record.get("archive"))
    file_name = str(archive.get("fileName") or "").strip()
    if file_name:
        source["fileExpression"] = _vortex_sanitize_file_expression(file_name) or name
    else:
        source["fileExpression"] = name
    md5 = str(metadata.get("fileMD5") or archive.get("fileMD5") or "").strip().casefold()
    if re.fullmatch(r"[0-9a-f]{32}", md5):
        source["md5"] = md5
    logical = record.get("logicalFileName") or record.get("logicalFilename")
    if logical:
        source["logicalFilename"] = str(logical)
    size = metadata.get("fileSize") or archive.get("sizeBytes")
    try:
        if size not in (None, "") and int(size) >= 0:
            source["fileSize"] = int(size)
    except (TypeError, ValueError, OverflowError):
        pass
    stable_tag = hashlib.sha256(f"{record.get('id')}|{name}|{version}".encode("utf-8", errors="replace")).hexdigest()[:8]
    source.setdefault("tag", stable_tag)
    details = {
        "type": str(record.get("modType") or "mod"),
        "category": (record.get("categories") or [{}])[0].get("name") if isinstance(record.get("categories"), list) and record.get("categories") and isinstance(record.get("categories")[0], dict) else None,
    }
    mod: dict[str, Any] = {
        "name": name, "version": version, "optional": bool(optional),
        "domainName": str(game_domain or "skyrimse"), "source": source,
        "details": {key: value for key, value in details.items() if value not in (None, "")},
        "phase": max(0, min(int(phase or 0), 1_000_000)),
    }
    author = metadata.get("author")
    if author:
        mod["author"] = str(author)
    if isinstance(record.get("fomod"), dict):
        fomod = _mapping(record.get("fomod"))
        selections = fomod.get("selections")
        if isinstance(selections, (dict, list)) and selections:
            mod["choices"] = sanitize_collection_value(selections)
    return sanitize_collection_value(mod)


def _native_collection_member_rule(native_mod: dict[str, Any], game_id: str | None = None,
                                   *, optional: bool | None = None) -> dict[str, Any]:
    """Mirror Vortex collectionModToRule() for required/recommended membership."""
    native_mod = _mapping(native_mod)
    source = _mapping(native_mod.get("source"))
    source_type = str(source.get("type") or "manual").casefold()
    if source_type not in {"browse", "manual", "direct", "nexus", "bundle"}:
        source_type = "manual"
    name = str(native_mod.get("name") or "Unnamed mod")
    version = _vortex_coerce_to_semver(native_mod.get("version"))
    update_policy = str(source.get("updatePolicy") or "").casefold()
    exact = update_policy == "exact" or source_type == "bundle" or bool(source.get("md5"))
    if update_policy == "latest":
        version_match = "*"
    elif version:
        version_match = version if exact else f">={version}+prefer"
    else:
        version_match = "*"
    reference: dict[str, Any] = {"description": name}
    if game_id not in (None, "") and str(game_id).isdigit():
        reference["gameId"] = int(game_id)
    md5 = str(source.get("md5") or "").strip().casefold()
    if source_type != "bundle" and re.fullmatch(r"[0-9a-f]{32}", md5):
        reference["fileMD5"] = md5
    size = source.get("fileSize")
    try:
        if size not in (None, "") and int(size) >= 0:
            reference["fileSize"] = int(size)
    except (TypeError, ValueError, OverflowError):
        pass
    if version_match:
        reference["versionMatch"] = version_match
    logical = source.get("logicalFilename") or source.get("logicalFileName")
    expression = source.get("fileExpression")
    if expression in (None, "") and logical is None:
        expression = name
    if expression not in (None, "") and (exact or logical is None):
        reference["fileExpression"] = str(expression)
    if logical:
        reference["logicalFileName"] = str(logical)
    tag = source.get("tag") or hashlib.sha256(f"{name}|{native_mod.get('version')}|{source_type}".encode()).hexdigest()[:8]
    reference["tag"] = str(tag)
    if source_type == "nexus":
        mod_id, file_id = source.get("modId"), source.get("fileId")
        if str(mod_id or "").isdigit() and int(mod_id or 0) > 0 and str(file_id or "").isdigit() and int(file_id or 0) > 0:
            reference["repo"] = {"repository": "nexus", "gameId": str(native_mod.get("domainName") or ""),
                                 "modId": str(mod_id), "fileId": str(file_id), "campaign": "collection"}
        else:
            source_type = "manual"
    result: dict[str, Any] = {
        "type": "recommends" if (native_mod.get("optional") if optional is None else optional) else "requires",
        "reference": reference,
    }
    if source_type in {"browse", "manual", "direct"}:
        result["downloadHint"] = {
            "url": source.get("url"),
            "instructions": source.get("instructions") or "Download and install this mod manually.",
            "mode": source_type,
        }
    extra = {
        "name": name, "version": str(native_mod.get("version") or "1.0.0"),
        "author": native_mod.get("author"), "type": _mapping(native_mod.get("details")).get("type"),
        "category": _mapping(native_mod.get("details")).get("category"),
        "url": source.get("url"), "instructions": source.get("instructions"),
        "phase": native_mod.get("phase", 0),
    }
    result["extra"] = {key: sanitize_collection_value(value) for key, value in extra.items() if value not in (None, "")}
    phase = int(native_mod.get("phase") or 0)
    if phase > 0:
        result["phase"] = phase
    return sanitize_collection_value(result)


def _native_mod_reference_from_manifest_record(record: dict[str, Any]) -> dict[str, Any]:
    attrs = _manifest_record_vortex_attributes(record)
    return _vortex_make_mod_reference(attrs)


def _native_mod_rules_from_mo2_records(records: list[dict[str, Any]],
                                       active_refs: set[str], logger: logging.Logger) -> list[dict[str, Any]]:
    """Convert preserved MO2 companion Vortex rules into portable ICollection rules."""
    by_id = {str(item.get("id")): item for item in records if isinstance(item, dict) and item.get("id")}
    result: list[dict[str, Any]] = []
    for owner in records:
        if not isinstance(owner, dict) or str(owner.get("id") or "") not in active_refs:
            continue
        owner_ref = _native_mod_reference_from_manifest_record(owner)
        vortex = _mapping(_mapping(owner.get("extensions")).get("vortex"))
        raw_rules = vortex.get("modRules") if isinstance(vortex.get("modRules"), list) else []
        for raw in raw_rules:
            if not isinstance(raw, dict):
                continue
            payload = raw.get("rule") if isinstance(raw.get("rule"), dict) else raw
            rule_type = str(payload.get("type") or raw.get("type") or "").casefold()
            if rule_type not in {"before", "after", "conflicts", "provides"}:
                continue
            reference = payload.get("reference")
            reference = _mapping(reference) if isinstance(reference, dict) else {"id": str(reference)} if reference not in (None, "") else {}
            portable = {key: deepcopy(reference[key]) for key in ("fileExpression", "fileMD5", "versionMatch", "logicalFileName", "tag") if reference.get(key) not in (None, "")}
            descriptor = _mapping(reference.get("mvtbTargetDescriptor"))
            if not portable and descriptor:
                portable = _native_mod_reference_from_manifest_record(descriptor)
            if not portable:
                target_id = str(reference.get("id") or reference.get("idHint") or "")
                target_record = by_id.get(target_id)
                if target_record is not None:
                    portable = _native_mod_reference_from_manifest_record(target_record)
            if not owner_ref or not portable:
                logger.info("MO2 Collection preserved Vortex rule omitted because its source or target has no portable file identity: owner=%s type=%s", owner.get("name"), rule_type)
                continue
            rule = {"type": rule_type, "source": deepcopy(owner_ref), "reference": portable}
            if rule not in result:
                result.append(rule)
    return result

def export_mo2_profile_as_collection_bundle(instance: str | Path, profile_name: str,
                                              game_domain: str, output: str | Path,
                                              logger: logging.Logger, *,
                                              downloads_dir: str | Path | None = None,
                                              loot_userlist: str | Path | None = None,
                                              selection: dict[str, bool] | None = None,
                                              progress_callback: Callable[[int, int, str, str], None] | None = None) -> dict[str, Any]:
    """Export an MO2 profile as a portable Collection package.

    The MO2 profile remains a normal, fully portable MVTB profile internally;
    the Collection extension identifies that it can also be imported into
    Vortex as a local user-generated Collection.
    """
    from .transfer import export_mo2_bundle

    output_path = Path(output).expanduser().resolve()
    with tempfile.TemporaryDirectory(prefix="mvtb-mo2-collection-export-") as temp_dir:
        source_bundle = Path(temp_dir) / "source-profile.mvtb"
        export_mo2_bundle(
            instance, profile_name, game_domain, source_bundle, logger,
            downloads_dir=downloads_dir, loot_userlist=loot_userlist,
            selection=selection,
            progress_callback=progress_callback,
        )
        manifest, extra_files = read_bundle_contents(source_bundle)

        profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
        profile = profiles[0] if profiles and isinstance(profiles[0], dict) else {}
        profile_entries = profile.get("mods") if isinstance(profile.get("mods"), list) else []
        records_by_id = {str(item.get("id")): item for item in manifest.get("mods", [])
                         if isinstance(item, dict) and item.get("id")}
        domain = _game_domain(game_domain)
        native_mods: list[dict[str, Any]] = []
        native_mod_map: list[dict[str, Any]] = []
        membership_rules: list[dict[str, Any]] = []
        active_refs: set[str] = set()
        for entry in sorted(profile_entries, key=lambda item: int(item.get("priority", 0) or 0)):
            if not isinstance(entry, dict) or entry.get("enabled") is False:
                continue
            mod_ref = str(entry.get("modRef") or "")
            record = records_by_id.get(mod_ref)
            if not record:
                continue
            native_mod = _native_collection_mod_from_manifest_record(record, domain, optional=False, phase=0)
            native_index = len(native_mods)
            native_mods.append(native_mod)
            native_mod_map.append({"nativeIndex": native_index, "modRef": mod_ref})
            membership_rules.append(_native_collection_member_rule(native_mod))
            active_refs.add(mod_ref)
        native_mod_rules = _native_mod_rules_from_mo2_records(
            [records_by_id[key] for key in active_refs if key in records_by_id], active_refs, logger,
        )
        native_info = {
            "author": "Anonymous", "authorUrl": "", "name": str(profile_name),
            "description": f"MO2 profile '{profile_name}' exported as a portable Vortex Collection.",
            "installInstructions": "", "domainName": domain,
        }
        native_collection = {"info": native_info, "mods": native_mods, "modRules": native_mod_rules}
        collection_info = {
            "origin": "mo2-profile",
            "name": str(profile_name),
            "version": "0",
            "author": "Anonymous",
            "uploader": "Anonymous",
            "rules": membership_rules,
            "ruleMap": [{"ruleIndex": index, "modRef": item["modRef"]}
                        for index, item in enumerate(native_mod_map)],
            "nativeModMap": native_mod_map,
            "nativeCollection": sanitize_collection_value(native_collection),
            "nativeModRules": sanitize_collection_value(native_mod_rules),
            "installMode": {},
            "privacy": {"localPathsRemoved": True, "personalIdentityFieldsRemoved": True},
        }
        manifest.setdefault("extensions", {})["vortexCollection"] = deepcopy(collection_info)
        profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
        if profiles and isinstance(profiles[0], dict):
            profiles[0].setdefault("extensions", {})["vortexCollection"] = deepcopy(collection_info)
        result_path = create_bundle(output_path, manifest, extra_files=extra_files, logger=logger, text_format=True)
        checked = inspect_bundle(result_path, logger)

    logger.info("MO2 profile exported as re-importable Vortex Collection package: profile=%s mods=%d",
                profile_name, checked.get("modCount", 0))
    return {"output": str(result_path), "collectionName": str(profile_name),
            "mods": checked.get("modCount", 0), "integrity": checked.get("integrity")}


def export_vortex_profile_as_collection_bundle(state: dict[str, Any], game_id: str,
                                               profile_id: str, output: str | Path,
                                               logger: logging.Logger,
                                               selection: dict[str, bool] | None = None,
                                               *, source_root: str | Path | None = None,
                                               progress_callback: Callable[..., Any] | None = None,
                                               export_format: str = "collection") -> dict[str, Any]:
    from .vortex_direct import _find_game_profiles
    profiles = _find_game_profiles(state, game_id)
    profile = _mapping(profiles.get(profile_id))
    if not profile:
        raise CollectionTransferError(f"Vortex profile '{profile_id}' was not found for game '{game_id}'.")
    mod_state = _mapping(profile.get("modState"))
    game_mods = _mapping(_mapping(_mapping(state.get("persistent")).get("mods")).get(game_id))
    rules: list[dict[str, Any]] = []
    missing_profile_records: list[str] = []
    profile_members_without_downloads: list[str] = []
    linked_download_members = 0
    for mod_key, status_raw in mod_state.items():
        status = _mapping(status_raw)
        if status.get("enabled") is not True:
            continue
        mod_record = _mapping(game_mods.get(mod_key))
        if not mod_record:
            missing_profile_records.append(str(mod_key))
            continue
        if str(mod_record.get("type") or "").casefold() == "collection":
            continue
        archive_id, download = _download_for_mod(state, mod_record)
        attrs = _mapping(mod_record.get("attributes"))
        display_name = str(
            attrs.get("customFileName") or attrs.get("modName") or attrs.get("name")
            or mod_record.get("name") or mod_key
        ).strip()
        filename = _download_filename(download) or str(attrs.get("fileName") or "")
        if archive_id and download:
            linked_download_members += 1
        else:
            # Installed Vortex mods can outlive their download database rows
            # (manual installs, imported mods, purged archives, or migrated
            # profiles). Keep these profile members as native manual/browse
            # entries instead of aborting or silently omitting them. The real
            # installed mod record remains the source of their metadata.
            profile_members_without_downloads.append(display_name)
        reference: dict[str, Any] = {
            "mvtbSourceModKey": str(mod_key),
            "idHint": display_name,
        }
        if archive_id:
            reference["archiveId"] = str(archive_id)
        if filename:
            reference["fileName"] = Path(str(filename).replace("\\", "/")).name
        if attrs.get("version") not in (None, ""):
            reference["version"] = str(attrs.get("version"))
        rules.append({"type": "requires", "reference": reference})
    logger.info(
        "Vortex profile download source lookup (Profile Transfer method): enabled_mods=%d linked_download_records=%d without_linked_download_records=%d",
        linked_download_members + len(profile_members_without_downloads),
        linked_download_members,
        len(profile_members_without_downloads),
    )
    if missing_profile_records:
        raise CollectionTransferError(
            f"The selected Vortex profile references {len(missing_profile_records)} enabled mod(s) whose Vortex mod records are missing. "
            "Those entries cannot be exported reliably. First entries: "
            + "; ".join(missing_profile_records[:12])
        )
    normalized_export_format = str(export_format or "collection").strip().casefold()
    if normalized_export_format not in {"collection", "profile_data"}:
        normalized_export_format = "collection"
    if profile_members_without_downloads:
        logger.info(
            "Vortex profile contains %d enabled mod(s) without a linked local downloads.files record; "
            "their source metadata is evaluated independently and these entries are not treated as source errors.",
            len(profile_members_without_downloads),
        )
    logger.info(
        "Vortex profile export source audit: format=%s enabled_mods=%d linked_download_records=%d entries_without_linked_download_records=%d",
        normalized_export_format,
        linked_download_members + len(profile_members_without_downloads),
        linked_download_members, len(profile_members_without_downloads),
    )
    synthetic_id = f"vortex_profile_{_safe_id(profile_id)}"
    collection = {"id": synthetic_id, "key": synthetic_id, "gameId": game_id,
                  "name": str(profile.get("name") or profile_id),
                  "attributes": {"name": str(profile.get("name") or profile_id), "version": "0",
                                 "author": "Mod Manager Toolkit", "source": "user-generated",
                                 "editable": True, "uploader": "", "recommendNewProfile": False,
                                 "collection": {"installMode": {}}}, "rules": rules}
    if not rules:
        raise CollectionTransferError("The selected Vortex profile has no enabled, exportable mod entries.")
    state_for_build = state
    chosen = normalize_selection(selection)
    result = _manifest_for_collection(state_for_build, collection, chosen, logger,
                                      profile_override={"id": profile_id, "name": collection["name"]})
    fomod_summary = None
    if chosen.get("fomod_archive_check"):
        fomod_summary = _apply_collection_fomod_archive_check(
            state, str(game_id), source_root, result, logger,
            progress_callback=progress_callback,
        )
    extra_files: dict[str, bytes] = {}
    if source_root is not None:
        from .profile_data import (
            capture_vortex_profile_payload, detect_loot_userlist,
            vortex_profile_userlist_path, vortex_userlist_path,
        )
        root = resolve_vortex_user_data_folder(Path(source_root).expanduser())
        game_record = _mapping(_mapping(_mapping(state.get("persistent")).get("games")).get(game_id))
        game_name = str(game_record.get("name") or game_record.get("shortName") or game_id)
        features = _mapping(profile.get("features"))
        profile_data, profile_files = capture_vortex_profile_payload(
            root, game_id, game_name, profile_id, features, chosen, logger, state=state,
        )
        result_profile = result.get("profiles", [{}])[0]
        result_profile.setdefault("extensions", {}).setdefault("transferBridge", {})["profileData"] = profile_data
        extra_files.update(profile_files)

        if chosen.get("loot_userlist", True):
            local_rules = bool(features.get("local_loot_rules"))
            loot_path = (
                vortex_profile_userlist_path(root, game_id, profile_id)
                if local_rules else vortex_userlist_path(root, game_id)
            )
            if not loot_path.is_file() and not local_rules:
                loot_path = detect_loot_userlist(game_id, game_name)
            if loot_path and loot_path.is_file() and not loot_path.is_symlink():
                payload = loot_path.read_bytes()
                member = "loot/userlist.yaml"
                extra_files[member] = payload
                result.setdefault("extensions", {})["loot"] = {
                    "userlistMember": member,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "sourceScope": "profile" if local_rules else "game",
                }
                logger.info("Captured selected Vortex profile LOOT rules: scope=%s path=%s bytes=%d",
                            "profile" if local_rules else "game", loot_path, len(payload))
            else:
                logger.warning("LOOT rules were selected for the Vortex profile export, but no userlist.yaml was found.")
    else:
        logger.warning("Vortex profile export has no source user-data root; profile-specific saves, INIs and plugin files were not captured.")
    create_bundle(output, result, extra_files=extra_files, logger=logger, text_format=True)
    checked = inspect_bundle(output, logger)
    return {"output": str(output), "collectionId": synthetic_id,
            "collectionName": collection["name"], "rules": len(rules),
            "mods": len(result["mods"]), "integrity": checked.get("integrity"),
            "fomodArchiveCheckSummary": fomod_summary}


def _extract_profile_members(manifest: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    mods = {str(item.get("id")): item for item in manifest.get("mods", []) if isinstance(item, dict) and item.get("id")}
    profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
    profile = next((item for item in profiles if isinstance(item, dict)), None)
    if profile is None:
        raise CollectionTransferError("Profile Data package contains no profile record.")
    entries = profile.get("mods") if isinstance(profile.get("mods"), list) else []
    selected = [
        entry for entry in entries
        if isinstance(entry, dict) and (
            entry.get("enabled") is not False
            or isinstance(entry.get("collectionRuleIndex"), int)
            or str(entry.get("collectionRuleType") or "").casefold() in {"requires", "recommends", "recommend", "recommended"}
        )
    ]
    if not selected:
        selected = [{"modRef": key, "enabled": True, "priority": i * 10} for i, key in enumerate(mods, 1)]
    return selected, mods


def _find_target_download_id(record: dict[str, Any], manifest: dict[str, Any],
                             target_downloads: dict[str, Any], *,
                             use_reference_identifiers: bool = False) -> tuple[str | None, dict[str, Any]]:
    extensions = _mapping(record.get("extensions")); vortex_ext = _mapping(extensions.get("vortex"))
    collection_ref = _mapping(vortex_ext.get("collectionReference"))
    identifiers = _mapping(record.get("identifiers"))
    archive = _mapping(record.get("archive"))
    download_metadata = _mapping(vortex_ext.get("downloadMetadata"))
    source_download = _mapping(download_metadata.get("modInfo"))
    source_meta = _mapping(source_download.get("meta"))
    # Never treat collectionReference.id as a filename: it is often a Vortex
    # local mod-record ID. Use only actual archive metadata for filename matching.
    raw_expected_name = archive.get("fileName") or source_meta.get("fileName")
    expected_name = Path(str(raw_expected_name or "").replace("\\", "/")).name.casefold()
    ref_repo = _mapping(collection_ref.get("repo")) if use_reference_identifiers else {}
    want_mod = str(identifiers.get("nexusModId") or ref_repo.get("modId") or "")
    want_file = str(identifiers.get("nexusFileId") or ref_repo.get("fileId") or "")
    want_repository = str(ref_repo.get("repository") or "")
    wanted_tag = str(collection_ref.get("tag") or "")
    version_match = str(collection_ref.get("versionMatch") or "")
    # Vortex deliberately treats "*" and the +prefer suffix as unrestricted
    # version references. For those rules, repository + mod ID are enough;
    # a different fileId/name may be a valid version of the same mod.
    unrestricted_repo_version = bool(ref_repo and want_mod and (
        version_match == "*" or version_match.endswith("+prefer")
    ))

    def has_reference_tag(download: dict[str, Any]) -> bool:
        info = _mapping(download.get("modInfo"))
        raw_tags = info.get("referenceTags")
        tags = set(str(item) for item in raw_tags if item not in (None, "")) if isinstance(raw_tags, list) else set()
        if info.get("referenceTag") not in (None, ""):
            tags.add(str(info.get("referenceTag")))
        return bool(wanted_tag and wanted_tag in tags)

    def compatible(download: dict[str, Any]) -> bool:
        info = _mapping(download.get("modInfo")); meta = _mapping(info.get("meta")); details = _mapping(meta.get("details"))
        # Vortex treats a matching collection reference tag as definitive.
        # This is important for shared archives whose same bytes satisfy more
        # than one collection member under different rule tags.
        if has_reference_tag(download):
            return True
        raw_actual_tags = info.get("referenceTags")
        actual_tags = set(str(item) for item in raw_actual_tags if item not in (None, "")) if isinstance(raw_actual_tags, list) else set()
        if info.get("referenceTag") not in (None, ""):
            actual_tags.add(str(info.get("referenceTag")))
        has_strict_marker = bool(expected_name or want_mod or want_file or want_repository
                                 or collection_ref.get("fileMD5") or collection_ref.get("logicalFileName"))
        if wanted_tag and actual_tags and wanted_tag not in actual_tags and not has_strict_marker:
            return False
        actual_name = str(meta.get("fileName") or download.get("localPath") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
        actual_source = str(info.get("source") or "")
        actual_mod = str(details.get("modId") or _mapping(_mapping(info.get("nexus")).get("ids")).get("modId") or "")
        actual_file = str(details.get("fileId") or _mapping(_mapping(info.get("nexus")).get("ids")).get("fileId") or "")
        if ref_repo:
            if want_repository and actual_source != want_repository:
                return False
            if want_mod and actual_mod != want_mod:
                return False
            if want_file and not unrestricted_repo_version and actual_file != want_file:
                return False
        elif expected_name and actual_name and expected_name != actual_name:
            return False
        if want_mod and actual_mod and want_mod != actual_mod:
            return False
        if want_file and actual_file and want_file != actual_file and not unrestricted_repo_version:
            return False
        if (want_mod or want_file) and (actual_mod or actual_file):
            if want_mod and actual_mod != want_mod:
                return False
            if want_file and actual_file != want_file and not unrestricted_repo_version:
                return False
        return bool(expected_name and actual_name == expected_name) or bool(
            (want_mod and actual_mod == want_mod and (unrestricted_repo_version or not want_file or actual_file == want_file))
            or (want_file and actual_file == want_file and not want_mod)
        )

    # An archiveId from another Vortex installation is only a hint. Verify its
    # archive identity before reusing it; random short IDs can collide.
    for candidate in (record.get("archiveId"), vortex_ext.get("archiveId"), collection_ref.get("archiveId")):
        if candidate is not None and str(candidate) in target_downloads:
            download = _mapping(target_downloads[str(candidate)])
            if compatible(download):
                return str(candidate), download

    tag_matches: list[tuple[str, dict[str, Any]]] = []
    exact_id_matches: list[tuple[str, dict[str, Any]]] = []
    name_matches: list[tuple[str, dict[str, Any]]] = []
    for key, raw in target_downloads.items():
        download = _mapping(raw); info = _mapping(download.get("modInfo")); meta = _mapping(info.get("meta")); details = _mapping(meta.get("details"))
        if has_reference_tag(download):
            tag_matches.append((str(key), download))
        actual_mod = str(details.get("modId") or _mapping(_mapping(info.get("nexus")).get("ids")).get("modId") or "")
        actual_file = str(details.get("fileId") or _mapping(_mapping(info.get("nexus")).get("ids")).get("fileId") or "")
        id_match = bool(
            (want_mod and actual_mod == want_mod and (unrestricted_repo_version or not want_file or actual_file == want_file))
            or (want_file and actual_file == want_file and not want_mod)
        )
        if id_match and compatible(download):
            exact_id_matches.append((str(key), download))
        actual_name = str(meta.get("fileName") or download.get("localPath") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
        if expected_name and actual_name == expected_name and compatible(download):
            name_matches.append((str(key), download))
    if tag_matches:
        # Match Vortex's tag index: first viable tagged download wins, with a
        # failed download yielding to a non-failed retry of the same tag.
        healthy_tag_matches = [item for item in tag_matches
                               if str(_mapping(item[1]).get("state") or "").casefold() != "failed"]
        return (healthy_tag_matches or tag_matches)[0]
    matches = exact_id_matches or name_matches
    if len(matches) == 1:
        return matches[0]
    return None, {}



def _vortex_reference_for_download(download: dict[str, Any], archive_id: str,
                                   game_id: str, hint: str,
                                   original_reference: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build Vortex's canonical download reference, retaining source rule hints.

    Current Vortex resolves references through archiveId/repo/file identity,
    MD5, gameId and logical filename. A filename must never be fabricated as
    the reference's `id` because that field is a Vortex mod-record identity.
    """
    reference = deepcopy(_mapping(original_reference))
    # These fields identify a local mod/download in the source installation.
    # Reusing them after mapping to a different target archive can make Vortex
    # reject an otherwise valid target reference. Build them only from the
    # actual destination download below. Keep portable rule hints (tag,
    # versionMatch, fileExpression, custom extension fields) intact.
    for field in ("id", "repo", "fileMD5", "gameId", "logicalFileName"):
        reference.pop(field, None)
    reference["archiveId"] = str(archive_id)
    info = _mapping(download.get("modInfo"))
    meta = _mapping(info.get("meta"))
    details = _mapping(meta.get("details"))
    raw_source = info.get("source")
    source = _mapping(raw_source)
    nexus_ids = _mapping(_mapping(info.get("nexus")).get("ids"))
    # In Vortex IDownload, modInfo.source is the repository name (for example
    # "nexus"), not a nested object. Accept an object too for forward/backward
    # compatibility with diagnostic snapshots that normalize it differently.
    repository = raw_source if isinstance(raw_source, str) else (source.get("repository") or source.get("repo"))
    mod_id = source.get("modId") or details.get("modId") or nexus_ids.get("modId")
    file_id = source.get("fileId") or details.get("fileId") or nexus_ids.get("fileId")
    repo: dict[str, Any] = {}
    if repository:
        repo["repository"] = repository
    if mod_id not in (None, ""):
        repo["modId"] = str(mod_id)
    if file_id not in (None, ""):
        repo["fileId"] = str(file_id)
    if repo:
        reference["repo"] = repo
    file_md5 = download.get("fileMD5") or download.get("fileMd5")
    if file_md5:
        reference["fileMD5"] = file_md5
    raw_game = download.get("game")
    if isinstance(raw_game, list) and raw_game:
        reference["gameId"] = raw_game[0]
    elif isinstance(raw_game, str) and raw_game:
        reference["gameId"] = raw_game
    else:
        reference.setdefault("gameId", game_id)
    logical_name = meta.get("logicalFileName") or download.get("localPath")
    if logical_name:
        # Mirror Vortex downloadToModRef: logicalFileName is not reduced to a
        # basename, and localPath is the fallback when no logical name exists.
        reference["logicalFileName"] = str(logical_name)
    reference.setdefault("idHint", hint)
    # These are transfer-only source-resolution hints. They must never be
    # written into Vortex's native ICollection modRules references.
    reference.pop("mvtbTargetDescriptor", None)
    reference.pop("mvtbTargetProfileMember", None)
    return reference


def _portable_vortex_reference_for_download(
    download: dict[str, Any], archive_id: str, game_id: str, hint: str,
    original_reference: dict[str, Any] | None = None, *,
    version_hint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a portable Vortex makeModReference() from a mapped download.

    Existing portable ICollection references are copied exactly as Vortex's
    makeTransferrable() does. ID-only references are rebuilt from the mapped
    download's mod attributes and contain only Vortex's native portable fields.
    """
    del archive_id, game_id
    original = _mapping(original_reference)
    if _has_vortex_portable_reference_identity(original):
        result = {
            key: deepcopy(value) for key, value in original.items()
            if key not in {"mvtbTargetDescriptor", "mvtbTargetProfileMember", "mvtbSourceDescriptor"}
        }
    else:
        info = _mapping(download.get("modInfo"))
        meta = _mapping(info.get("meta"))
        details = _mapping(meta.get("details"))
        file_name = meta.get("fileName") or _download_filename(download)
        file_md5 = meta.get("fileMD5") or download.get("fileMD5") or download.get("fileMd5")
        logical_name = meta.get("logicalFileName") or meta.get("logicalFilename")
        version = (meta.get("fileVersion") or meta.get("version") or details.get("fileVersion")
                   or details.get("version"))
        name = meta.get("name") or meta.get("modName") or meta.get("customFileName") or hint
        result = _vortex_make_mod_reference({
            "fileName": file_name,
            "fileMD5": file_md5,
            "logicalFileName": logical_name,
            "version": version,
            "name": name,
        })
    for key, value in _mapping(version_hint).items():
        if key == "versionMatch" and value not in (None, ""):
            result[key] = value
    return sanitize_collection_value(result)


def _find_profile_location(persistent_profiles: dict[str, Any], profile_id: str, game_id: str) -> tuple[str, ...] | None:
    if profile_id in persistent_profiles and isinstance(persistent_profiles[profile_id], dict):
        return (profile_id,)
    game_bucket = persistent_profiles.get(game_id)
    if isinstance(game_bucket, dict) and profile_id in game_bucket:
        return (game_id, profile_id)
    for root_key, raw in persistent_profiles.items():
        if isinstance(raw, dict) and raw.get("id") == profile_id:
            return (str(root_key),)
    return None


def _collection_staging_target(staging_root: Path, collection_id: str) -> Path:
    """Resolve a generated Collection's placeholder directory without path traversal."""
    relative = str(collection_id or "").replace("\\", "/")
    if (not relative.startswith("vortex_collection_") or "/" in relative
            or relative in {".", ".."} or ":" in relative):
        raise CollectionTransferError(f"Unsafe Vortex Collection staging folder name: {collection_id!r}")
    root = staging_root.expanduser().resolve()
    target = root / relative
    try:
        target.resolve(strict=False).relative_to(root)
    except (OSError, ValueError) as exc:
        raise CollectionTransferError(
            f"Vortex Collection staging path escapes the configured staging folder: {target}"
        ) from exc
    return target


def create_vortex_collection_from_bundle(bundle_path: str | Path, user_data: str | Path,
                                         game_id: str, profile_id: str, collection_name: str,
                                         logger: logging.Logger, *, require_local_archives: bool = False,
                                         selection: dict[str, bool] | None = None,
                                         downloads_directory: str | Path | None = None,
                                         matching_rows: list[list[str]] | None = None,
                                         db_factory: Callable[..., Any] | None = None,
                                         create_backup: bool = True,
                                         progress_callback: Callable[[int, int, str, str], None] | None = None,
                                         mod_files_root: str | Path | None = None,
                                         mod_files_index: list[dict[str, Any]] | None = None,
                                         rollback_backup_path: str | Path | None = None,
                                         cancel_check: Callable[[], None] | None = None,
                                         overwrite_existing_collection: bool = False,
                                         pre_resolved_mod_ids: dict[str, str] | None = None) -> dict[str, Any]:
    """Create a local user-generated Collection in Vortex and attach it to a profile.

    Collection members are resolved through the same ModMatchingContext and configured
    OR/AND rows as Profile Transfer. Installed target mods are linked by their actual
    persistent.mods key (even when they have no Nexus/archive identity). When no installed
    target exists, an attached mod-file sidecar is represented using Vortex's native
    `bundle` source and bundled/<fileExpression> staging layout; otherwise the member
    remains a portable browse/manual/Nexus source.
    """
    def report_progress(current: int, total: int, label: str, unit: str) -> None:
        if progress_callback is not None:
            try:
                progress_callback(current, total, label, unit)
            except OperationCancelled:
                raise
            except Exception:
                logger.debug("Collection progress callback failed", exc_info=True)

    report_progress(0, 4, "Inspecting and matching Collection rules", "phase")
    from .vortex_direct import (
        ensure_mod_managers_closed, _find_game_profiles, _resolve_vortex_game_id, _resolve_staging_folder,
    )
    from .backup_manager import create_manager_backup, default_backup_directory, restore_manager_backup
    from .vortex_direct import _new_vortex_profile_id
    from datetime import datetime as dt
    bundle_path = Path(bundle_path).expanduser().resolve()
    inspection = inspect_bundle(bundle_path, logger)
    with tempfile.TemporaryDirectory(prefix="mvtb-collection-import-") as temp:
        import zipfile
        manifest, _bundle_extras = read_bundle_contents(bundle_path)
    root = resolve_vortex_user_data_folder(user_data)
    ensure_mod_managers_closed(manager_names=("Vortex",))
    state = load_vortex_leveldb_state(root, logger, db_factory=db_factory)
    target_game = _resolve_vortex_game_id(state, game_id, str(_mapping(manifest.get("game")).get("domain") or ""))
    profiles = _find_game_profiles(state, target_game)
    if profile_id not in profiles:
        raise CollectionTransferError(f"Target Vortex profile '{profile_id}' does not exist for game '{target_game}'.")
    name = str(collection_name or "").strip()
    if not name:
        name = str(_mapping(manifest.get("source")).get("profileName") or _mapping(manifest.get("package")).get("name") or "Imported Collection")
    existing_named_collection = find_vortex_collection_by_name(state, target_game, name)
    existing_collection_id = existing_named_collection[0] if existing_named_collection else None
    if existing_collection_id and not overwrite_existing_collection:
        raise FileExistsError(
            f"A Vortex Collection named '{name}' already exists for {target_game}. "
            "Confirm overwrite before starting the import."
        )
    if existing_collection_id:
        logger.info(
            "Confirmed Collection overwrite target found before import work: game=%s collection=%s key=%s",
            target_game, name, existing_collection_id,
        )

    chosen = normalize_selection(selection)
    if not chosen["profile_membership"]:
        raise CollectionTransferError("Profile Membership must remain selected when creating a Vortex Collection.")
    if not chosen["mod_rules"]:
        raise CollectionTransferError("Collection Rules must remain selected when creating a Vortex Collection.")
    selected_entries, mods_by_id = _extract_profile_members(manifest)
    source_ext_for_collection = _mapping(_mapping(manifest.get("extensions")).get("vortexCollection"))
    profile_ext_for_collection = _mapping(_mapping(_extract_profile(manifest)).get("extensions"))
    profile_collection_for_import = _mapping(profile_ext_for_collection.get("vortexCollection"))
    collection_info = source_ext_for_collection or profile_collection_for_import
    native_collection = _mapping(collection_info.get("nativeCollection"))
    native_collection_mods = native_collection.get("mods") if isinstance(native_collection.get("mods"), list) else []
    native_mod_map_for_import = collection_info.get("nativeModMap") if isinstance(collection_info.get("nativeModMap"), list) else []
    native_mod_by_ref: dict[str, dict[str, Any]] = {}
    for native_map_item in native_mod_map_for_import:
        if not isinstance(native_map_item, dict):
            continue
        try:
            native_index = int(native_map_item.get("nativeIndex"))
        except (TypeError, ValueError, OverflowError):
            continue
        member_ref = str(native_map_item.get("modRef") or "")
        if member_ref and 0 <= native_index < len(native_collection_mods) and isinstance(native_collection_mods[native_index], dict):
            native_mod_by_ref[member_ref] = native_collection_mods[native_index]
    downloads_root = _mapping(_mapping(state.get("persistent")).get("downloads"))
    target_downloads = _mapping(downloads_root.get("files"))
    target_game_mods = _mapping(_mapping(_mapping(state.get("persistent")).get("mods")).get(target_game))
    # Use Profile Transfer's single authoritative matcher, not a second
    # filename/Nexus-ID-only approximation. The collection UI passes the same
    # configured rows; defaults mirror Profile Transfer when called by API/tests.
    matching_context = ModMatchingContext(
        matching_rows or [["name", "version"], ["archive_filename"]], logger,
        game_id=target_game,
    )
    matching_mod_records = {
        str(key): value for key, value in target_game_mods.items()
        if isinstance(value, dict) and str(value.get("type") or "").casefold() != "collection"
    }
    matching_context.add_vortex_targets(
        matching_mod_records, target_downloads, include_unlinked_downloads=True,
    )
    logger.info(
        "Collection -> Vortex Mod Matching catalog indexed using Profile Transfer rules: "
        "installed_mods=%d target_candidates=%d rows=%s",
        sum(1 for value in target_game_mods.values() if isinstance(value, dict)
            and str(value.get("type") or "").casefold() != "collection"),
        matching_context.target_count, matching_context.rows,
    )
    unresolved: list[str] = []
    source_to_target_archive_ids: dict[str, str] = {}
    target_by_mod_ref: dict[str, tuple[str, dict[str, Any], dict[str, Any]]] = {}
    target_installed_mod_key_by_ref: dict[str, str] = {}
    target_installed_mod_record_by_ref: dict[str, dict[str, Any]] = {}
    matching_diagnostics: list[dict[str, Any]] = []
    for entry in sorted(selected_entries, key=lambda item: int(item.get("priority", 0) or 0)):
        mod_ref = str(entry.get("modRef") or "")
        if not mod_ref or mod_ref in target_by_mod_ref:
            continue
        record = mods_by_id.get(mod_ref)
        if not isinstance(record, dict):
            unresolved.append(f"{mod_ref}: missing mod record")
            continue
        record_for_match = deepcopy(record)
        if not chosen["archive"]:
            record_for_match["archive"] = None
            record_for_match.pop("archiveId", None)
            ext = _mapping(record_for_match.get("extensions")); vortex_ext = _mapping(ext.get("vortex"))
            vortex_ext.pop("archiveId", None)
            record_for_match["extensions"] = ext
        if not chosen["identifiers"]:
            record_for_match["identifiers"] = {"nexusModId": None, "nexusFileId": None, "other": {}}
            # Keep the Collection matcher consistent with Profile Transfer's
            # metadata-selection gate: preserved local Vortex keys are part of
            # Identifiers and must not silently remain usable when unchecked.
            extensions = _mapping(record_for_match.get("extensions"))
            vortex_extension = _mapping(extensions.get("vortex"))
            vortex_extension.pop("vortexModKey", None)
            provenance = _mapping(vortex_extension.get("provenance"))
            provenance.pop("vortexModKey", None)
            provenance.pop("sourceModKey", None)
            vortex_extension["provenance"] = provenance
            record_for_match["extensions"] = extensions

        # When the .mods.zip payload was imported through Profile Transfer's
        # ordinary Vortex staging/registration path, this exact source-ref to
        # installed-mod-key table is authoritative. Do not rerun name/archive
        # matching here: link the native Collection to the record we just
        # verified (whether newly created or already installed beforehand).
        if pre_resolved_mod_ids is not None:
            resolved_key = str(pre_resolved_mod_ids.get(mod_ref) or "").strip()
            resolved_record = _mapping(matching_mod_records.get(resolved_key)) if resolved_key else {}
            if not resolved_key or not resolved_record:
                unresolved.append(
                    f"{record.get('name') or mod_ref}: Profile Transfer did not produce a verified installed Vortex mod ID"
                )
                matching_diagnostics.append({
                    "sourceModRef": mod_ref, "sourceName": str(record.get("name") or mod_ref),
                    "outcome": "unresolved_profile_transfer_mod_mapping", "ambiguous": False,
                    "matchingRows": deepcopy(matching_context.rows), "candidateKeys": [],
                    "resolved": False, "reason": "missing_or_unverified_profile_transfer_mod_id",
                })
                report_progress(len(target_by_mod_ref) + len(unresolved), max(len(selected_entries), 1),
                                "Linking transferred Vortex mods", "mods")
                continue
            resolved_attrs = _mapping(resolved_record.get("attributes"))
            raw_archive_id = resolved_record.get("archiveId") or resolved_attrs.get("archiveId")
            archive_id = str(raw_archive_id) if raw_archive_id not in (None, "") else ""
            download = _mapping(target_downloads.get(archive_id)) if archive_id else {}
            if archive_id and not download:
                # A stale/unavailable archive row must not be used as a
                # download link. The installed mod key remains a valid local
                # Collection reference without an archiveId.
                archive_id = ""
            target_installed_mod_key_by_ref[mod_ref] = resolved_key
            target_installed_mod_record_by_ref[mod_ref] = resolved_record
            source_ext_for_mod = _mapping(_mapping(record.get("extensions")).get("vortex"))
            source_reference = _mapping(source_ext_for_mod.get("collectionReference"))
            source_archive_id = str(source_reference.get("archiveId") or source_ext_for_mod.get("archiveId") or "")
            if source_archive_id and archive_id:
                previous = source_to_target_archive_ids.get(source_archive_id)
                if previous is not None and previous != archive_id:
                    unresolved.append(
                        f"{record.get('name') or mod_ref}: source archive {source_archive_id} maps to conflicting target downloads"
                    )
                    continue
                source_to_target_archive_ids[source_archive_id] = archive_id
            target_by_mod_ref[mod_ref] = (archive_id, download, record)
            matching_diagnostics.append({
                "sourceModRef": mod_ref,
                "sourceName": str(record.get("name") or mod_ref),
                "outcome": "resolved_profile_transfer_mod_mapping",
                "ambiguous": False,
                "matchingRows": deepcopy(matching_context.rows),
                "sourceFields": deepcopy(matching_context.last_source_matching_fields),
                "rowDiagnostics": [],
                "candidateKeys": [resolved_key],
                "resolved": True,
                "resolvedTargetKey": resolved_key,
                "resolvedTargetType": "installed_mod",
                "resolvedArchiveId": archive_id or None,
                "resolution": "profile_transfer_imported_or_reused_mod_mapping",
            })
            report_progress(len(target_by_mod_ref), max(len(selected_entries), 1),
                            "Linking transferred Vortex mods", "mods")
            continue

        matched_targets = matching_context.find_candidates_across_rows(
            record_for_match, logger=logger, target_label="Vortex Collection destination",
            allow_automatic_identity=False,
        )
        ambiguous = bool(matching_context.last_ambiguous)
        candidate_values = list(
            matching_context.last_ambiguous_candidates if ambiguous else matched_targets
        )
        match_diagnostic = {
            "sourceModRef": mod_ref,
            "sourceName": str(record.get("name") or mod_ref),
            "outcome": matching_context.last_outcome,
            "ambiguous": ambiguous,
            "matchingRows": deepcopy(matching_context.rows),
            "sourceFields": deepcopy(matching_context.last_source_matching_fields),
            "rowDiagnostics": deepcopy(matching_context.last_row_diagnostics),
            "candidateKeys": [str(key) for key, _value in candidate_values],
        }
        if candidate_values and not ambiguous:
            candidate_key, candidate_payload = candidate_values[0]
            candidate_payload = _mapping(candidate_payload)
            is_download_only = candidate_payload.get("mvtbTargetType") == "download_only"
            candidate_archive_id = (
                candidate_payload.get("mvtbDownloadArchiveId") if is_download_only else
                candidate_payload.get("archiveId") or _mapping(candidate_payload.get("attributes")).get("archiveId")
            )
            installed_target_key = None
            installed_target_record: dict[str, Any] = {}
            if not is_download_only and str(candidate_key) in matching_mod_records:
                installed_target_key = str(candidate_key)
                installed_target_record = _mapping(matching_mod_records.get(installed_target_key))
                target_installed_mod_key_by_ref[mod_ref] = installed_target_key
                target_installed_mod_record_by_ref[mod_ref] = installed_target_record
            if candidate_archive_id not in (None, "") and str(candidate_archive_id) in target_downloads:
                archive_id = str(candidate_archive_id)
                download = _mapping(target_downloads.get(archive_id))
                match_diagnostic.update({
                    "resolved": True,
                    "resolvedTargetKey": str(candidate_key),
                    "resolvedTargetType": "download_only" if is_download_only else "installed_mod",
                    "resolvedArchiveId": archive_id,
                    "resolution": "profile_transfer_mod_matching_context",
                })
            elif installed_target_key:
                # A Vortex mod can be installed without a Nexus identity and
                # without a persistent.downloads.files row (for example a
                # manually installed LoversLab archive). Its local record key
                # is still the authoritative ICollection reference identity.
                archive_id, download = None, {}
                match_diagnostic.update({
                    "resolved": True,
                    "resolvedTargetKey": installed_target_key,
                    "resolvedTargetType": "installed_mod",
                    "resolution": "profile_transfer_installed_mod_record",
                    "localInstalledReference": True,
                })
            else:
                archive_id, download = None, {}
                match_diagnostic.update({
                    "resolved": False,
                    "reason": "matched_target_has_no_existing_download_row",
                    "matchedTargetKey": str(candidate_key),
                    "matchedTargetType": "download_only" if is_download_only else "installed_mod",
                    "matchedArchiveId": candidate_archive_id,
                    "portableCollectionFallback": True,
                })
        elif ambiguous:
            archive_id, download = None, {}
            match_diagnostic.update({"resolved": False, "reason": "ambiguous_configured_matching_rows",
                                     "portableCollectionFallback": True})
        else:
            archive_id, download = None, {}
            match_diagnostic.update({"resolved": False, "reason": "no_configured_matching_row_candidate",
                                     "portableCollectionFallback": True})

        # Native Vortex collection references have semantics beyond the user
        # configurable matcher (notably reference tags and versionMatch='*').
        # Keep Vortex's own resolver as a narrowly scoped fallback for those
        # native references only; it is not used for ordinary MO2/profile rows.
        if not archive_id and _mapping(_mapping(record.get("extensions")).get("vortex")).get("collectionReference"):
            native_archive_id, native_download = _find_target_download_id(
                record_for_match, manifest, target_downloads,
                use_reference_identifiers=chosen["identifiers"],
            )
            if native_archive_id:
                archive_id, download = native_archive_id, native_download
                match_diagnostic.update({
                    "resolved": True,
                    "resolvedTargetType": "native_collection_reference",
                    "resolvedArchiveId": archive_id,
                    "resolution": "vortex_native_collection_reference",
                })

        matching_diagnostics.append(match_diagnostic)
        if archive_id:
            source_ext_for_mod = _mapping(_mapping(record.get("extensions")).get("vortex"))
            source_reference = _mapping(source_ext_for_mod.get("collectionReference"))
            source_archive_id = str(source_reference.get("archiveId") or source_ext_for_mod.get("archiveId") or "")
            if source_archive_id:
                previous = source_to_target_archive_ids.get(source_archive_id)
                if previous is not None and previous != archive_id:
                    unresolved.append(f"{record.get('name') or mod_ref}: source archive {source_archive_id} maps to conflicting target downloads")
                    continue
                source_to_target_archive_ids[source_archive_id] = archive_id
            if require_local_archives:
                local_name = _download_filename(download)
                local_path = Path(str(download.get("localPath") or "")) if download.get("localPath") else None
                candidate_paths: list[Path] = []
                if local_path and local_path.is_absolute():
                    candidate_paths.append(local_path)
                if downloads_directory and local_name:
                    candidate_paths.append(Path(downloads_directory).expanduser() / local_name)
                settings = _mapping(state.get("settings"))
                download_settings = _mapping(settings.get("downloads"))
                configured = download_settings.get("path") or download_settings.get("downloadPath")
                if isinstance(configured, str) and configured.strip() and local_name:
                    candidate_paths.append(Path(os.path.expandvars(configured)).expanduser() / local_name)
                for folder in (root / "downloads", root.parent / "downloads"):
                    if local_name:
                        candidate_paths.append(folder / local_name)
                if not any(path.is_file() for path in candidate_paths):
                    unresolved.append(f"{record.get('name') or mod_ref}: local archive file not found")
                    continue
        else:
            logger.info(
                "Collection member retained as a portable ICollection source because no unambiguous local Vortex download was found: name=%s reason=%s",
                record.get("name") or mod_ref, match_diagnostic.get("reason"),
            )
        # A placeholder row is intentional: it preserves the source descriptor
        # for portable Collection generation and keeps source rule ownership
        # mapped. Empty archive_id/download means no local download was matched.
        target_by_mod_ref[mod_ref] = (str(archive_id) if archive_id else "", download, record)
        report_progress(len(target_by_mod_ref), max(len(selected_entries), 1),
                        "Matching existing Vortex downloads", "downloads")
    # The .mods.zip sidecar is a first-class fallback for native Vortex
    # collections. Each index entry identifies the source manifest row and its
    # verified extracted folder. Validate all paths again before staging.
    sidecar_mod_folders: dict[str, Path] = {}
    sidecar_root = Path(mod_files_root).expanduser().resolve() if mod_files_root else None
    if sidecar_root is not None and isinstance(mod_files_index, list):
        seen_sidecar_refs: set[str] = set()
        seen_sidecar_folders: dict[str, str] = {}
        for item in mod_files_index:
            if not isinstance(item, dict):
                continue
            item_ref = str(item.get("id") or "")
            folder = str(item.get("folder") or "").replace("\\", "/").strip("/")
            if not item_ref or not folder:
                continue
            if item_ref in seen_sidecar_refs:
                raise CollectionTransferError(f"Duplicate mod reference in verified sidecar index: {item_ref}")
            seen_sidecar_refs.add(item_ref)
            from .bundle import _safe_member_name
            safe_folder = _safe_member_name(folder)
            if safe_folder != folder:
                raise CollectionTransferError(f"Unsafe mod folder path in verified sidecar index: {folder!r}")
            folder_identity = safe_folder.casefold()
            previous_ref = seen_sidecar_folders.get(folder_identity)
            if previous_ref and previous_ref != item_ref:
                raise CollectionTransferError(
                    f"The verified sidecar folder '{safe_folder}' is assigned to multiple mod references."
                )
            seen_sidecar_folders[folder_identity] = item_ref
            source_folder = (sidecar_root / Path(*safe_folder.split("/"))).resolve()
            try:
                source_folder.relative_to(sidecar_root)
            except ValueError as exc:
                raise CollectionTransferError(f"Mod folder escapes the verified sidecar root: {folder!r}") from exc
            if source_folder.is_dir() and item_ref in mods_by_id:
                sidecar_mod_folders[item_ref] = source_folder
    if unresolved:
        logger.error(
            "Collection matching preflight failed before any Vortex database write: unresolved=%d matched=%d diagnostics=%s",
            len(unresolved), len(target_by_mod_ref),
            json.dumps(matching_diagnostics, ensure_ascii=False, sort_keys=True),
        )
        raise CollectionTransferError(
            f"Cannot create a complete Vortex Collection: {len(unresolved)} structural/source-file error(s) remain. "
            "A member without a local download is retained as a portable Vortex Collection source; "
            "First unresolved entries: " + "; ".join(unresolved[:12])
        )

    # collection_info/native_collection were normalized before matching so all
    # selected members can be emitted even when no target download exists.
    source_ext = source_ext_for_collection
    profile_ext = profile_ext_for_collection
    new_rules: list[dict[str, Any]] = []
    rule_map_raw = collection_info.get("ruleMap") if isinstance(collection_info.get("ruleMap"), list) else []
    rule_to_mod_ref: dict[int, str] = {}
    for item in rule_map_raw:
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("ruleIndex"))
        except (TypeError, ValueError, OverflowError):
            continue
        if isinstance(item.get("modRef"), str):
            rule_to_mod_ref[index] = item["modRef"]
    raw_collection_rules = collection_info.get("rules") if isinstance(collection_info.get("rules"), list) else []
    is_profile_derived_collection = collection_info.get("origin") == "vortex-profile"
    game_record = _mapping(_mapping(_mapping(state.get("persistent")).get("games")).get(target_game))
    numeric_game_id = game_record.get("id") or game_record.get("gameId")
    if not (str(numeric_game_id or "").isdigit() and int(numeric_game_id or 0) > 0):
        numeric_game_id = None

    def _folder_size_bytes(folder: Path) -> int:
        total = 0
        for current, directory_names, file_names in os.walk(folder, topdown=True, followlinks=False):
            current_path = Path(current)
            directory_names[:] = [name for name in directory_names
                                  if not (current_path / name).is_symlink()
                                  and not getattr(current_path / name, "is_junction", lambda: False)()]
            for filename in file_names:
                candidate = current_path / filename
                if candidate.is_file() and not candidate.is_symlink() and not getattr(candidate, "is_junction", lambda: False)():
                    total += candidate.stat().st_size
        return total

    native_collection_mods_by_ref: dict[str, dict[str, Any]] = {}
    bundle_folder_names_by_ref: dict[str, str] = {}
    selected_entry_by_ref = {
        str(item.get("modRef") or ""): item for item in selected_entries
        if isinstance(item, dict) and item.get("modRef")
    }
    for member_ref, record in mods_by_id.items():
        if member_ref not in target_by_mod_ref:
            continue
        member_entry = selected_entry_by_ref.get(member_ref, {})
        member_kind = str(member_entry.get("collectionRuleType") or "requires").casefold()
        member_optional = member_kind in {"recommends", "recommend", "recommended"}
        member_phase = member_entry.get("collectionRulePhase", member_entry.get("installPhase", 0))
        try:
            member_phase = max(0, min(int(member_phase or 0), 1_000_000))
        except (TypeError, ValueError, OverflowError):
            member_phase = 0
        native_mod = deepcopy(native_mod_by_ref.get(member_ref) or _native_collection_mod_from_manifest_record(
            record, str(_mapping(manifest.get("game")).get("domain") or target_game),
            optional=member_optional, phase=member_phase,
        ))
        if member_optional:
            native_mod["optional"] = True
        if member_phase:
            native_mod["phase"] = member_phase
        # Existing installed Vortex records take precedence over a sidecar:
        # linking their actual local key is how Vortex recognizes an already
        # installed external mod instead of displaying it as "not installed".
        if member_ref not in target_installed_mod_key_by_ref and member_ref in sidecar_mod_folders:
            safe_label = _vortex_sanitize_file_expression(native_mod.get("name")) or "Bundled Mod"
            safe_label = re.sub(r"[^A-Za-z0-9._ -]+", "_", safe_label).strip(" ._") or "Bundled Mod"
            tag = hashlib.sha256(f"{member_ref}|{native_mod.get('name')}|{native_mod.get('version')}".encode("utf-8", errors="replace")).hexdigest()[:10]
            generated_name = f"{safe_label[:80]}-{tag}"
            size_bytes = _folder_size_bytes(sidecar_mod_folders[member_ref])
            if size_bytes <= 0:
                logger.warning("Sidecar entry for %s contains no regular files; leaving it as a portable source", member_ref)
            else:
                native_mod["source"] = {
                    "type": "bundle", "updatePolicy": "exact",
                    "fileExpression": generated_name, "fileSize": size_bytes,
                    "tag": tag,
                }
                bundle_folder_names_by_ref[member_ref] = generated_name
        native_collection_mods_by_ref[member_ref] = native_mod

    def _local_installed_member_reference(mod_ref: str, original_reference: dict[str, Any] | None = None) -> dict[str, Any] | None:
        mod_key = target_installed_mod_key_by_ref.get(mod_ref)
        if not mod_key:
            return None
        target_record = _mapping(target_installed_mod_record_by_ref.get(mod_ref))
        attrs = _mapping(target_record.get("attributes"))
        reference: dict[str, Any] = {"id": mod_key, "idHint": mod_key}
        archive_id = target_record.get("archiveId") or attrs.get("archiveId")
        if archive_id not in (None, ""):
            reference["archiveId"] = str(archive_id)
        original = _mapping(original_reference)
        version_match = original.get("versionMatch")
        if version_match in (None, ""):
            version_match = _vortex_coerce_to_semver(
                attrs.get("version") or target_record.get("version")
                or _mapping(mods_by_id.get(mod_ref)).get("version")
            ) or "*"
        reference["versionMatch"] = str(version_match)
        return reference

    def portable_member_rule(mod_ref: str, record: dict[str, Any], kind: str,
                             original: dict[str, Any] | None = None) -> dict[str, Any]:
        native_mod = native_collection_mods_by_ref.get(mod_ref)
        if native_mod is None:
            native_mod = deepcopy(native_mod_by_ref.get(mod_ref) or _native_collection_mod_from_manifest_record(
                record, str(_mapping(manifest.get("game")).get("domain") or target_game),
                optional=(kind == "recommends"), phase=0,
            ))
        generated = _native_collection_member_rule(native_mod, str(numeric_game_id) if numeric_game_id else None)
        if str(_mapping(native_mod.get("source")).get("type") or "").casefold() == "bundle":
            generated.get("reference", {}).pop("gameId", None)
        generated["type"] = kind
        original_rule = _mapping(original)
        # Preserve Vortex's installer state and custom metadata without carrying
        # a source installation's archiveId or mod-record key into this target.
        for field in ("phase", "ignored", "installerChoices", "fileList", "patches"):
            if original_rule.get(field) not in (None, {}, []):
                generated[field] = deepcopy(original_rule[field])
        original_extra = _mapping(original_rule.get("extra"))
        if original_extra:
            generated_extra = _mapping(generated.get("extra"))
            generated["extra"] = {**generated_extra, **deepcopy(original_extra)}
        original_hint = _mapping(original_rule.get("downloadHint"))
        if original_hint:
            generated["downloadHint"] = {**_mapping(generated.get("downloadHint")), **deepcopy(original_hint)}
        original_reference = _mapping(original_rule.get("reference"))
        if _has_vortex_portable_reference_identity(original_reference):
            # Keep exact portable Vortex identity fields but remove installation-
            # local identifiers and bridge-only descriptor fields.
            portable_keys = {
                "fileExpression", "fileMD5", "versionMatch", "logicalFileName",
                "description", "fileSize", "tag", "gameId", "repo",
            }
            portable = {key: deepcopy(value) for key, value in original_reference.items()
                        if key in portable_keys and value not in (None, "")}
            if numeric_game_id and "gameId" not in portable:
                portable["gameId"] = int(numeric_game_id)
            generated["reference"] = portable
        return sanitize_collection_value(generated)

    if chosen["mod_rules"] and raw_collection_rules and not is_profile_derived_collection:
        for raw_index, raw_rule in enumerate(raw_collection_rules):
            if not isinstance(raw_rule, dict):
                continue
            preserved_rule = deepcopy(raw_rule)
            reference = _mapping(preserved_rule.get("reference"))
            old_archive_id = str(reference.get("archiveId") or "")
            mod_ref = rule_to_mod_ref.get(raw_index)
            target_match = target_by_mod_ref.get(mod_ref or "")
            target_archive_id = target_match[0] if target_match and target_match[0] else source_to_target_archive_ids.get(old_archive_id)
            rule_kind = _collection_dependency_kind(preserved_rule)
            if mod_ref and rule_kind in {"requires", "recommends"} and mod_ref in target_installed_mod_key_by_ref:
                preserved_rule["reference"] = _local_installed_member_reference(mod_ref, reference)
                new_rules.append(preserved_rule)
            elif mod_ref and rule_kind in {"requires", "recommends"} and mod_ref in bundle_folder_names_by_ref:
                record = mods_by_id.get(mod_ref, {})
                new_rules.append(portable_member_rule(mod_ref, record, rule_kind, preserved_rule))
            elif target_archive_id:
                target_download = _mapping(target_downloads.get(target_archive_id))
                original_ref = deepcopy(reference)
                reference = _vortex_reference_for_download(
                    target_download, target_archive_id, target_game,
                    str(reference.get("idHint") or (target_match[2].get("name") if target_match else name)),
                    original_ref,
                )
                preserved_rule["reference"] = reference
                new_rules.append(preserved_rule)
            elif rule_kind is not None:
                # No target download is not a broken Collection member. Generate
                # Vortex's portable rule from ICollectionMod's source descriptor.
                record = mods_by_id.get(mod_ref or "", {})
                if not isinstance(record, dict):
                    unresolved.append(f"{rule_kind} rule #{raw_index + 1}: missing source member descriptor")
                    continue
                new_rules.append(portable_member_rule(mod_ref or str(record.get("id") or ""), record, rule_kind, preserved_rule))
                logger.info("Collection membership retained as portable Vortex source: mod=%s reason=%s",
                            record.get("name") or mod_ref,
                            (target_match or (None, {}, {}))[0] or "no-local-download-match")
            else:
                # Unknown/future Vortex rule types remain untouched for forward compatibility.
                new_rules.append(preserved_rule)
        if unresolved:
            raise CollectionTransferError(
                f"Cannot create a complete Vortex Collection: {len(unresolved)} rule source descriptor(s) are invalid. "
                "No database changes were made. First unresolved entries: " + "; ".join(unresolved[:12])
            )
    else:
        for entry in sorted(selected_entries, key=lambda item: int(item.get("priority", 0) or 0)):
            mod_ref = str(entry.get("modRef") or "")
            target_match = target_by_mod_ref.get(mod_ref)
            record = mods_by_id.get(mod_ref)
            if not isinstance(record, dict):
                continue
            kind = str(entry.get("collectionRuleType") or "requires").casefold()
            if kind in {"required"}:
                kind = "requires"
            elif kind in {"recommend", "recommended"}:
                kind = "recommends"
            if kind not in {"requires", "recommends"}:
                kind = "requires"
            archive_id = target_match[0] if target_match else ""
            if mod_ref in target_installed_mod_key_by_ref:
                vortex_ext = _mapping(_mapping(record.get("extensions")).get("vortex"))
                original_ref = _mapping(vortex_ext.get("collectionReference"))
                new_rule = {"type": kind, "reference": _local_installed_member_reference(mod_ref, original_ref)}
            elif mod_ref in bundle_folder_names_by_ref:
                new_rule = portable_member_rule(mod_ref, record, kind)
            elif archive_id:
                download = target_match[1]
                vortex_ext = _mapping(_mapping(record.get("extensions")).get("vortex"))
                original_ref = _mapping(vortex_ext.get("collectionReference"))
                reference = _vortex_reference_for_download(
                    download, archive_id, target_game, str(record.get("name") or mod_ref), original_ref,
                )
                new_rule: dict[str, Any] = {"type": kind, "reference": reference}
            else:
                new_rule = portable_member_rule(mod_ref, record, kind)
            vortex_ext = _mapping(_mapping(record.get("extensions")).get("vortex"))
            # Preserve the exact install specification independently of source identity.
            install_spec = _mapping(vortex_ext.get("installSpec")) if chosen["fomod"] else {}
            for field in ("installerChoices", "fileList", "patches"):
                value = install_spec.get(field)
                if value not in (None, {}, []):
                    new_rule[field] = deepcopy(value)
            phase = entry.get("collectionRulePhase", entry.get("installPhase", 0))
            try:
                phase_value = max(0, min(int(phase), 1_000_000))
            except (TypeError, ValueError, OverflowError):
                phase_value = 0
            if kind == "requires" and phase_value:
                new_rule["phase"] = phase_value
            if bool(entry.get("collectionRuleIgnored", False)):
                new_rule["ignored"] = True
            new_rules.append(new_rule)
    if not new_rules:
        raise CollectionTransferError("No valid Collection rules were generated from the selected profile data.")

    # Resolve every rule endpoint through the same authoritative member map
    # built above.  This mirrors Profile Transfer: source Vortex pointers are
    # used only to locate source manifest records; destination identities come
    # exclusively from target_by_mod_ref (the one-pass download mapping).
    native_mod_rule_updates: dict[str, dict[str, Any]] = {}
    native_mod_rule_expected: dict[str, list[dict[str, Any]]] = {}
    native_mod_rule_unresolved: list[str] = []
    native_mod_rule_external: list[str] = []
    native_mod_rule_deferred: list[str] = []
    native_mod_rule_removed_checks: set[tuple[str, str]] = set()
    native_order_rule_seen = 0
    native_order_rule_applied = 0
    native_order_rule_already_present = 0
    native_order_rule_cycle_skipped = 0
    native_order_rule_removed = 0
    native_collection_rules_for_record: list[dict[str, Any]] = []
    raw_native_mod_rules = collection_info.get("nativeModRules")
    if isinstance(raw_native_mod_rules, list):
        native_collection_rules_for_record.extend(
            deepcopy(item) for item in raw_native_mod_rules if isinstance(item, dict)
        )

    native_mods = native_collection_mods
    native_mod_map_raw = native_mod_map_for_import
    native_index_to_ref = {
        int(item.get("nativeIndex")): str(item.get("modRef"))
        for item in native_mod_map_raw if isinstance(item, dict)
        and str(item.get("nativeIndex", "")).isdigit() and isinstance(item.get("modRef"), str)
    }

    # Index the original Vortex mod keys carried by each source manifest row.
    source_vortex_key_to_refs: dict[str, set[str]] = {}
    for member_ref, (_archive, _download, member_record) in target_by_mod_ref.items():
        vortex_ext = _mapping(_mapping(member_record.get("extensions")).get("vortex"))
        provenance = _mapping(vortex_ext.get("provenance"))
        pointer_values = [
            vortex_ext.get("vortexModKey"), provenance.get("vortexModKey"),
            provenance.get("sourceModKey"),
        ]
        collection_reference = _mapping(vortex_ext.get("collectionReference"))
        pointer_values.extend((collection_reference.get("id"), collection_reference.get("idHint")))
        for pointer in pointer_values:
            if pointer not in (None, ""):
                source_vortex_key_to_refs.setdefault(str(pointer).strip(), set()).add(member_ref)

    # Match the Profile Transfer rule endpoint fallback exactly: first resolve
    # a saved Vortex pointer to the source manifest, otherwise evaluate the
    # enriched descriptor against the selected Collection source records using
    # the user's configured shared Mod Matching rows. The destination is still
    # read only from target_by_mod_ref; this is never a second destination match.
    source_rule_matching_context = ModMatchingContext(
        matching_context.rows, logger, game_id=target_game,
    )
    source_rule_matching_context.add_vortex_manifest_targets(mods_by_id)

    def _rule_payload(raw_rule: dict[str, Any]) -> dict[str, Any]:
        nested = raw_rule.get("rule")
        return nested if isinstance(nested, dict) else raw_rule

    def _rule_type(raw_rule: dict[str, Any]) -> str:
        payload = _rule_payload(raw_rule)
        return str(payload.get("type") or raw_rule.get("type") or "").strip().casefold().replace("-", "_")

    def _rule_reference(raw_rule: dict[str, Any]) -> dict[str, Any]:
        value = _rule_payload(raw_rule).get("reference")
        if isinstance(value, dict):
            return value
        return {"id": str(value)} if isinstance(value, (str, int)) else {}

    def _exact_saved_descriptor_mod_ref(reference: dict[str, Any]) -> str | None:
        """Resolve explicit native collection file identity without name guessing."""
        descriptor = _mapping(reference.get("mvtbTargetDescriptor")) or reference
        descriptor_ids = _mapping(descriptor.get("identifiers"))
        repo = _mapping(reference.get("repo"))
        want_mod = str(descriptor_ids.get("nexusModId") or reference.get("modId") or repo.get("modId") or "").strip()
        want_file = str(descriptor_ids.get("nexusFileId") or reference.get("fileId") or repo.get("fileId") or "").strip()
        want_md5 = str(reference.get("fileMD5") or reference.get("md5Hint") or reference.get("md5") or
                       _mapping(descriptor.get("archive")).get("md5") or "").strip().casefold()
        want_filename = str(_mapping(descriptor.get("archive")).get("fileName") or reference.get("fileName") or
                            reference.get("logicalFileName") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
        want_version = str(descriptor.get("version") or reference.get("version") or "").strip().casefold()
        matches: list[str] = []
        for candidate_ref, (_archive_id, _download, candidate_record) in target_by_mod_ref.items():
            ids = _mapping(candidate_record.get("identifiers"))
            vortex = _mapping(_mapping(candidate_record.get("extensions")).get("vortex"))
            attributes = _mapping(vortex.get("modAttributes"))
            download_meta = _mapping(vortex.get("downloadMetadata"))
            download_info = _mapping(download_meta.get("modInfo"))
            download_metadata = _mapping(download_info.get("meta"))
            details = _mapping(download_metadata.get("details"))
            actual_mod = str(ids.get("nexusModId") or attributes.get("modId") or details.get("modId") or "").strip()
            actual_file = str(ids.get("nexusFileId") or attributes.get("fileId") or details.get("fileId") or "").strip()
            actual_md5 = str(download_meta.get("fileMD5") or download_metadata.get("fileMD5") or "").strip().casefold()
            actual_filename = str(_mapping(candidate_record.get("archive")).get("fileName") or
                                  attributes.get("fileName") or download_metadata.get("fileName") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
            actual_version = str(candidate_record.get("version") or attributes.get("version") or "").strip().casefold()
            if want_mod:
                matched = actual_mod == want_mod and (not want_file or actual_file == want_file)
            elif want_file:
                matched = actual_file == want_file
            elif want_md5:
                matched = bool(actual_md5 and actual_md5 == want_md5)
            elif want_filename:
                matched = actual_filename == want_filename and (not want_version or actual_version == want_version)
            else:
                matched = False
            if matched:
                matches.append(candidate_ref)
        return matches[0] if len(matches) == 1 else None

    def _descriptor_mod_ref(reference: dict[str, Any], raw_rule: dict[str, Any] | None = None) -> tuple[str | None, str]:
        rule_value = raw_rule if isinstance(raw_rule, dict) else {"reference": reference}
        match_record, descriptor_state = source_rule_matching_context.rule_descriptor(rule_value)
        if match_record is None:
            return None, descriptor_state or "saved_descriptor_missing"
        candidates = source_rule_matching_context.find_candidates(
            match_record, logger=logger,
            target_label="saved Vortex Collection modRules endpoint in selected source members",
            active_profile_keys=set(mods_by_id),
            mapped_target_keys=set(target_by_mod_ref),
            native_reference=reference,
            configured_rules_only=True,
        )
        if len(candidates) == 1:
            return str(candidates[0][0]), "resolved_by_profile_transfer_matching_rows"
        if len(candidates) > 1:
            return None, f"saved_descriptor_ambiguous_matches={len(candidates)}"
        return None, "saved_descriptor_no_match"

    def _resolve_bundle_mod_ref(reference: dict[str, Any]) -> tuple[str | None, str]:
        if reference.get("mvtbTargetProfileMember") is False:
            return None, "reference_marked_outside_selected_profile"
        # Follow Profile Transfer's pointer precedence: idHint is preferred,
        # but an unknown old idHint does not block a valid legacy id pointer.
        for field in ("idHint", "id", "modId", "modRef", "referenceId"):
            value = reference.get(field)
            pointer = str(value).strip() if value not in (None, "") else ""
            if not pointer:
                continue
            pointer_matches = source_vortex_key_to_refs.get(pointer, set())
            if len(pointer_matches) == 1:
                return next(iter(pointer_matches)), "resolved_by_original_vortex_pointer"
            if len(pointer_matches) > 1:
                return None, f"ambiguous_original_vortex_pointer_matches={len(pointer_matches)}"
        return _descriptor_mod_ref(reference)

    def _resolve_native_collection_mod(reference: dict[str, Any]) -> str | None:
        """Resolve an ICollection IModReference to a collection member only.

        Vortex deliberately resolves rule.source against collection.mods, but a
        rule.reference may point to a mod that is not itself a collection member.
        Callers must therefore treat a missing reference result as an external
        endpoint, not as a broken source mapping.
        """
        repo = _mapping(reference.get("repo"))
        want_mod = str(reference.get("modId") or repo.get("modId") or "")
        want_file = str(reference.get("fileId") or repo.get("fileId") or "")
        want_md5 = str(reference.get("fileMD5") or reference.get("md5") or "").casefold()
        want_logical = str(reference.get("logicalFileName") or reference.get("logicalFilename") or "").replace("\\", "/").casefold()
        want_expression = str(reference.get("fileExpression") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
        want_tag = str(reference.get("tag") or "")
        matches: list[str] = []
        for native_index, native_mod in enumerate(native_mods):
            if not isinstance(native_mod, dict):
                continue
            source = _mapping(native_mod.get("source"))
            actual_mod = str(source.get("modId") or "")
            actual_file = str(source.get("fileId") or "")
            actual_md5 = str(source.get("md5") or "").casefold()
            actual_logical = str(source.get("logicalFilename") or "").replace("\\", "/").casefold()
            actual_expression = str(source.get("fileExpression") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
            actual_tag = str(source.get("tag") or "")
            if want_tag and actual_tag != want_tag:
                continue
            if want_md5 and actual_md5 and actual_md5 != want_md5:
                continue
            if want_logical and actual_logical and actual_logical != want_logical:
                continue
            if want_expression and actual_expression and actual_expression != want_expression:
                continue
            strong = False
            if want_mod:
                strong = actual_mod == want_mod and (not want_file or actual_file == want_file)
            elif want_file:
                strong = actual_file == want_file
            elif want_md5:
                strong = bool(actual_md5 and actual_md5 == want_md5)
            elif want_logical:
                strong = bool(actual_logical and actual_logical == want_logical)
            elif want_expression:
                strong = bool(actual_expression and actual_expression == want_expression)
            elif want_tag:
                strong = bool(actual_tag and actual_tag == want_tag)
            if strong:
                mod_ref = native_index_to_ref.get(native_index)
                if mod_ref:
                    matches.append(mod_ref)
        if len(matches) == 1:
            return matches[0]
        # A local LevelDB-derived bundle may not carry ICollection.mods. Resolve
        # a member only from its exact saved metadata, never by display name.
        return _exact_saved_descriptor_mod_ref({
            "modId": want_mod, "fileId": want_file, "fileMD5": want_md5,
            "logicalFileName": want_logical, "fileExpression": want_expression,
            "tag": want_tag,
        })

    def _portable_collection_rule_reference(reference: dict[str, Any]) -> dict[str, Any] | None:
        """Normalize an endpoint using Vortex's makeTransferrable()/makeModReference().

        Already-portable references are preserved verbatim (apart from MVTB-only
        fields). ID-only legacy MVTB references can be reconstructed from their
        saved target descriptor, but no custom game/repository/description fields
        are invented.
        """
        ref = deepcopy(_mapping(reference))
        bridge_fields = {"mvtbTargetDescriptor", "mvtbTargetProfileMember", "mvtbSourceDescriptor"}
        if _has_vortex_portable_reference_identity(ref):
            return sanitize_collection_value({key: value for key, value in ref.items() if key not in bridge_fields})

        descriptor = _mapping(ref.get("mvtbTargetDescriptor"))
        descriptor_archive = _mapping(descriptor.get("archive"))
        download_meta = _mapping(_mapping(_mapping(descriptor.get("downloadMetadata")).get("modInfo")).get("meta"))
        details = _mapping(download_meta.get("details"))
        attributes = {
            "fileName": (descriptor_archive.get("fileName") or ref.get("fileName")
                         or descriptor.get("fileName") or download_meta.get("fileName")),
            "fileMD5": (ref.get("fileMD5") or ref.get("md5Hint") or ref.get("md5")
                        or descriptor.get("fileMD5") or download_meta.get("fileMD5") or details.get("fileMD5")),
            "logicalFileName": (ref.get("logicalFileName") or ref.get("logicalFilename")
                                or descriptor.get("logicalFileName") or descriptor.get("logicalFilename")
                                or download_meta.get("logicalFileName") or download_meta.get("logicalFilename")),
            "version": (descriptor.get("version") or ref.get("version") or download_meta.get("fileVersion")
                        or download_meta.get("version") or details.get("version")),
            "name": (descriptor.get("name") or descriptor.get("modName") or descriptor.get("customFileName")
                     or ref.get("name") or ref.get("description") or download_meta.get("name")),
        }
        result = _vortex_make_mod_reference(attributes)
        if not result:
            return None
        # Native Vortex references are deliberately lean: fileExpression,
        # fileMD5, versionMatch and logicalFileName only.
        return sanitize_collection_value(result)


    pending_mod_rules: list[tuple[str, str | None, dict[str, Any], str, dict[str, Any] | None]] = []
    if chosen["mod_rules"] and isinstance(raw_native_mod_rules, list) and raw_native_mod_rules:
        for rule_index, raw_rule in enumerate(raw_native_mod_rules):
            if not isinstance(raw_rule, dict):
                continue
            rule_type = _rule_type(raw_rule)
            if rule_type not in {"before", "after", "load_before", "load_after", "loadbefore", "loadafter", "requires", "required", "conflicts", "recommends", "provides"}:
                logger.warning("Skipping unsupported native Vortex mod rule type at index %d: %s", rule_index, rule_type)
                continue
            source_mod_ref = _resolve_native_collection_mod(_mapping(raw_rule.get("source")))
            raw_reference = _mapping(raw_rule.get("reference"))
            destination_mod_ref = _resolve_native_collection_mod(raw_reference)
            if not destination_mod_ref:
                destination_mod_ref = _exact_saved_descriptor_mod_ref(raw_reference)
            portable_reference = _portable_collection_rule_reference(raw_reference)
            if not source_mod_ref:
                native_mod_rule_unresolved.append(f"modRules[{rule_index}] ({rule_type}): collection source is not one of ICollection.mods")
                continue
            if destination_mod_ref == source_mod_ref:
                native_mod_rule_unresolved.append(f"modRules[{rule_index}] ({rule_type}): source and reference resolve to the same collection member")
                continue
            if not destination_mod_ref and portable_reference is None:
                # Mirror Vortex extractModRules/makeTransferrable: an id-only
                # reference that cannot be resolved to a local mod is not
                # portable and therefore is omitted, not emitted as a broken
                # Collection rule.
                native_mod_rule_external.append(
                    f"modRules[{rule_index}] ({rule_type}): non-transferable id-only endpoint was skipped"
                )
                continue
            pending_mod_rules.append((source_mod_ref, destination_mod_ref, raw_rule,
                                      f"native collection modRules[{rule_index}]", portable_reference))

    # Legacy MVTB bundles may contain only copied persistent.mods rules. Newer
    # Vortex-native Collection exports carry the authoritative ICollection.modRules
    # array, which is already the normalized output of Vortex extractModRules().
    # Do not replay the copied per-mod extension a second time when that array exists.
    has_native_collection_rules = bool(raw_native_mod_rules) or bool(native_mods and native_collection.get("modRules"))
    if chosen["mod_rules"] and not has_native_collection_rules:
        for entry in selected_entries:
            owner_ref = str(entry.get("modRef") or "")
            owner_record = mods_by_id.get(owner_ref)
            if not owner_ref or not isinstance(owner_record, dict):
                continue
            owner_vortex = _mapping(_mapping(owner_record.get("extensions")).get("vortex"))
            owner_rules = owner_vortex.get("modRules") if isinstance(owner_vortex.get("modRules"), list) else owner_record.get("modRules")
            if not isinstance(owner_rules, list):
                continue
            for rule_index, raw_rule in enumerate(owner_rules):
                if not isinstance(raw_rule, dict):
                    continue
                rule_type = _rule_type(raw_rule)
                # Match Vortex extractModRules(): requires/recommends are
                # represented by ICollection.mods membership, not repeated in
                # ICollection.modRules. Automatically generated remote rules
                # are likewise omitted because the receiving installation may
                # regenerate them independently.
                if rule_type in {"requires", "recommends"}:
                    continue
                if rule_type not in {"before", "after", "load_before", "load_after", "loadbefore", "loadafter", "required", "conflicts", "provides"}:
                    continue
                if _mapping(raw_rule.get("extra")).get("automatic") is True:
                    native_mod_rule_external.append(
                        f"{owner_record.get('name') or owner_ref} modRules[{rule_index}] ({rule_type}): automatic rule skipped like Vortex extractModRules"
                    )
                    continue
                reference = _rule_reference(raw_rule)
                destination_ref, resolution = _resolve_bundle_mod_ref(reference)
                portable_reference = _portable_collection_rule_reference(reference)
                if not destination_ref and portable_reference is not None:
                    # Vortex's extractModRules keeps a portable endpoint even
                    # when the referenced mod is not a member of this Collection.
                    # The target can be resolved later during collection install.
                    pending_mod_rules.append((
                        owner_ref, None, raw_rule,
                        f"{owner_record.get('name') or owner_ref} modRules[{rule_index}]",
                        portable_reference,
                    ))
                    continue
                if not destination_ref and resolution == "reference_marked_outside_selected_profile":
                    native_mod_rule_external.append(
                        f"{owner_record.get('name') or owner_ref} modRules[{rule_index}] ({rule_type}): outside-Collection endpoint had no portable identity and was skipped"
                    )
                    continue
                if not destination_ref and resolution in {"saved_descriptor_no_match", "saved_descriptor_missing", "no_fields_available_for_configured_matching"}:
                    # Same result as Vortex makeTransferrable(): an unresolved
                    # id-only endpoint cannot be shipped in a portable Collection.
                    native_mod_rule_external.append(
                        f"{owner_record.get('name') or owner_ref} modRules[{rule_index}] ({rule_type}): non-transferable id-only endpoint was skipped ({resolution})"
                    )
                    continue
                if not destination_ref or destination_ref == owner_ref:
                    native_mod_rule_unresolved.append(
                        f"{owner_record.get('name') or owner_ref} modRules[{rule_index}] ({rule_type}): {resolution}"
                    )
                    continue
                pending_mod_rules.append((owner_ref, destination_ref, raw_rule,
                                          f"{owner_record.get('name') or owner_ref} modRules[{rule_index}]",
                                          None))

    def _installed_mod_for_ref(mod_ref: str) -> tuple[str, dict[str, Any]] | None:
        mapped = target_by_mod_ref.get(mod_ref)
        if not mapped:
            return None
        archive_id = str(mapped[0])
        candidates: list[tuple[str, dict[str, Any]]] = []
        for candidate_key, candidate_raw in target_game_mods.items():
            candidate = _mapping(candidate_raw)
            if str(candidate.get("type") or "").casefold() == "collection":
                continue
            candidate_attrs = _mapping(candidate.get("attributes"))
            candidate_archive = str(candidate.get("archiveId") or candidate_attrs.get("archiveId") or "")
            if candidate_archive and candidate_archive == archive_id:
                candidates.append((str(candidate_key), candidate))
        return candidates[0] if len(candidates) == 1 else None

    def _find_installed_mod_for_reference(reference: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
        """Find one already installed target by exact Vortex portable identity."""
        ref = _mapping(reference)
        want_md5 = str(ref.get("fileMD5") or ref.get("md5Hint") or "").strip().casefold()
        want_logical = str(ref.get("logicalFileName") or ref.get("logicalFilename") or "").replace("\\", "/").casefold()
        want_expression = str(ref.get("fileExpression") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
        want_size = str(ref.get("fileSize") or "").strip()
        matches: list[tuple[str, dict[str, Any]]] = []
        for candidate_key, candidate_raw in target_game_mods.items():
            candidate = _mapping(candidate_raw)
            if str(candidate.get("type") or "").casefold() == "collection":
                continue
            archive_id, download, attrs, meta = _vortex_mod_download_details(state, candidate)
            details = _mapping(meta.get("details"))
            actual_md5 = str(attrs.get("fileMD5") or download.get("fileMD5") or download.get("fileMd5") or meta.get("fileMD5") or "").strip().casefold()
            actual_logical = str(attrs.get("logicalFileName") or attrs.get("logicalFilename") or meta.get("logicalFileName") or meta.get("logicalFilename") or "").replace("\\", "/").casefold()
            filename = str(attrs.get("fileName") or meta.get("fileName") or _download_filename(download) or "")
            expression = Path(filename.replace("\\", "/")).stem if filename else ""
            expression = re.sub(r"\.[0-9]+$", "", expression)
            expression = re.sub(r" \([0-9]+\)$", "", expression).casefold()
            actual_size = str(attrs.get("fileSize") or download.get("fileSize") or meta.get("fileSizeBytes") or "").strip()
            checks: list[bool] = []
            if want_md5:
                checks.append(bool(actual_md5 and actual_md5 == want_md5))
            if want_logical:
                checks.append(bool(actual_logical and actual_logical == want_logical))
            if want_expression:
                checks.append(bool(expression and expression == want_expression))
            if want_size:
                checks.append(bool(actual_size and actual_size == want_size))
            if checks and all(checks):
                matches.append((str(candidate_key), candidate))
        return matches[0] if len(matches) == 1 else None

    from .mod_order import (
        build_vortex_rule_graphs, graph_has_path, vortex_rule_graph_edge, vortex_rule_file_scope,
    )
    planned_mods = deepcopy(target_game_mods)
    touched_mod_keys: set[str] = set()
    order_rule_types = {"before", "after", "load_before", "load_after", "loadbefore", "loadafter"}

    def _pointer_set(rule: dict[str, Any]) -> set[str]:
        payload = _rule_payload(rule)
        reference = payload.get("reference")
        if not isinstance(reference, dict):
            reference = {"id": str(reference)} if isinstance(reference, (str, int)) else {}
        values = set()
        for value in (reference.get("idHint"), reference.get("id"), reference.get("modId"),
                      reference.get("modRef"), reference.get("referenceId")):
            if value not in (None, ""):
                values.add(str(value).strip())
        return values

    def _rule_matches_target(rule: dict[str, Any], target_key: str, target_record: dict[str, Any]) -> bool:
        if _pointer_set(rule).intersection({target_key, str(target_record.get("id") or "")}):
            return True
        payload = _rule_payload(rule)
        reference = payload.get("reference")
        reference = reference if isinstance(reference, dict) else {}
        target_attrs = _mapping(target_record.get("attributes"))
        target_archive = str(target_record.get("archiveId") or target_attrs.get("archiveId") or "")
        return bool(target_archive and str(reference.get("archiveId") or "") == target_archive)

    def _without_id_hint(value: dict[str, Any]) -> dict[str, Any]:
        result = deepcopy(value)
        payload = _rule_payload(result)
        reference = payload.get("reference")
        if isinstance(reference, dict):
            reference.pop("idHint", None)
        return result

    def _collection_member_reference_version_hint(record: dict[str, Any]) -> dict[str, Any]:
        """Mirror extractModRules() wildcard propagation from the member rule."""
        vortex = _mapping(_mapping(record.get("extensions")).get("vortex"))
        membership_ref = _mapping(vortex.get("collectionReference"))
        version_match = membership_ref.get("versionMatch")
        if version_match in (None, "*") or str(version_match).startswith(">="):
            return {"versionMatch": "*"}
        # Exact/pinned membership rules keep makeModReference()'s source
        # versionMatch; extractModRules() only overrides wildcard/greater-equal.
        return {}

    def _canonical_vortex_collection_rule(
        raw_rule: dict[str, Any], source_reference: dict[str, Any],
        target_reference: dict[str, Any],
    ) -> dict[str, Any]:
        """Return the exact ICollectionModRule shape emitted by Vortex."""
        raw_type = _rule_type(raw_rule)
        canonical_type = {
            "load_before": "before", "loadbefore": "before",
            "load_after": "after", "loadafter": "after",
            "required": "requires", "recommended": "recommends",
        }.get(raw_type, raw_type)
        return sanitize_collection_value({
            "type": canonical_type,
            "source": deepcopy(source_reference),
            "reference": deepcopy(target_reference),
        })

    for source_mod_ref, destination_mod_ref, raw_rule, origin, portable_reference in pending_mod_rules:
        rule_type = _rule_type(raw_rule)
        if rule_type in order_rule_types:
            native_order_rule_seen += 1
        source_download_id, source_download, source_manifest_record = target_by_mod_ref[source_mod_ref]
        destination_mapping = target_by_mod_ref.get(destination_mod_ref or "") if destination_mod_ref else None
        destination_download_id = destination_mapping[0] if destination_mapping else None
        destination_download = destination_mapping[1] if destination_mapping else {}
        destination_manifest_record = destination_mapping[2] if destination_mapping else {}
        source_version_hint = _collection_member_reference_version_hint(source_manifest_record)
        destination_version_hint = (
            _collection_member_reference_version_hint(destination_manifest_record)
            if destination_mapping else {}
        )

        # Vortex's applyCollectionRules first resolves source against Collection
        # members, then resolves the destination across all installed mods. It
        # always keeps a portable ICollectionModRule and only changes its
        # reference to a local {id,idHint,archiveId} after a successful resolve.
        source_installed = _installed_mod_for_ref(source_mod_ref)
        destination_installed = _installed_mod_for_ref(destination_mod_ref) if destination_mod_ref else None

        if source_installed:
            source_key, source_record = source_installed
            source_reference = _vortex_mod_reference_from_record(state, target_game, source_key, source_record)
            if not source_reference:
                # A partially populated legacy LevelDB record can lack the
                # attributes Vortex normally uses. Its already-mapped download
                # provides the same portable file identity without local IDs.
                source_reference = _portable_vortex_reference_for_download(
                    source_download, source_download_id, target_game,
                    str(source_manifest_record.get("name") or source_mod_ref),
                )
        else:
            source_reference = _portable_vortex_reference_for_download(
                source_download, source_download_id, target_game,
                str(source_manifest_record.get("name") or source_mod_ref),
            )
        if not source_reference:
            native_mod_rule_unresolved.append(f"{origin} ({rule_type}): Vortex makeModReference could not create a source identity")
            continue
        for key, value in source_version_hint.items():
            source_reference[key] = value

        original_reference = _rule_reference(raw_rule)
        if _has_vortex_portable_reference_identity(original_reference):
            # makeTransferrable() preserves an already-portable reference as-is.
            target_reference = _portable_collection_rule_reference(original_reference)
        elif destination_installed:
            destination_key_for_ref, destination_record_for_ref = destination_installed
            target_reference = _vortex_mod_reference_from_record(
                state, target_game, destination_key_for_ref, destination_record_for_ref,
            )
            if not target_reference and destination_mapping:
                target_reference = _portable_vortex_reference_for_download(
                    destination_download, str(destination_download_id), target_game,
                    str(destination_manifest_record.get("name") or destination_mod_ref),
                )
        elif destination_mapping:
            target_reference = _portable_vortex_reference_for_download(
                destination_download, str(destination_download_id), target_game,
                str(destination_manifest_record.get("name") or destination_mod_ref),
                original_reference,
                version_hint=destination_version_hint,
            )
        elif portable_reference is not None:
            target_reference = deepcopy(portable_reference)
        else:
            target_reference = None

        if target_reference is None:
            native_mod_rule_external.append(f"{origin} ({rule_type}): missing portable reference")
            continue
        # Vortex's extractModRules() only adds wildcard versionMatch for
        # unpinned/latest or >= member policies. Exact/pinned members keep the
        # versionMatch generated by makeModReference().
        for key, value in destination_version_hint.items():
            target_reference[key] = value

        # Resolve external portable references against all installed target
        # mods, not just Collection members. Vortex does exactly this during
        # applyCollectionRules(), allowing dependencies outside the Collection.
        if destination_installed is None:
            destination_installed = _find_installed_mod_for_reference(target_reference)

        collection_rule = _canonical_vortex_collection_rule(
            raw_rule, source_reference, target_reference,
        )
        if not source_installed:
            try:
                native_collection_rules_for_record.remove(raw_rule)
            except ValueError:
                pass
            if collection_rule not in native_collection_rules_for_record:
                native_collection_rules_for_record.append(collection_rule)
            native_mod_rule_deferred.append(
                f"{origin} ({rule_type}): preserved in Collection metadata; source member is not installed exactly once"
            )
            continue

        source_key, _source_record = source_installed
        if not destination_installed:
            # Like Vortex applyCollectionRules(), keep the full bidirectional
            # ICollectionModRule on the source record. The portable reference
            # remains intact until Vortex can resolve/install its destination.
            try:
                native_collection_rules_for_record.remove(raw_rule)
            except ValueError:
                pass
            new_rule = deepcopy(collection_rule)
            candidate_source = _mapping(deepcopy(planned_mods.get(source_key)))
            candidate_rules = candidate_source.get("rules") if isinstance(candidate_source.get("rules"), list) else []
            if new_rule not in candidate_rules:
                candidate_rules.append(new_rule)
                if rule_type in order_rule_types:
                    native_order_rule_applied += 1
            candidate_source["rules"] = candidate_rules
            planned_mods[source_key] = candidate_source
            touched_mod_keys.add(source_key)
            native_mod_rule_expected.setdefault(source_key, []).append(new_rule)
            if collection_rule not in native_collection_rules_for_record:
                native_collection_rules_for_record.append(collection_rule)
            native_mod_rule_deferred.append(
                f"{origin} ({rule_type}): portable rule stored on source mod; destination is not installed, matching Vortex applyCollectionRules"
            )
            continue

        destination_key, _destination_record = destination_installed
        if source_key == destination_key:
            native_mod_rule_unresolved.append(f"{origin}: source and reference resolve to the same target mod")
            continue

        new_rule = deepcopy(collection_rule)
        destination_attrs = _mapping(_destination_record.get("attributes"))
        destination_archive = str(_destination_record.get("archiveId") or destination_attrs.get("archiveId") or destination_download_id or "")
        destination_reference = {
            "id": destination_key,
            "idHint": destination_key,
            "archiveId": destination_archive,
        }
        new_rule["reference"] = destination_reference

        # Reproduce Vortex extension-collections/applyCollectionRules: replace
        # all before/after rules between this pair, preserve one identical rule
        # (comparison ignores reference.idHint), and remove back-links from the
        # destination mod. Do this on a candidate snapshot so cycle rejection
        # cannot accidentally delete existing user rules.
        candidate_mods = deepcopy(planned_mods)
        candidate_source = _mapping(candidate_mods.get(source_key))
        candidate_destination = _mapping(candidate_mods.get(destination_key))
        source_rules = candidate_source.get("rules") if isinstance(candidate_source.get("rules"), list) else []
        destination_rules = candidate_destination.get("rules") if isinstance(candidate_destination.get("rules"), list) else []
        same_existing = False
        removed_for_pair = 0
        if rule_type in order_rule_types:
            kept_source_rules: list[dict[str, Any]] = []
            for existing in source_rules:
                if isinstance(existing, dict) and _rule_type(existing) in order_rule_types and _rule_matches_target(existing, destination_key, candidate_destination):
                    if not same_existing and _without_id_hint(existing) == _without_id_hint(new_rule):
                        kept_source_rules.append(new_rule)
                        same_existing = True
                    else:
                        removed_for_pair += 1
                else:
                    kept_source_rules.append(existing)
            kept_destination_rules: list[dict[str, Any]] = []
            for existing in destination_rules:
                if isinstance(existing, dict) and _rule_type(existing) in order_rule_types and _rule_matches_target(existing, source_key, candidate_source):
                    removed_for_pair += 1
                else:
                    kept_destination_rules.append(existing)
            candidate_source["rules"] = kept_source_rules
            candidate_destination["rules"] = kept_destination_rules

        edge = vortex_rule_graph_edge(source_key, new_rule)
        if rule_type in order_rule_types and edge is not None:
            global_graph, file_graphs = build_vortex_rule_graphs(candidate_mods)
            scope = vortex_rule_file_scope(new_rule)
            if scope is None:
                validation_graph = global_graph
            elif scope == "<unknown-file-scope>":
                validation_graph = None
            else:
                validation_graph = file_graphs.get(scope, {})
            winner, loser = edge
            if validation_graph is not None and graph_has_path(validation_graph, loser, winner):
                native_order_rule_cycle_skipped += 1
                native_mod_rule_unresolved.append(
                    f"{origin}: skipped because the before/after rule would create a Vortex load-order cycle ({winner} -> {loser})"
                )
                try:
                    native_collection_rules_for_record.remove(raw_rule)
                except ValueError:
                    pass
                continue

        try:
            native_collection_rules_for_record.remove(raw_rule)
        except ValueError:
            pass
        if collection_rule not in native_collection_rules_for_record:
            native_collection_rules_for_record.append(collection_rule)

        candidate_rules = candidate_source.get("rules") if isinstance(candidate_source.get("rules"), list) else []
        if rule_type in order_rule_types:
            if not same_existing:
                candidate_rules.append(new_rule)
                native_order_rule_applied += 1
            else:
                native_order_rule_already_present += 1
            native_order_rule_removed += removed_for_pair
            native_mod_rule_removed_checks.discard((source_key, destination_key))
            native_mod_rule_removed_checks.discard((destination_key, source_key))
            native_mod_rule_removed_checks.add((destination_key, source_key))
            for expected_owner in list(native_mod_rule_expected):
                partner_key = (destination_key if expected_owner == source_key else
                               source_key if expected_owner == destination_key else None)
                if partner_key is None:
                    continue
                partner_record = _mapping(planned_mods.get(partner_key))
                retained_expected = [
                    item for item in native_mod_rule_expected[expected_owner]
                    if not (_rule_type(item) in order_rule_types
                            and _rule_matches_target(item, partner_key, partner_record))
                ]
                if retained_expected:
                    native_mod_rule_expected[expected_owner] = retained_expected
                else:
                    native_mod_rule_expected.pop(expected_owner, None)
        elif new_rule not in candidate_rules:
            candidate_rules.append(new_rule)
        candidate_source["rules"] = candidate_rules
        candidate_mods[source_key] = candidate_source
        candidate_mods[destination_key] = candidate_destination
        planned_mods = candidate_mods
        touched_mod_keys.update((source_key, destination_key))
        native_mod_rule_expected.setdefault(source_key, []).append(new_rule)

    for mod_key in touched_mod_keys:
        mod_record = _mapping(planned_mods.get(mod_key))
        native_mod_rule_updates[mod_key] = {
            "record": mod_record,
            "rules": deepcopy(mod_record.get("rules") if isinstance(mod_record.get("rules"), list) else []),
        }

    if native_mod_rule_unresolved:
        logger.warning(
            "Collection Vortex modRules were not all applied: unresolved=%d examples=%s",
            len(native_mod_rule_unresolved), "; ".join(native_mod_rule_unresolved[:12]),
        )
    if native_mod_rule_external:
        logger.info(
            "Collection Vortex modRules outside collection membership were intentionally not applied: count=%d examples=%s",
            len(native_mod_rule_external), "; ".join(native_mod_rule_external[:12]),
        )
    if native_mod_rule_deferred:
        logger.info(
            "Collection Vortex modRules preserved for Vortex install-time application: deferred_live_updates=%d examples=%s",
            len(native_mod_rule_deferred), "; ".join(native_mod_rule_deferred[:12]),
        )
    preserved_collection_order_rules = sum(
        1 for item in native_collection_rules_for_record
        if isinstance(item, dict) and _rule_type(item) in order_rule_types
    )
    logger.info(
        "Collection load-order rule mapping: source_before_after=%d preserved_in_collection=%d live_applied=%d already_present=%d replaced_old_pair_rules=%d cycle_skipped=%d unresolved=%d deferred_until_install=%d target_mod_records_updated=%d",
        native_order_rule_seen, preserved_collection_order_rules, native_order_rule_applied,
        native_order_rule_already_present, native_order_rule_removed, native_order_rule_cycle_skipped,
        len(native_mod_rule_unresolved), len(native_mod_rule_deferred), len(touched_mod_keys),
    )

    # Compose the same collection.json document Vortex's installer consumes.
    # Keep unknown native fields from source collections, but always ensure the
    # required ICollection info/mods/modRules fields are present for MO2 exports.
    native_collection_document = deepcopy(native_collection) if native_collection else {}
    native_info = _mapping(native_collection_document.get("info"))
    native_info.update({
        "name": name,
        "domainName": str(_mapping(manifest.get("game")).get("domain") or target_game),
        "author": str(native_info.get("author") or collection_info.get("author") or "Mod Manager Toolkit"),
    })
    native_info.setdefault("description", str(collection_info.get("description") or ""))
    native_info.setdefault("version", str(collection_info.get("version") or "1.0.0"))
    native_collection_document["info"] = native_info
    native_collection_document["mods"] = [
        deepcopy(native_collection_mods_by_ref.get(str(entry.get("modRef"))))
        for entry in sorted(selected_entries, key=lambda item: int(item.get("priority", 0) or 0))
        if str(entry.get("modRef") or "") in native_collection_mods_by_ref
    ]
    # Vortex's ICollection schema uses info/mods/modRules; collection-level
    # before/after rules are portable descriptors, not target-local mod IDs.
    native_collection_document["modRules"] = deepcopy(native_collection_rules_for_record)

    logger.info(
        "Collection member resolution: installed_mod_links=%d sidecar_bundle_members=%d portable_only_members=%d; new collection initial_state=disabled",
        len(target_installed_mod_key_by_ref), len(bundle_folder_names_by_ref),
        sum(1 for ref, (archive_id, _download, _record) in target_by_mod_ref.items()
            if not archive_id and ref not in target_installed_mod_key_by_ref
            and ref not in bundle_folder_names_by_ref),
    )
    install_mode = deepcopy(_mapping(collection_info.get("installMode"))) if chosen["fomod"] else {}
    now = datetime.now().astimezone()
    # Overwriting keeps the existing Vortex Collection ID. That preserves its
    # profile associations instead of orphaning every other profile that used
    # the same Collection. A genuinely new import receives a fresh ID.
    new_collection_id = existing_collection_id or (
        "vortex_collection_" + _new_vortex_profile_id(
            _mapping(_mapping(state.get("persistent")).get("mods")).get(target_game, {})
        )
    )
    new_record = {
        "id": new_collection_id,
        "type": "collection",
        "state": "installed",
        "installationPath": new_collection_id,
        "rules": new_rules,
        "attributes": {
            "name": name,
            "author": str(collection_info.get("author") or "Mod Manager Toolkit"),
            "uploader": str(collection_info.get("uploader") or ""),
            "version": str(collection_info.get("version") or "0"),
            "editable": True,
            "installTime": now.strftime("%a %b %d %Y %H:%M:%S GMT%z"),
            "source": "user-generated",
            "recommendNewProfile": bool(collection_info.get("recommendNewProfile", False)),
            "collection": {
                "installMode": install_mode,
                **({"modRules": sanitize_collection_value(native_collection_rules_for_record)}
                   if native_collection_rules_for_record else {}),
            },
        },
    }
    existing_mods = _mapping(_mapping(_mapping(state.get("persistent")).get("mods")).get(target_game))
    if new_collection_id in existing_mods and not existing_collection_id:
        raise FileExistsError(f"Generated Vortex Collection ID already exists: {new_collection_id}")
    profiles_root = _mapping(_mapping(state.get("persistent")).get("profiles"))
    profile_location = _find_profile_location(profiles_root, profile_id, target_game)
    if not profile_location:
        raise CollectionTransferError("Target profile record location could not be resolved safely.")
    profile_patch: dict[str, Any] = {}

    def ensure_profile_patch_cursor(path: tuple[str, ...]) -> dict[str, Any]:
        cursor: dict[str, Any] = profile_patch
        for part in path:
            child = cursor.get(part)
            if not isinstance(child, dict):
                child = {}
                cursor[part] = child
            cursor = child
        return cursor

    previous_profile_memberships = 0
    if existing_collection_id:
        # Keep the same Collection ID so all profiles that referenced it remain
        # associated with the replacement. Disable each previous association
        # until the user explicitly activates the newly imported Collection.
        def preserve_disabled_profile_memberships(node: Any, path: tuple[str, ...] = ()) -> None:
            nonlocal previous_profile_memberships
            if not isinstance(node, dict):
                return
            mod_state = node.get("modState")
            if isinstance(mod_state, dict) and existing_collection_id in mod_state:
                profile_patch_cursor = ensure_profile_patch_cursor(path)
                mod_state_patch = profile_patch_cursor.setdefault("modState", {})
                if isinstance(mod_state_patch, dict):
                    mod_state_patch[existing_collection_id] = {"enabled": False}
                previous_profile_memberships += 1
            for child_key, child_value in node.items():
                if isinstance(child_value, dict):
                    preserve_disabled_profile_memberships(child_value, (*path, str(child_key)))

        preserve_disabled_profile_memberships(profiles_root)

    # The chosen target profile must always have the imported Collection, and
    # it must start disabled just like the other preserved profile associations.
    selected_profile_patch = ensure_profile_patch_cursor(tuple(profile_location))
    selected_mod_state_patch = selected_profile_patch.setdefault("modState", {})
    if isinstance(selected_mod_state_patch, dict):
        selected_mod_state_patch[new_collection_id] = {"enabled": False}

    mods_patch = {new_collection_id: new_record}
    for mod_key, update in native_mod_rule_updates.items():
        mods_patch[mod_key] = {"rules": update["rules"]}
    patch = {"persistent": {"mods": {target_game: mods_patch}, "profiles": profile_patch}}
    overwrite_delete_prefixes: list[str] = []
    if existing_collection_id:
        # Replace the complete old record atomically, but retain its key and all
        # existing profile associations (which the patch above disables).
        overwrite_delete_prefixes.append(
            f"persistent###mods###{target_game}###{existing_collection_id}"
        )
        logger.info(
            "Collection overwrite will replace the existing record in place and preserve profile associations: "
            "collection_id=%s preserved_profile_memberships=%d",
            existing_collection_id, previous_profile_memberships,
        )

    backup_path = Path(rollback_backup_path).expanduser().resolve() if rollback_backup_path else None
    rollback_temp_dir: Path | None = None
    if backup_path is None:
        if create_backup:
            backup_dir = default_backup_directory()
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path = backup_dir / f"Vortex_Pre_Collection_{now.strftime('%Y%m%d_%H%M%S')}.mvtbackup"
            suffix = 1
            while backup_path.exists():
                backup_path = backup_dir / f"Vortex_Pre_Collection_{now.strftime('%Y%m%d_%H%M%S')}_{suffix:02d}.mvtbackup"
                suffix += 1
        else:
            # The user may disable the persistent quick backup, but failed native
            # LevelDB writes still need a rollback point. Keep that safety snapshot
            # temporary and remove it only after a verified success/rollback.
            rollback_temp_dir = Path(tempfile.mkdtemp(prefix="mvtb-collection-rollback-"))
            backup_path = rollback_temp_dir / "Vortex_Collection_Rollback.mvtbackup"
        report_progress(0, 1, "Creating pre-write safety backup", "backup")
        try:
            create_manager_backup(
                "Vortex", root, backup_path, logger, include_mod_files=False,
                progress_callback=(
                    (lambda current, total, label, _unit="backup":
                     progress_callback(current, total, label, "backup"))
                    if progress_callback is not None else None
                ),
                cancel_check=cancel_check,
            )
        except Exception:
            if rollback_temp_dir is not None:
                shutil.rmtree(rollback_temp_dir, ignore_errors=True)
            raise
    else:
        if not backup_path.is_file():
            raise FileNotFoundError(f"Provided Vortex rollback backup does not exist: {backup_path}")
        report_progress(1, 1, "Pre-write rollback snapshot ready", "backup")
    if create_backup:
        logger.info("Pre-collection Vortex backup created: %s", backup_path)
    else:
        logger.info("Temporary rollback-only Vortex snapshot created (persistent backup disabled).")
    try:
        staging_root = _resolve_staging_folder(state, root, target_game)
        staging_folder = _collection_staging_target(staging_root, new_collection_id)
        old_staging_folder = (
            _collection_staging_target(staging_root, existing_collection_id)
            if existing_collection_id else None
        )
    except Exception:
        if rollback_temp_dir is not None:
            shutil.rmtree(rollback_temp_dir, ignore_errors=True)
        raise
    staging_folder_created = False
    database_write_attempted = False
    preserved_staging_container: Path | None = None
    preserved_old_staging_folder: Path | None = None
    try:
        # A native Collection has a persistent.mods entry just like a mod, and
        # Vortex reconciles its installationPath against the staging directory
        # on startup. Keep the previous Collection's staging folder aside until
        # the replacement database record has been written and read-back verified.
        staging_root.mkdir(parents=True, exist_ok=True)
        if old_staging_folder is not None and (old_staging_folder.exists() or old_staging_folder.is_symlink()):
            if old_staging_folder.is_symlink() or not old_staging_folder.is_dir():
                raise CollectionTransferError(
                    f"The existing Collection staging path is not a safe directory: {old_staging_folder}"
                )
            preserved_staging_container = Path(tempfile.mkdtemp(
                prefix=".mvtb-collection-overwrite-", dir=staging_root,
            ))
            preserved_old_staging_folder = preserved_staging_container / old_staging_folder.name
            os.replace(old_staging_folder, preserved_old_staging_folder)
            logger.info(
                "Preserved the previous Collection staging folder for rollback: %s",
                preserved_old_staging_folder,
            )
        staging_folder.mkdir()
        staging_folder_created = True
        bundled_root = staging_folder / "bundled"
        bundled_count = 0
        for member_ref, generated_name in bundle_folder_names_by_ref.items():
            source_folder = sidecar_mod_folders.get(member_ref)
            if source_folder is None or not source_folder.is_dir():
                continue
            destination_folder = bundled_root / generated_name
            destination_folder.parent.mkdir(parents=True, exist_ok=True)
            _copytree_cancellable(
                source_folder, destination_folder,
                progress_callback=progress_callback, cancel_check=cancel_check,
                label=f"Copying bundled mod {generated_name}",
            )
            bundled_count += 1
        collection_json_path = staging_folder / "collection.json"
        collection_json_path.write_text(
            json.dumps(sanitize_collection_value(native_collection_document), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        logger.info(
            "Created Vortex-native Collection staging layout: path=%s collection_json=%s bundled_members=%d",
            staging_folder, collection_json_path, bundled_count,
        )
        report_progress(0, 1, "Writing native Vortex Collection metadata", "database")
        database_write_attempted = True
        if overwrite_delete_prefixes:
            row_count = write_vortex_leveldb_cleanup(
                root, patch, overwrite_delete_prefixes, logger, db_factory=db_factory,
            )
        else:
            row_count = write_vortex_leveldb_patch(root, patch, logger, db_factory=db_factory)
        report_progress(1, 1, "Collection metadata written; verifying Vortex read-back", "database")
        verified = load_vortex_leveldb_state(root, logger, db_factory=db_factory)
        verify_mods = _mapping(_mapping(_mapping(verified.get("persistent")).get("mods")).get(target_game))
        if existing_collection_id:
            def find_enabled_overwrite_membership(node: Any) -> bool:
                if not isinstance(node, dict):
                    return False
                mod_state_value = node.get("modState")
                if isinstance(mod_state_value, dict) and existing_collection_id in mod_state_value:
                    if _mapping(mod_state_value.get(existing_collection_id)).get("enabled") is not False:
                        return True
                return any(
                    find_enabled_overwrite_membership(child)
                    for child in node.values() if isinstance(child, dict)
                )
            if find_enabled_overwrite_membership(
                _mapping(_mapping(verified.get("persistent")).get("profiles"))
            ):
                raise CollectionTransferError(
                    "Vortex read-back verification failed: an existing profile association was not retained disabled."
                )
        verify_profiles = _mapping(_mapping(verified.get("persistent")).get("profiles"))
        verify_profile: Any = verify_profiles
        for part in profile_location:
            verify_profile = _mapping(verify_profile).get(part)
        enabled = _mapping(_mapping(_mapping(verify_profile).get("modState")).get(new_collection_id)).get("enabled")
        actual = _mapping(verify_mods.get(new_collection_id))
        if not actual or len(actual.get("rules", [])) != len(new_rules) or enabled is not False:
            raise CollectionTransferError("Vortex read-back verification failed; Collection data or disabled initial state was not verified after the write.")
        if native_collection_rules_for_record:
            actual_collection_rules = _mapping(_mapping(actual.get("attributes")).get("collection")).get("modRules")
            actual_collection_rules = actual_collection_rules if isinstance(actual_collection_rules, list) else []
            if len(actual_collection_rules) != len(native_collection_rules_for_record) or any(
                expected not in actual_collection_rules for expected in native_collection_rules_for_record
            ):
                raise CollectionTransferError(
                    "Vortex read-back verification failed: collection-level before/after modRules were not fully stored."
                )
        for mod_key, expected_rules in native_mod_rule_expected.items():
            actual_mod_rules = _mapping(verify_mods.get(mod_key)).get("rules")
            actual_mod_rules = actual_mod_rules if isinstance(actual_mod_rules, list) else []
            if any(expected not in actual_mod_rules for expected in expected_rules):
                raise CollectionTransferError(
                    f"Vortex read-back verification failed for native mod rules on '{mod_key}'."
                )
        for destination_key, source_key in native_mod_rule_removed_checks:
            destination_rules = _mapping(verify_mods.get(destination_key)).get("rules")
            destination_rules = destination_rules if isinstance(destination_rules, list) else []
            source_record = _mapping(verify_mods.get(source_key))
            source_archive = str(source_record.get("archiveId") or _mapping(source_record.get("attributes")).get("archiveId") or "")
            for actual_rule in destination_rules:
                if not isinstance(actual_rule, dict) or _rule_type(actual_rule) not in order_rule_types:
                    continue
                if _rule_matches_target(actual_rule, source_key, source_record):
                    raise CollectionTransferError(
                        f"Vortex read-back verification found a stale reverse before/after rule on '{destination_key}' pointing to '{source_key}'."
                    )
    except Exception as operation_exc:
        logger.exception("Vortex Collection write/verification failed; restoring pre-transfer backup when available.")
        rollback_confirmed = False
        if backup_path and backup_path.is_file():
            try:
                from .backup_manager import restore_manager_backup
                restore_manager_backup(
                    backup_path, logger, create_safety_backup=False,
                    progress_callback=(
                        (lambda current, total, label, _unit="rollback":
                         progress_callback(current, total, label, "rollback"))
                        if progress_callback is not None else None
                    ),
                )
                rollback_confirmed = True
                if isinstance(operation_exc, OperationCancelled):
                    # The Collection worker also owns the general cancellation
                    # rollback path. Mark this completed restore to prevent a
                    # second full restore and duplicate progress sequence.
                    setattr(operation_exc, "rollback_restored", True)
                logger.warning("Pre-collection Vortex backup restored after failed Collection write.")
                if rollback_temp_dir is not None:
                    shutil.rmtree(rollback_temp_dir, ignore_errors=True)
            except Exception as rollback_exc:
                if isinstance(operation_exc, OperationCancelled):
                    setattr(operation_exc, "rollback_error", str(rollback_exc))
                logger.exception("Automatic Collection write rollback failed; the pre-transfer backup remains at %s", backup_path)
                if rollback_temp_dir is not None:
                    logger.error("Preserved temporary rollback snapshot for manual recovery: %s", backup_path)
        safe_to_restore_staging = not database_write_attempted or rollback_confirmed
        if safe_to_restore_staging:
            try:
                resolved_root = staging_root.expanduser().resolve()
                resolved_folder = staging_folder.expanduser().resolve()
                resolved_folder.relative_to(resolved_root)
                if staging_folder.exists():
                    if staging_folder.is_symlink() or not staging_folder.is_dir():
                        raise ValueError(f"Refusing to remove unsafe staging path: {staging_folder}")
                    shutil.rmtree(resolved_folder)
                    logger.info("Removed failed replacement Collection staging folder: %s", resolved_folder)
                if (preserved_old_staging_folder is not None
                        and preserved_old_staging_folder.exists() and old_staging_folder is not None):
                    os.replace(preserved_old_staging_folder, old_staging_folder)
                    logger.info("Restored previous Collection staging folder: %s", old_staging_folder)
                if preserved_staging_container is not None:
                    shutil.rmtree(preserved_staging_container, ignore_errors=True)
            except (OSError, ValueError):
                logger.exception(
                    "Could not fully restore the previous Collection staging folder; preserved backup=%s",
                    preserved_old_staging_folder or preserved_staging_container,
                )
        else:
            # Keep both the replacement placeholder and the preserved previous
            # folder when the DB rollback could not be verified. Both are needed
            # for manual recovery; never destroy the only known-good old payload.
            logger.warning(
                "Vortex Collection rollback was not verified; retained old staging data at %s and "
                "replacement placeholder at %s",
                preserved_old_staging_folder or preserved_staging_container, staging_folder,
            )
        raise
    if preserved_staging_container is not None:
        try:
            shutil.rmtree(preserved_staging_container)
            logger.info("Removed preserved old Collection staging data after verified overwrite: %s", preserved_staging_container)
        except OSError:
            logger.warning(
                "New Collection is verified, but old Collection staging data could not be cleaned up: %s",
                preserved_staging_container,
            )
    if rollback_temp_dir is not None:
        shutil.rmtree(rollback_temp_dir, ignore_errors=True)
    report_progress(1, 1, "Vortex Collection verified", "complete")
    logger.info("Vortex Collection created and verified: id=%s membership_rules=%d native_mod_rules=%d before_after_seen=%d before_after_applied=%d before_after_already_present=%d before_after_cycle_skipped=%d before_after_unresolved=%d profile=%s database_rows=%d",
                new_collection_id, len(new_rules), sum(len(items) for items in native_mod_rule_expected.values()),
                native_order_rule_seen, native_order_rule_applied, native_order_rule_already_present,
                native_order_rule_cycle_skipped,
                sum(1 for item in native_mod_rule_unresolved if "before" in item.casefold() or "after" in item.casefold()),
                profile_id, row_count)
    required_count = sum(1 for item in new_rules if _collection_dependency_kind(item) == "requires")
    recommended_count = sum(1 for item in new_rules if _collection_dependency_kind(item) == "recommends")
    return {"collectionId": new_collection_id, "collectionName": name,
            "overwrittenCollectionId": existing_collection_id, "overwritten": bool(existing_collection_id),
            "rules": len(new_rules),
            "requiredRules": required_count, "recommendedRules": recommended_count,
            "matchedDownloads": sum(1 for archive_id, _download, _record in target_by_mod_ref.values() if archive_id),
            "linkedInstalledMods": len(target_installed_mod_key_by_ref),
            "bundledMembers": len(bundle_folder_names_by_ref),
            "portableOnlyMembers": sum(1 for ref, (archive_id, _download, _record) in target_by_mod_ref.items()
                                        if not archive_id and ref not in target_installed_mod_key_by_ref
                                        and ref not in bundle_folder_names_by_ref),
            "modMatchingRows": deepcopy(matching_context.rows),
            "modMatchingResolved": sum(1 for item in matching_diagnostics if item.get("resolved")),
            "modMatchingDiagnostics": deepcopy(matching_diagnostics),
            "nativeModRulesApplied": sum(len(items) for items in native_mod_rule_expected.values()),
            "nativeModRulesPreserved": len(native_collection_rules_for_record),
            "nativeModRulesUnresolved": native_mod_rule_unresolved,
            "nativeModRulesExternalEndpointSkipped": len(native_mod_rule_external),
            "nativeModRulesExternalEndpointDetails": native_mod_rule_external,
            "nativeModRulesDeferred": native_mod_rule_deferred,
            "loadOrderRulesDeferredUntilInstall": sum(
                1 for item in native_mod_rule_deferred
                if any(kind in item.casefold() for kind in ("before", "after", "load_before", "load_after", "loadbefore", "loadafter"))
            ),
            "loadOrderRulesPreservedInCollection": preserved_collection_order_rules,
            "loadOrderRulesSeen": native_order_rule_seen,
            "loadOrderRulesApplied": native_order_rule_applied,
            "loadOrderRulesAlreadyPresent": native_order_rule_already_present,
            "loadOrderRulesReplaced": native_order_rule_removed,
            "loadOrderRulesCycleSkipped": native_order_rule_cycle_skipped,
            "loadOrderRulesUnresolved": sum(1 for item in native_mod_rule_unresolved if "before" in item.casefold() or "after" in item.casefold()),
            "profileId": profile_id,
            "stagingPlaceholder": str(staging_folder),
            "backupPath": str(backup_path) if backup_path and create_backup else None,
            "integrity": inspection.get("integrity")}



def import_bundle_to_vortex_profile(bundle_path: str | Path, user_data: str | Path,
                                    game_id: str, profile_name: str,
                                    logger: logging.Logger, *,
                                    include_mod_files: bool = False,
                                    sidecar_path: str | Path | None = None,
                                    selection: dict[str, bool] | None = None,
                                    matching_rows: list[list[str]] | None = None,
                                    db_factory: Callable[..., Any] | None = None,
                                    progress_callback: Callable[[int, int, str, str], None] | None = None,
                                    cancel_check: Callable[[], None] | None = None,
                                    temporary_parent: str | Path | None = None) -> dict[str, Any]:
    """Create a native Vortex profile directly from an exported .mvtb package.

    When the optional sidecar is selected, its installed mod folders are safely
    extracted into a temporary MO2-compatible source root and consumed by the
    same verified LevelDB profile writer used by the main profile migration.
    """
    bundle = Path(bundle_path).expanduser().resolve()
    inspection = inspect_bundle(bundle, logger)
    name = str(profile_name or "").strip()
    if not name:
        raise CollectionTransferError("Enter a name for the new Vortex profile.")
    root = resolve_vortex_user_data_folder(user_data)
    temp_parent = Path(temporary_parent).expanduser().resolve() if temporary_parent is not None else None
    if temp_parent is not None and not temp_parent.is_dir():
        raise FileNotFoundError(f"Vortex Collection temporary extraction parent is unavailable: {temp_parent}")
    with tempfile.TemporaryDirectory(
        prefix="mvtb-vortex-profile-import-", dir=str(temp_parent) if temp_parent is not None else None,
    ) as temporary:
        source_instance = Path(temporary) / "source-instance"
        (source_instance / "mods").mkdir(parents=True)
        (source_instance / "profiles").mkdir()
        extracted: dict[str, Any] | None = None
        if include_mod_files:
            selected_sidecar = Path(sidecar_path).expanduser() if sidecar_path else collection_mod_archive_for_bundle(bundle)
            from .bundle import read_bundle_contents
            from .vortex_direct import plan_collection_vortex_mod_file_refs
            collection_manifest, _bundle_extras = read_bundle_contents(bundle)
            collection_members, _collection_records = _extract_profile_members(collection_manifest)
            needed_mod_refs = plan_collection_vortex_mod_file_refs(
                collection_manifest, collection_members, root, game_id, logger,
                matching_rows=matching_rows, db_factory=db_factory, selection=selection,
            )
            extracted = extract_collection_mod_files_archive(
                bundle, selected_sidecar, source_instance, logger,
                progress_callback=progress_callback, cancel_check=cancel_check,
                include_mod_refs=needed_mod_refs,
            )
        from .vortex_direct import migrate_mo2_profile_to_vortex_direct_db
        result = migrate_mo2_profile_to_vortex_direct_db(
            bundle, source_instance, root, name, game_id, logger,
            include_mod_files=include_mod_files,
            db_factory=db_factory,
            progress_callback=progress_callback,
            selection=selection,
            matching_rows=matching_rows,
            required_managers=("Vortex",),
            cancel_check=cancel_check,
        )
    result["operation"] = "collection_bundle_to_vortex_profile"
    result["bundleIntegrity"] = inspection.get("integrity")
    result["modFilesArchive"] = extracted.get("integrity") if extracted else "not-selected"
    result["modFilesArchiveStats"] = {
        "mods": len(extracted.get("mods", [])),
        "files": extracted.get("filesIncluded", 0),
        "bytes": extracted.get("bytesExtracted", 0),
    } if extracted else None
    logger.info("Collection package imported as native Vortex profile: name=%s mods=%s mod_files=%s",
                name, result.get("modsInProfile", 0), include_mod_files)
    return result

def _extract_profile(manifest: dict[str, Any]) -> dict[str, Any]:
    profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
    return next((item for item in profiles if isinstance(item, dict)), {})


def transfer_collection(*args: Any, **kwargs: Any) -> Any:
    """Compatibility dispatcher retained for the reserved pre-v0.5.55 API."""
    operation = kwargs.pop("operation", None)
    if operation == "export":
        return export_vortex_collection_bundle(*args, **kwargs)
    if operation == "create":
        return create_vortex_collection_from_bundle(*args, **kwargs)
    raise CollectionTransferError("Specify operation='export' or operation='create'.")
