"""Vortex Collection adapters for the Mod Manager Toolkit.

The adapter keeps Vortex collection rules as first-class data in the MVTB
manifest.  It intentionally does not guess installer/FOMOD selections from
Vortex's ``installMode`` marker (for example ``"choices"``).
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import base64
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
import stat
import subprocess
import tempfile
import threading
import time
import zipfile
from typing import Any, Callable, Iterable

from . import __version__
from .bundle import BundleError, create_bundle, inspect_bundle, read_bundle_contents
from .companion import _manifest_base, _enrich_preserved_vortex_rule_references
from .export_sanitization import strip_local_vortex_mod_keys, sanitize_portable_collection_export
from .game_identity import mod_nexus_domain, vortex_mod_nexus_domain
from .selection import DEFAULT_SELECTION, filter_vortex_mod_rules, is_deactivated_profile_member, normalize_selection
from .worker_runtime import OperationCancelled
from .vortex_leveldb import (
    load_vortex_leveldb_state, load_vortex_leveldb_discovery_state,
    parse_flat_dict, write_vortex_leveldb_patch, write_vortex_leveldb_cleanup,
)
from .vortex_files import (
    VortexStateFile, load_vortex_state, discover_vortex_state_file, resolve_vortex_user_data_folder,
    is_vortex_user_data_folder, _safe_vortex_download_metadata, _pick, missing_nexus_credits, public_mod_credits,
    known_uploader_ids,
    _vortex_category_catalog_for_game, vortex_category_name,
    build_vortex_archive_size_inventory,
)
from .privacy import safe_relative_install_path, sanitize_collection_value
from .logging_setup import mod_issue_group_extra
from .localization import translate_source_text as _tr_source
from .plugin_dependencies import scan_mod_plugin_masters, annotate_plugin_master_targets
from .order_evidence import (
    build_priority_overlap_evidence, log_order_pair_decision, log_order_scan_summary,
)
from .profile_rule_support import build_profile_rule_enforcement_status
from .vortex_order_rules import (
    ORDER_RULE_STORAGE_GLOBAL, global_order_rule_notice, global_order_rule_warning, replace_global_order_rules,
)
from .mod_matching import ModMatchingContext
from .vortex_collection_archive import (
    mark_unused_archives_optional, member_domain, members_for_vortex, own_archives, remove_archives,
    write_collection_archive,
)
from .source_metadata import chosen_website, is_nexus_url
from .user_notifications import user_note

COLLECTION_TRANSFER_RESERVED = False
COLLECTION_TRANSFER_IMPLEMENTED = True


class CollectionTransferError(RuntimeError):
    """Raised when a collection cannot be converted without losing required data."""


# MMT's own texts for members without a download page; the curator of a Collection did not write them.
_MANUAL_INSTALL = "Download and install this mod manually."
_MANUAL_WITHOUT_NEXUS_IDS = "Download and install this mod manually; the source has no complete Nexus mod/file identity."
_MANUAL_WITHOUT_SOURCE = "Install this mod manually; no external download source was supplied."


def _drop_generic_instructions(data: Any) -> None:
    """Vortex lists the instructions of installed members too, where MMT's own text only misleads."""
    if isinstance(data, dict) and data.get("instructions") in (
            _MANUAL_INSTALL, _MANUAL_WITHOUT_NEXUS_IDS, _MANUAL_WITHOUT_SOURCE):
        del data["instructions"]


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def build_profile_scoped_relationship_feature(
    existing_feature: Any,
    collection_id: str,
    collection_name: str,
    rules: list[dict[str, Any]],
) -> dict[str, Any]:
    """Merge one Collection's MMT-only relationship layer into profile features.

    This data is intentionally outside Vortex's ICollection.modRules and
    persistent.mods[].rules stores. The native Vortex sorter does not currently
    consume the profile feature; it is retained for MMT's profile-aware
    extension/core integration without changing any other Vortex profile.
    """
    collection_key = str(collection_id or "").strip()
    if not collection_key:
        raise ValueError("A stable Vortex Collection ID is required for profile-scoped relationship storage.")
    feature = deepcopy(_mapping(existing_feature))
    collections = deepcopy(_mapping(feature.get("collections")))
    collections[collection_key] = {
        "collectionId": collection_key,
        "collectionName": str(collection_name or collection_key),
        "schemaVersion": 2,
        "source": "native-vortex-collection-import",
        "rules": deepcopy([item for item in rules if isinstance(item, dict)]),
    }
    # Schema 2 adds an explicit portable reference for each endpoint. Keep
    # existing Collection entries intact so profiles written by earlier MMT
    # versions remain available for later migration/read-back.
    feature["schemaVersion"] = 2
    feature["collections"] = collections
    return sanitize_collection_value(feature)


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


def _exact_version_match(version: Any) -> str | None:
    """Return the version as the source wrote it, unless Vortex would read that text as a range.

    Vortex shows this text for a mod that is not installed yet, so "13" must not become "13.0.0".
    """
    text = str(version or "").strip()
    if text and not re.search(r"[\s*<>=~^|+]|(?:^|\.)[xX](?:\.|$)|^v\d+\.\d+\.\d+-", text):
        return text
    return _vortex_coerce_to_semver(text) or _vortex_coerce_to_semver(text.removeprefix("v"))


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
        # ensure_mod_managers_closed here: that would run the same process
        # enumeration twice for every scan.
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
                                       collection_attributes: dict[str, Any],
                                       category_name: str = "") -> dict[str, Any] | None:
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
    website = chosen_website(attrs) if not configured_source.get("url") else None
    homepage = website or homepage
    valid_homepage = isinstance(homepage, str)
    if not source_type and website:
        source_type = "browse"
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
                source.setdefault("instructions", _MANUAL_WITHOUT_NEXUS_IDS)
        else:
            source["modId"] = int(mod_id)
            source["fileId"] = int(file_id)
    if source_type in {"browse", "direct"} and not source.get("url"):
        source_type = "manual"
        source["type"] = "manual"
        source.setdefault("instructions", _MANUAL_INSTALL)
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
            "type": str(source_mod_record.get("type") or ""),
            "category": category_name or None,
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
        source["instructions"] = _MANUAL_INSTALL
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
    """Return the phase from the current Vortex collection-rule schema."""
    value = rule.get("phase", 0)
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
                             *, profile_override: dict[str, Any] | None = None,
                             source_root: str | Path | None = None) -> dict[str, Any]:
    chosen = normalize_selection(selection)
    archive_hash_snapshot: VortexStateFile | None = None
    if chosen.get("archive", True) and (
            chosen.get("calculate_archive_file_hash") or chosen.get("calculate_archive_file_size", True)
    ) and source_root is not None:
        resolved_root = resolve_vortex_user_data_folder(Path(source_root).expanduser())
        archive_hash_snapshot = VortexStateFile(
            path=resolved_root / "state.v2", root=resolved_root, kind="live",
            modified_at=datetime.now(timezone.utc), age_seconds=0.0,
        )
    game_id = str(collection["gameId"])
    attrs = _mapping(collection.get("attributes"))
    name = str(profile_override.get("name") if profile_override else attrs.get("name") or collection.get("name") or "Vortex Collection")
    metadata = _mapping(attrs.get("metadata"))
    domain = _game_domain(game_id, metadata)
    manifest = _manifest_base(domain, domain, "vortex", name,
                              "Vortex Collection converted to the Mod Manager Toolkit profile data format.")
    # The source Collection record key and source revision are local Vortex
    # metadata. The collection's portable version is already stored in the
    # collection extension, while the target receives a new local ID.
    install_mode = _mapping(_mapping(attrs.get("collection")).get("installMode"))
    uploader_ids = known_uploader_ids(state.get("persistent"))
    raw_rules = collection.get("rules") if isinstance(collection.get("rules"), list) else []
    preserved_raw_rules = sanitize_collection_value(raw_rules) if chosen["mod_rules"] else []
    if chosen["mod_rules"] and not chosen["fomod"]:
        # FOMOD/install-option selection also governs rule-level install specs;
        # otherwise those fields would leak through the raw rules payload even
        # while the dedicated FOMOD export switch was off.
        for preserved in preserved_raw_rules:
            if not isinstance(preserved, dict):
                continue
            for field in ("installerChoices", "fileList", "patches", "mvtbFomodPlusData"):
                preserved.pop(field, None)
            extra = _mapping(preserved.get("extra"))
            for field in ("patches", "mvtbFomodPlusData"):
                extra.pop(field, None)
            if extra:
                preserved["extra"] = extra
            else:
                preserved.pop("extra", None)
    category_catalog = _vortex_category_catalog_for_game(
        _mapping(state.get("persistent")), game_id, _game_domain(game_id), logger)[0]
    collection_attributes = _mapping(attrs.get("collection"))
    preserved_native_mod_rules = filter_vortex_mod_rules(
        sanitize_collection_value(collection_attributes.get("modRules"))
        if isinstance(collection_attributes.get("modRules"), list) else [],
        chosen,
    )
    preserved_native_collection = (
        sanitize_collection_value(collection_attributes.get("nativeCollection"))
        if isinstance(collection_attributes.get("nativeCollection"), dict) else None
    )
    collection_ext = {
        "name": str(attrs.get("name") or name),
        "version": attrs.get("version"),
        # Local creator/uploader fields can identify the Windows/Vortex user.
        # Collection semantics do not depend on them, so exports use anonymous values.
        "author": "Anonymous",
        "uploader": "Anonymous",
        "recommendNewProfile": attrs.get("recommendNewProfile"),
        "installMode": sanitize_collection_value(install_mode) if chosen["fomod"] else {},
        "rules": preserved_raw_rules,
        # Vortex stores collection-to-collection-member ordering constraints
        # separately from the required/recommended membership rules.
        "nativeModRules": preserved_native_mod_rules,
        **({"nativeCollection": preserved_native_collection}
           if preserved_native_collection is not None else {}),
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
        metadata_archive_name = str(_download_filename(download) or attrs_mod.get("fileName") or ref.get("fileName") or "").strip()
        # A local Vortex mod key is not an archive filename. Only retain the
        # old reference-id fallback for Collection rules that did not resolve
        # to an installed mod record.
        if not metadata_archive_name and not source_mod_record:
            metadata_archive_name = str(ref.get("id") or "").strip()
        metadata_archive_name = Path(metadata_archive_name.replace("\\", "/")).name if metadata_archive_name else ""
        archive_file_metadata: dict[str, Any] = {
            "fileName": metadata_archive_name or None,
            "sizeBytes": None,
            "sourcePath": None,
        }
        archive_hash = (attrs_mod.get("archiveHash") or download.get("archiveHash")
                        or _mapping(_mapping(download.get("modInfo")).get("meta")).get("archiveHash"))
        resolved_archive = None
        archive_stat = None
        should_resolve_archive = bool(
            chosen.get("archive", True) and source_root is not None
            and (chosen.get("calculate_archive_file_size", True) or chosen.get("calculate_archive_file_hash"))
        )
        if should_resolve_archive:
            try:
                from .vortex_files import _resolve_vortex_download_archive
                resolver_mod = source_mod_record or {"attributes": attrs_mod, "archiveId": archive_id}
                resolved_archive, _archive_resolution = _resolve_vortex_download_archive(
                    state, resolver_mod, download, archive_hash_snapshot, game_id,
                )
                if resolved_archive is not None and resolved_archive.is_file() and not resolved_archive.is_symlink():
                    archive_stat = resolved_archive.stat()
                    # Name and size are taken atomically from the same concrete
                    # local archive. Never pair a stale metadata filename with
                    # the size of a differently named localPath file.
                    archive_file_metadata.update({
                        "fileName": resolved_archive.name,
                        "sourcePath": str(resolved_archive),
                    })
                    if chosen.get("calculate_archive_file_size", True):
                        archive_file_metadata["sizeBytes"] = int(archive_stat.st_size)
            except (OSError, RuntimeError, ValueError) as exc:
                logger.warning("Could not read archive file metadata for Collection member %s (%s): %s", metadata_archive_name or rule_index, metadata_archive_name, exc)
        archive_name = str(archive_file_metadata.get("fileName") or "")
        archive_file_size = archive_file_metadata.get("sizeBytes")
        if chosen.get("archive", True) and chosen.get("calculate_archive_file_hash") and resolved_archive is not None and archive_stat is not None:
            try:
                from .wabbajack import xxhash64_file_base64
                archive_hash = xxhash64_file_base64(resolved_archive)
                logger.info("Calculated Wabbajack-compatible archive hash for Collection export: archive=%s", resolved_archive.name)
            except (OSError, RuntimeError, ValueError) as exc:
                logger.warning("Could not calculate archive hash for Collection member %s (%s): %s", archive_name or rule_index, archive_name, exc)
        display_name = str(
            attrs_mod.get("customFileName") or attrs_mod.get("modName") or attrs_mod.get("name")
            or source_mod_record.get("name") or ref.get("idHint")
            or (Path(archive_name).stem if archive_name else f"Collection mod {ordinal}")
        ).strip()
        mod_ref = f"vortex-collection-rule-{rule_index:04d}-{_safe_id(display_name, 'mod')}"
        other_game = vortex_mod_nexus_domain(game_id, attrs_mod.get("modId"), attrs_mod, download)
        identifiers: dict[str, Any] = {"nexusModId": attrs_mod.get("modId"), "nexusFileId": attrs_mod.get("fileId"),
                                       **({"nexusGameDomain": other_game} if other_game else {}), "other": {}}
        version = (attrs_mod.get("version")
                   or _mapping(_mapping(download.get("modInfo")).get("meta")).get("fileVersion")
                   or ref.get("version"))
        categories = []
        category_name = ""
        if chosen["categories"] and attrs_mod.get("category") is not None:
            category_name = str(attrs_mod.get("categoryName")
                                or vortex_category_name(attrs_mod.get("category"), category_catalog))
            categories.append({"id": attrs_mod.get("category"), "name": category_name or None, "source": "vortex"})
        fomod_value = install_mode.get(display_name)
        rule_extra = _mapping(rule.get("extra"))
        raw_saved_installer_choices = (
            attrs_mod.get("installerChoices")
            or rule.get("installerChoices")
            or rule_extra.get("installerChoices")
        )
        preserved_mmt_fomod_plus = (
            attrs_mod.get("mvtbFomodPlusData")
            or rule_extra.get("mvtbFomodPlusData")
            or rule.get("mvtbFomodPlusData")
        )
        fomod = None
        if chosen["fomod"] and raw_saved_installer_choices not in (None, {}, []):
            from .vortex_files import _normalize_installer_choices
            fomod = _normalize_installer_choices(
                raw_saved_installer_choices, "vortex_collection_rule",
                {"status": "not_checked", "source": "collection_rule_installerChoices"},
            )
        if chosen["fomod"] and fomod is None and fomod_value is not None:
            # Vortex's installMode marker is opaque. Preserve it as evidence,
            # but never invent concrete selections from the marker alone.
            fomod = {"installerType": "unknown", "moduleConfigSha256": None,
                     "selectionState": "unknown", "selections": [],
                     "rawReference": {"vortexInstallMode": deepcopy(fomod_value)}}
        # Preserve native rule-level installerChoices for both native
        # Collections and profile-derived Collections. Vortex may store the
        # choices on the source mod, on rule.extra, or in the installSpec.
        install_spec: dict[str, Any] = {}
        if chosen["fomod"]:
            for field in ("installerChoices", "fileList", "patches"):
                value = attrs_mod.get(field)
                if value in (None, {}, []):
                    value = rule.get(field)
                if value in (None, {}, []):
                    value = rule_extra.get(field)
                if value not in (None, {}, []):
                    install_spec[field] = sanitize_collection_value(value, key=field)
            if isinstance(preserved_mmt_fomod_plus, dict):
                install_spec["mvtbFomodPlusData"] = sanitize_collection_value(
                    preserved_mmt_fomod_plus, key="mvtbFomodPlusData",
                )
        mod: dict[str, Any] = {
            "id": mod_ref,
            "name": display_name if chosen["mod_name"] else f"Vortex Collection Mod {ordinal}",
            "archive": ({"fileName": archive_name, "format": Path(archive_name).suffix.lstrip(".") or None,
                         "sha256": None, "sizeBytes": archive_file_size,
                         **({"hash": archive_hash, "hashAlgorithm": "xxHash64", "hashEncoding": "base64"}
                            if archive_hash else {}),
                         "includedInBundle": False, "relativePath": None} if chosen["archive"] and archive_name else None),
            "identifiers": identifiers if chosen["identifiers"] else {"nexusModId": None, "nexusFileId": None, "other": {}},
            "version": str(version) if chosen["version"] and version is not None else None,
            "categories": categories if chosen["categories"] else [],
            "modType": (source_mod_record.get("type") or attrs_mod.get("modType") or None) if chosen["mod_type"] else None,
            "source": None,
            "dependencies": [],
            "fomod": fomod,
            "pluginFiles": [], "fileOverrides": [], "notes": [],
            "extensions": {"vortex": {
                "archiveId": archive_id,
                "vortexModKey": source_mod_key,
                # The type decides where Vortex deploys the mod, e.g. the game root.
                "modTypeId": (source_mod_record.get("type") or None) if chosen["mod_type"] else None,
                # Per-mod before/after rules live on persistent.mods records,
                # not in the Collection membership rule array. Preserve them
                # independently so a Collection round-trip cannot silently
                # lose the active profile's load-order relationships.
                "modRules": filter_vortex_mod_rules(
                    sanitize_collection_value(
                        source_mod_record.get("rules") if isinstance(source_mod_record.get("rules"), list) else []
                    ),
                    chosen,
                ),
                "provenance": {
                    # Installation paths are only exported when the source
                    # record actually supplies one. Never substitute the
                    # local Vortex mod key as a pseudo-path.
                    "sourceInstallationPath": safe_relative_install_path(
                        source_mod_record.get("installationPath")
                    ) if chosen["mod_files"] and source_mod_record.get("installationPath") else None,
                },
                "collectionReference": sanitize_collection_value({
                    key: value for key, value in ref.items() if key != "mvtbSourceModKey"
                }),
                "collectionRuleIndex": rule_index,
                "collectionRuleType": rule_kind,
                "collectionRulePhase": _collection_rule_phase(rule),
                "collectionRuleIgnored": bool(rule.get("ignored", False)),
                "installSpec": install_spec,
                "downloadMetadata": _safe_vortex_download_metadata(download) if chosen["archive"] else {},
            }},
        }
        credits = public_mod_credits(attrs_mod, download)
        if credits.get("uploader") in uploader_ids:
            credits.setdefault("uploaderId", uploader_ids[credits["uploader"]])
        if credits:
            mod["metadata"] = credits
        if chosen["dependencies"]:
            _add_vortex_dependencies(mod, attrs_mod)
        if chosen["source"]:
            mod_id = identifiers.get("nexusModId")
            file_id = identifiers.get("nexusFileId")
            has_nexus_pair = (
                str(mod_id or "").isdigit() and int(mod_id or 0) > 0
                and str(file_id or "").isdigit() and int(file_id or 0) > 0
            )
            homepage = attrs_mod.get("homepage") or attrs_mod.get("url") or attrs_mod.get("website")
            valid_homepage = isinstance(homepage, str) and homepage.strip().startswith(("https://", "http://"))
            website = chosen_website(attrs_mod)
            source_kind = "website" if website else "nexus" if has_nexus_pair else "browse" if valid_homepage else "manual"
            source_value = {
                "kind": source_kind,
                "name": attrs_mod.get("source") if isinstance(attrs_mod.get("source"), str) else source_kind,
                # The Nexus page follows from the IDs; every other address would be lost.
                "url": website or (homepage.strip() if valid_homepage and (
                    source_kind != "nexus" or not is_nexus_url(homepage)) else None),
                "site": "nexusmods.com" if source_kind == "nexus" else None,
                "externalId": mod_id if source_kind == "nexus" else None,
            }
            mod["source"] = {key: value for key, value in source_value.items() if value not in (None, "")}
        mods.append(mod)
        rule_map.append({"ruleIndex": rule_index, "modRef": mod_ref})
        profile_member_enabled: bool | None = None
        if profile_override is not None:
            enabled_map = _mapping(profile_override.get("memberEnabledByRule"))
            stored_enabled = enabled_map.get(str(rule_index))
            if isinstance(stored_enabled, bool):
                profile_member_enabled = stored_enabled
        native_optional = rule_kind == "recommends" or profile_member_enabled is False
        native_mod = _vortex_collection_mod_from_member(
            state, game_id, source_mod_key, source_mod_record, download,
            display_name, version, native_optional,
            _collection_rule_phase(rule), _mapping(ref), collection_attributes, category_name,
        )
        if native_mod is not None:
            native_member_rows.append({
                "sourceModKey": source_mod_key,
                "sourceModRecord": deepcopy(source_mod_record),
                "modRef": mod_ref,
                "nativeMod": native_mod,
            })
        if chosen["profile_membership"]:
            # Collection recommendations remain disabled in a normal profile.
            # For a source Vortex profile, preserve the original enabled state
            # independently from the synthetic requires rule used to describe
            # its membership to Vortex Collections.
            if profile_member_enabled is not None:
                is_required = profile_member_enabled
            else:
                is_required = rule_kind == "requires" and not bool(rule.get("ignored", False))
            profile_entries.append({
                "modRef": mod_ref, "enabled": is_required if chosen["mod_status"] else None,
                **({} if chosen["mod_status"] else {"sourceEnabled": is_required}),
                "priority": ordinal * 10,
                "installPhase": _collection_rule_phase(rule),
                "separator": "Vortex Collection",
                **({"fomod": deepcopy(mods[-1].get("fomod"))}
                   if mods and isinstance(mods[-1].get("fomod"), dict) else {}),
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
    )
    generated_native_rules = filter_vortex_mod_rules(generated_native_rules, chosen)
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
    }
    # Collection rules have one canonical portable location: nativeModRules.
    native_collection_payload.pop("modRules", None)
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
        if (chosen["mod_rules"] or chosen["requires_recommends"]) else (0, 0, 0)
    )
    if chosen["mod_rules"] or chosen["requires_recommends"]:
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
    # This is an identifier inside this package, not the source Vortex
    # profile/collection key. One collection package contains one profile.
    profile_id = "profile-1"
    manifest["mods"] = mods
    manifest["profiles"] = [{
        "id": profile_id, "name": name, "manager": "vortex",
        "gameDomain": domain, "mods": profile_entries,
        "pluginOrder": [],
        "settings": {"iniTweaks": [], "conflictRules": [], "loadOrderRules": [], "tools": []},
        "extensions": {},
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
                           game_id: str, logger: logging.Logger,
                           source_mod_key: str = "") -> tuple[Path, str]:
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
    # The portable package may omit the source Vortex mod key. The relative
    # installation folder is retained only until the optional file sidecar is
    # built; otherwise recover the record from its portable Collection reference.
    mod_key = str(source_mod_key or vortex_ext.get("vortexModKey") or provenance.get("vortexModKey") or "")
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


def _rename_collection_7zip_root(
    executable: str, archive_path: Path, root_name: str, logger: logging.Logger,
    cancel_check: Callable[[], None] | None = None,
) -> None:
    """Rename the archive's top-level folder to the portable name ``mods``.

    MO2 commonly uses a folder named ``mods`` while Vortex staging roots may
    use the game ID (for example ``skyrimse``). 7-Zip reads the real folder
    directly, so no link to the user's mod files is ever created. The rename
    copies the already compressed data into a new ZIP next to the old one and
    therefore briefly needs free space for a second archive.
    """
    from .vortex_files import _archive_subprocess_kwargs

    archive_size = archive_path.stat().st_size
    free_bytes = shutil.disk_usage(archive_path.parent).free
    if free_bytes < archive_size + 64 * 1024 * 1024:
        raise OSError(
            "not enough free disk space to rename the archive's top-level folder "
            f"(required={_collection_format_bytes(archive_size)}, "
            f"free={_collection_format_bytes(free_bytes)})"
        )
    started = time.monotonic()
    # "--" keeps folder names starting with "-" or "@" from being parsed.
    process = subprocess.Popen(
        [str(executable), "rn", "-tzip", "-mcu=on", "-sccUTF-8", "-bd", "-y",
         str(archive_path), "--", root_name, "mods"],
        cwd=str(archive_path.parent), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        **_archive_subprocess_kwargs(),
    )
    try:
        while True:
            if cancel_check is not None:
                cancel_check()
            try:
                output, _unused = process.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() - started > 12 * 60 * 60:
                    raise TimeoutError("7-Zip folder rename exceeded the 12-hour safety timeout.")
    except BaseException:
        if process.poll() is None:
            process.kill()
        process.communicate()
        raise
    if process.returncode != 0:
        detail = (output or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"7-Zip folder rename failed with exit code {process.returncode}; output: {detail[-2000:]}"
        )
    logger.info(
        "Renamed the Collection archive's top-level folder with 7-Zip: %s -> mods; elapsed=%.1fs",
        root_name, time.monotonic() - started,
    )


def _collection_7zip_member_from_log_line(
    line: str, member_sizes: dict[str, int], root_name: str = "mods",
) -> tuple[str, int] | None:
    """Resolve a 7-Zip ``-bb1`` processed-file line to an inventory entry.

    7-Zip builds can render a relative ``mods\\...`` member or a fully-qualified
    ``...\\mods\\...`` path. Match the source folder (``root_name``) at any path
    boundary, then validate the exact normalized member against our inventory.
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
        r"(?i)(?:^|[\s\\/'\"=])((?:\./|\.\\)?" + re.escape(root_name) + r"[\\/].+?)\s*$",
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
    root_name: str = "mods",
) -> None:
    """Create the ZIP with 7-Zip and report live byte/file progress.

    ``-bsp1`` exposes 7-Zip's percentage stream. ``-bb1`` independently emits
    each processed file name; that second channel keeps the UI useful on
    Windows builds where the percentage stream is buffered or not forwarded to
    a redirected pipe. File records are resolved both as relative member paths
    and as full paths containing the source folder ``root_name``. Periodic log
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
                return  # the file it names is only found, not packed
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
            resolved = _collection_7zip_member_from_log_line(
                stripped, known_members, root_name,
            )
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
            if percent == 0 and files_completed == 0:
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
                if percent == 0 and files_completed == 0:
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
                # 7-Zip says nothing for minutes while it packs large files; the
                # running time shows that it is still working.
                minutes, seconds = divmod(int(now - started), 60)
                progress_callback(
                    processed_bytes, max(1, total_bytes), f"{label} \u00b7 {minutes}:{seconds:02d} min", "archive_create",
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
                                        source_mod_keys: dict[str, str] | None = None,
                                        progress_callback: Callable[[int, int, str, str], None] | None = None) -> dict[str, Any]:
    """Create one ZIP sidecar, preferring multithreaded 7-Zip when available.

    ``source_mod_keys`` maps the package's mod refs to the local Vortex mods.
    The package itself has neither these keys nor the folder names.

    7-Zip reads a UTF-8 list of already-validated paths relative to the parent
    of the source folder; a differently named top-level folder is renamed to
    ``mods`` inside the finished ZIP. It writes the same portable member layout as the Python fallback, without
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
    packed_folders: list[tuple[Path, str]] = []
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

    if not source_records:
        raise CollectionTransferError("The selected profile contains no mods to export: no mod is enabled in it. "
            "Disabled mods are exported only with \"Transfer Deactivated Mods\".")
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
                    (source_mod_keys or {}).get(mod_ref, ""),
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
                packed_folders.append((source_folder, folder_relative))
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
        try:
            from .vortex_files import _find_seven_zip_executable
            seven_zip = _find_seven_zip_executable()
        except Exception as exc:
            fallback_reason = f"7-Zip detection failed: {exc}"
        if not seven_zip:
            fallback_reason = fallback_reason or "7-Zip executable was not found"

        if seven_zip:
            try:
                # Read the real source folder directly: no link to the user's
                # mod files and no intermediate copy of the whole staging tree.
                working_directory = archive_source_root.parent
                source_root_name = archive_source_root.name
                if not source_root_name:
                    raise ValueError("the source mods folder is a drive root and has no folder name")
                # Resolving is slow on Windows (minutes for 200,000 files). Once
                # for each mod is enough: the listing leaves out links below it.
                for folder, folder_relative in packed_folders:
                    inside_root = folder.resolve().relative_to(archive_source_root).as_posix()
                    if inside_root.casefold() != folder_relative.casefold():
                        raise ValueError(f"source path cannot be represented with the portable archive name: {folder}")
                for file_path, member, _size in file_sources:
                    relative_inside_root = member.removeprefix("mods/")
                    if not file_path.as_posix().casefold().endswith(f"/{relative_inside_root}".casefold()):
                        raise ValueError(
                            f"source path cannot be represented with the portable archive name: {file_path}"
                        )
                    source_member = f"{source_root_name}/{relative_inside_root}"
                    if "\n" in source_member or "\r" in source_member:
                        raise ValueError("a source file path contains a newline and cannot be represented in a 7-Zip list file")
                    list_paths.append(source_member)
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
                    source_member.casefold(): size
                    for source_member, (_file_path, _member, size) in zip(list_paths, file_sources)
                }
                _run_collection_7zip_archive(
                    seven_zip, temporary, list_file, working_directory,
                    total_bytes, thread_count, report_progress, logger,
                    member_sizes=member_sizes, root_name=source_root_name,
                )
                if source_root_name != "mods":
                    _rename_collection_7zip_root(
                        seven_zip, temporary, source_root_name, logger,
                        # Reporting progress also raises on a pending cancel.
                        cancel_check=lambda: report_progress(
                            max(1, total_bytes), max(1, total_bytes),
                            _tr_source("Creating installed mod-files ZIP archive"), "archive_create",
                        ),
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
                logger.info("7-Zip Collection archive path failed; falling back to Python ZIP: %s", fallback_reason)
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

def _inventory_extracted_collection_tree(target_root: Path) -> dict[str, int]:
    """Return exact extracted relative file paths and sizes without following links."""
    import stat

    files: dict[str, int] = {}
    start = len(os.path.join(target_root, ""))
    pending = [str(target_root)]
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
                if stat.S_ISDIR(info.st_mode):
                    pending.append(entry.path)
                elif stat.S_ISREG(info.st_mode):
                    files[entry.path[start:].replace(os.sep, "/")] = max(0, int(info.st_size))
                else:
                    raise CollectionTransferError(
                        f"Extracted Collection archive created an unsupported filesystem entry: {entry.path}"
                    )
    return files


def bundle_with_mod_folders(
    bundle_path: str | Path, extracted: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Read a package and tell its Vortex mods which extracted folder is theirs.

    The package itself names no local folder of a Vortex mod; only the index of
    the mod-file archive does.
    """
    manifest, members = _bundle_parts(Path(bundle_path).expanduser().resolve())
    folders = {
        str(item.get("id")): str(item.get("folder"))
        for item in extracted.get("mods") or [] if isinstance(item, dict) and item.get("folder")
    }
    for record in manifest.get("mods") or []:
        vortex = _mapping(_mapping(record).get("extensions")).get("vortex")
        folder = safe_relative_install_path(folders.get(str(_mapping(record).get("id"))))
        if isinstance(vortex, dict) and folder:
            vortex["provenance"] = {**_mapping(vortex.get("provenance")), "sourceInstallationPath": folder}
    return manifest, members


def _check_archive_of_another_export(
    sidecar: Path, manifest: dict[str, Any], include_mod_refs: Any, logger: logging.Logger,
) -> None:
    """Accept the mod files of an earlier export for a package that has none of its own.

    The package then has no checksum of the archive. Its index names every mod,
    so it must have all mods that are needed, with the same ID and name.
    """
    try:
        with zipfile.ZipFile(sidecar) as archive:
            info = archive.getinfo("collection-mod-files.json")
            if info.file_size > 128 * 1024 * 1024:
                raise CollectionTransferError("The mod-file archive index is unexpectedly large.")
            index = json.loads(archive.read(info).decode("utf-8-sig"))
    except (zipfile.BadZipFile, KeyError, ValueError) as exc:
        raise CollectionTransferError(
            f"The selected file is not a mod-file archive of this program: {sidecar.name}") from exc
    packed = index.get("mods") if isinstance(index, dict) else None
    available = {(str(item.get("id")), str(item.get("name")).casefold())
                 for item in (packed if isinstance(packed, list) else []) if isinstance(item, dict)}
    wanted = None if include_mod_refs is None else {str(value) for value in include_mod_refs}
    needed = [record for record in manifest.get("mods") or [] if isinstance(record, dict) and record.get("id")
              and (wanted is None or str(record["id"]) in wanted)]
    missing = [str(record.get("name") or record["id"]) for record in needed
               if (str(record["id"]), str(record.get("name") or record["id"]).casefold()) not in available]
    if missing:
        raise CollectionTransferError(
            f"The Profile Data JSON was exported without mod files, and the selected archive {sidecar.name} does not "
            f"have all of its mods. Missing: {len(missing)} of {len(needed)} ({', '.join(missing[:5])}"
            f"{', \u2026' if len(missing) > 5 else ''}). Export the Collection again with its mod files.")
    logger.info("The Profile Data JSON was exported without mod files; the selected archive %s has all %d needed mods "
                "and is used. Every file is checked with the checksum inside the archive.", sidecar.name, len(needed))


def extract_collection_mod_files_archive(
    bundle_path: str | Path, sidecar_path: str | Path, destination: str | Path,
    logger: logging.Logger, *,
    progress_callback: Callable[[int, int, str, str], None] | None = None,
    cancel_check: Callable[[], None] | None = None,
    include_mod_refs: set[str] | list[str] | tuple[str, ...] | None = None,
    download_folders: list[str | Path] | tuple[str | Path, ...] = (),
) -> dict[str, Any]:
    """Verify and safely extract the optional mod-file sidecar to a temporary mods root.

    Mods whose original archive is in one of ``download_folders`` are unpacked from
    there; only the other files come from the sidecar. Several 7-Zip processes are
    preferred; Python zipfile remains the safe fallback if 7-Zip is unavailable. The
    package SHA-256, ZIP member CRCs, archive index, safe paths and exact extracted
    inventory are all checked.
    """
    bundle = Path(bundle_path).expanduser().resolve()
    sidecar = Path(sidecar_path).expanduser().resolve()
    inspection = inspect_bundle(bundle, logger)
    if not sidecar.is_file():
        raise FileNotFoundError(f"Collection mod-file archive not found: {sidecar}")
    manifest, _extras = _bundle_parts(bundle)
    metadata = _mapping(_mapping(manifest.get("extensions")).get("collectionModFiles"))
    if not metadata:
        _check_archive_of_another_export(sidecar, manifest, include_mod_refs, logger)
    else:
        expected_size = metadata.get("sizeBytes")
        if not isinstance(expected_size, int) or expected_size < 0:
            raise CollectionTransferError("The mod-file archive metadata is missing its exact byte size.")
        if sidecar.stat().st_size != expected_size:
            raise CollectionTransferError("The mod-file archive size does not match the selected .mvtb package.")

    def report_progress(current: int, total: int, label: str, unit: str = "mod_files") -> None:
        if progress_callback is not None:
            try:
                progress_callback(current, total, label, unit)
            except OperationCancelled:
                raise
            except Exception:
                logger.debug("Collection mod-file extraction progress callback failed", exc_info=True)

    report_progress(0, 1, "Verifying installed mod-files archive", "archive_verify")
    if metadata:
        expected_hash = str(metadata.get("sha256") or "").casefold()
        if len(expected_hash) != 64 or any(char not in "0123456789abcdef" for char in expected_hash):
            raise CollectionTransferError("The mod-file archive metadata is missing a valid SHA-256 digest.")
        digest = hashlib.sha256()
        verified_bytes = 0
        verification_total = max(1, sidecar.stat().st_size)
        with sidecar.open("rb") as stream:
            while True:
                if cancel_check is not None:
                    cancel_check()
                chunk = stream.read(16 * 1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                verified_bytes += len(chunk)
                report_progress(
                    verified_bytes, verification_total, "Verifying installed mod-files archive", "archive_verify")
        if digest.hexdigest().casefold() != expected_hash:
            raise CollectionTransferError("The mod-file archive SHA-256 does not match the selected .mvtb package.")
    report_progress(1, 1, "Installed mod-files archive verified", "archive_verify")

    target_root = Path(destination).expanduser().resolve()
    if target_root.exists() and any(target_root.iterdir()):
        raise CollectionTransferError(f"Collection extraction target is not empty: {target_root}")
    target_root.mkdir(parents=True, exist_ok=True)
    mods_root = target_root / "mods"
    expected_sizes: dict[str, int] = {}
    all_expected_sizes: dict[str, int] = {}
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
            expected_extract_bytes = max(1, sum(expected_sizes.values()))
            report_progress(
                0, expected_extract_bytes,
                _tr_source("Extracting installed mod-files ZIP archive"), "archive_extract",
            )

            from .mod_files_unpack import UnpackError, unpack_from_archives, unpack_mods_zip

            def report_bytes(done: int, label: str) -> None:
                current = max(0, min(done, expected_extract_bytes))
                report_progress(
                    current, expected_extract_bytes,
                    f"{label} \u00b7 {_collection_format_bytes(current)}/"
                    f"{_collection_format_bytes(expected_extract_bytes)}", "archive_extract")

            if not expected_sizes:
                logger.info("Collection sidecar extraction skipped: all selected mods already match installed mods")
            files_by_folder: dict[str, dict[str, tuple[int, int]]] = {}
            for member, size in expected_sizes.items():
                _mods, folder, relative = member.split("/", 2)
                files_by_folder.setdefault(folder, {})[relative] = (size, int(archive.getinfo(member).CRC))
            archive_names = {
                str(record.get("id")): Path(
                    str(_mapping(record.get("archive")).get("fileName") or "").replace("\\", "/")).name
                for record in manifest.get("mods") or [] if isinstance(record, dict)
            }
            from_archives = unpack_from_archives(
                files_by_folder,
                {str(item.get("folder") or ""): archive_names.get(str(item.get("id") or ""), "") for item in selected_mods},
                download_folders, mods_root, target_root.parent / "a", logger,
                report=lambda done: report_bytes(done, _tr_source("Extracting selected mod files")),
                cancel_check=cancel_check,
            ) if download_folders and files_by_folder else set()
            remaining = [member for member in expected_sizes if tuple(member.split("/", 2)[1:]) not in from_archives]
            extracted_bytes = sum(expected_sizes.values()) - sum(expected_sizes[member] for member in remaining)

            seven_zip = None
            if remaining:
                try:
                    from .vortex_files import _find_seven_zip_executable
                    seven_zip = _find_seven_zip_executable()
                except Exception:
                    logger.debug("Could not locate 7-Zip for Collection extraction; using Python fallback", exc_info=True)
            extraction_threads = 1
            extraction_engine = "python-zipfile" if remaining else "original-archives"
            if seven_zip:
                try:
                    extraction_threads = unpack_mods_zip(
                        seven_zip, sidecar, [archive.getinfo(member) for member in remaining], target_root,
                        target_root.parent / "z", logger,
                        report=lambda done: report_bytes(
                            extracted_bytes + done, _tr_source("Extracting installed mod-files ZIP archive")),
                        cancel_check=cancel_check,
                    )
                    extraction_engine = "7zip"
                    remaining = []
                except UnpackError as exc:
                    raise CollectionTransferError(
                        f"7-Zip could not extract the Collection mod-file archive ({exc})") from exc
                except OSError as exc:
                    # If 7-Zip cannot be launched at all, Python unpacks the files.
                    # A started 7-Zip process that reports archive/CRC errors is
                    # not silently bypassed.
                    logger.info("Could not start 7-Zip Collection extraction; using Python fallback: %s", exc)

            for member in remaining:
                from .bundle import _safe_member_name
                target = (target_root / Path(*Path(_safe_member_name(member)).parts)).resolve()
                try:
                    target.relative_to(target_root)
                except ValueError as exc:
                    raise CollectionTransferError(f"Unsafe extraction target: {member}") from exc
                target.parent.mkdir(parents=True, exist_ok=True)
                size = 0
                with archive.open(member, "r") as source, target.open("wb") as output:
                    while True:
                        if cancel_check is not None:
                            cancel_check()
                        chunk = source.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
                        size += len(chunk)
                        report_bytes(extracted_bytes + size, _tr_source(
                            "Extracting from installed mod-files ZIP archive: {filename}", filename=Path(member).name))
                if size != expected_sizes[member]:
                    raise CollectionTransferError(f"Extracted file size did not match the archive index: {member}")
                extracted_bytes += size
        mods_root.mkdir(parents=True, exist_ok=True)
        # Windows keeps the spelling of a folder that exists already.
        spelling = {member.casefold(): member for member in expected_sizes}
        actual_files = {
            spelling.get(member.casefold(), member): size
            for member, size in _inventory_extracted_collection_tree(target_root).items()
        }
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
        "filesFromOriginalArchives": len(from_archives),
        "integrity": "verified", "bundleIntegrity": inspection.get("integrity"),
        "extractionEngine": extraction_engine, "extractionThreads": extraction_threads,
    }


def collection_mod_archive_for_bundle(bundle_path: str | Path) -> Path:
    """Resolve the sidecar filename embedded in a bundle, falling back to the standard name."""
    bundle = Path(bundle_path).expanduser()
    # The Collection GUI calls this helper while it is constructing the
    # default *new* Profile Data JSON filename. At that point the file is expected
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
    """Convert Vortex's native collection.json into an integrity-protected JSON interchange package.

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
                [seven_zip, "l", "-slt", "-sccUTF-8", str(source_path)], capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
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
        other_game = mod_nexus_domain(domain, raw.get("domainName")) if mod_id else None
        identifiers = {"nexusModId": mod_id, "nexusFileId": file_id,
                       **({"nexusGameDomain": other_game} if other_game else {}), "other": {}}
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
        "extensions": {},
    }]
    manifest["extensions"] = {
        "transferSelection": normalize_selection(None),
        "desktopGui": {"activeOnly": False},
        "vortexCollection": deepcopy(collection_ext),
    }
    result = Path(output_bundle).expanduser().resolve()
    if result.suffix.casefold() == ".json":
        create_portable_collection_json(result, manifest, logger)
    else:
        create_bundle(result, manifest, logger=logger, text_format=True)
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
    fomod_enrichment_callback: Callable[[dict[str, Any]], str] | None = None,
    *,
    verify_fomod_archive: bool = False,
    reconstruct_fomod: bool = False,
    convert_vortex_fomod_to_mo2_plus: bool = False,
) -> dict[str, Any]:
    """Run the same original-archive FOMOD verification used by Profile Transfer.

    This is deliberately limited to Vortex-backed Collections. A portable
    MO2-source package does not have Vortex's local download database and
    therefore must not pretend that its archive verification used the same
    evidence.
    """
    if source_root is None:
        logger.warning(
            "Collection FOMOD enrichment was requested but no Vortex user-data folder is available; "
            "raw installerChoices are retained and archive conversion/reconstruction is skipped."
        )
        return {
            "enabled": True, "checkedModCount": 0, "archiveConfigFoundCount": 0,
            "archiveConfigMissingCount": 0, "archiveUnverifiedCount": 0,
            "reconstructedCount": 0, "mo2FomodPlusConversionCount": 0,
            "mo2FomodPlusConversionSkippedCount": 0,
            "skippedReason": "vortex_user_data_folder_unavailable",
        }

    from .vortex_files import (
        _find_installer_choices, _normalize_installer_choices,
        _run_fomod_archive_countercheck, _vortex_fomod_has_saved_selection,
        _vortex_has_saved_fomod_record,
    )

    root = resolve_vortex_user_data_folder(Path(source_root).expanduser())
    game_mods = _mapping(_mapping(_mapping(state.get("persistent")).get("mods")).get(game_id))
    records = manifest.get("mods") if isinstance(manifest.get("mods"), list) else []
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    source_record_keys: set[tuple[str, str]] = set()
    # The special no-record fallback is manager-wide, not Collection-member
    # scoped. A FOMOD record on another installed/disabled mod means the
    # source manager does have a FOMOD dataset and prevents a full Collection
    # archive sweep when only some members lack saved selections.
    source_manager_record_keys: set[str] = set()
    source_downloads = _mapping(_mapping(state.get("persistent")).get("downloads"))
    source_download_files = _mapping(source_downloads.get("files"))
    for source_mod_key, source_mod_value in game_mods.items():
        source_mod_obj = _mapping(source_mod_value)
        source_attrs = _mapping(source_mod_obj.get("attributes"))
        source_archive_id = str(source_mod_obj.get("archiveId") or source_attrs.get("archiveId") or "").strip()
        source_download = _mapping(source_download_files.get(source_archive_id)) if source_archive_id else {}
        raw_choice, _choice_source = _find_installer_choices({
            "mod": source_mod_obj,
            "download": source_download,
            "downloadInfo": _mapping(source_download.get("modInfo")),
            "downloadAttributes": _mapping(source_download.get("attributes")),
        })
        if _vortex_has_saved_fomod_record(source_mod_obj, raw_choice):
            source_manager_record_keys.add(str(source_mod_key))

    for record in records:
        if not isinstance(record, dict):
            continue
        vortex_ext = _mapping(_mapping(record.get("extensions")).get("vortex"))
        mod_key = str(vortex_ext.get("vortexModKey") or "").strip()
        source_mod = _mapping(game_mods.get(mod_key)) if mod_key else {}
        attrs = _mapping(source_mod.get("attributes"))

        # Record source FOMOD metadata before looking for a local archive. A
        # collection member can have valid saved choices even when its archive
        # is no longer downloaded on this machine; it still means that the
        # source dataset is not globally empty.
        install_spec = _mapping(vortex_ext.get("installSpec"))
        raw_fomod, _raw_fomod_source = _find_installer_choices(source_mod) if source_mod else (None, None)
        if raw_fomod in (None, {}, []):
            raw_fomod = install_spec.get("installerChoices")
        if raw_fomod in (None, {}, []):
            raw_fomod = attrs.get("fomod")
        preserved_mmt_plus = install_spec.get("mvtbFomodPlusData")
        source_record_mod = source_mod if source_mod else {"attributes": {}}
        source_record_attrs = source_record_mod.get("attributes") if isinstance(source_record_mod.get("attributes"), dict) else {}
        if isinstance(preserved_mmt_plus, dict):
            source_record_attrs = dict(source_record_attrs)
            source_record_attrs["mvtbFomodPlusData"] = preserved_mmt_plus
            source_record_mod = {**source_record_mod, "attributes": source_record_attrs}
        if _vortex_has_saved_fomod_record(source_record_mod, raw_fomod):
            source_record_keys.add((str(mod_key or record.get("id") or ""), str(record.get("id") or "")))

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

        # Saved choices were collected before archive resolution so source
        # dataset detection does not depend on download availability.
        archive_name = _download_filename(download) or str(attrs.get("fileName") or "")
        marker = (str(archive_id or ""), str(mod_key or record.get("id") or ""))
        if marker in seen:
            continue
        seen.add(marker)
        # For collection members that are downloads but not installed, the
        # download record itself remains sufficient for archive lookup.
        mod_for_check = deepcopy(source_mod) if source_mod else {
            "id": mod_key or str(record.get("id") or "collection-member"),
            "attributes": {},
        }
        mod_for_check_attributes = mod_for_check.get("attributes") if isinstance(mod_for_check.get("attributes"), dict) else {}
        mod_for_check["attributes"] = mod_for_check_attributes
        if archive_name and not mod_for_check_attributes.get("fileName"):
            mod_for_check_attributes["fileName"] = archive_name
        if raw_fomod not in (None, {}, []) and not mod_for_check_attributes.get("installerChoices"):
            mod_for_check_attributes["installerChoices"] = raw_fomod
        if isinstance(preserved_mmt_plus, dict):
            mod_for_check_attributes["mvtbFomodPlusData"] = deepcopy(preserved_mmt_plus)
        normalized_source_fomod = _normalize_installer_choices(
            raw_fomod, None, {"status": "not_checked", "source": "collection_source_data"},
        )
        saved_plus_payload = preserved_mmt_plus.get("payload") if isinstance(preserved_mmt_plus, dict) else None
        has_saved_record = _vortex_has_saved_fomod_record(mod_for_check, raw_fomod)
        source_selection_state = (
            normalized_source_fomod.get("selectionState")
            if isinstance(normalized_source_fomod, dict) and isinstance(raw_fomod, dict)
            else ("known" if isinstance(saved_plus_payload, dict) and isinstance(saved_plus_payload.get("steps"), list)
                  else "partial" if has_saved_record else None)
        )
        candidates.append({
            "record": record,
            "mod": mod_for_check,
            "download": download,
            "modId": mod_key or str(record.get("id") or archive_id),
            "name": str(record.get("name") or attrs.get("modName") or attrs.get("customFileName") or mod_key or archive_name or "Collection mod"),
            "archiveName": archive_name or None,
            "rawFomod": raw_fomod,
            "hasSavedFomodRecord": has_saved_record,
            "hasVortexSelection": _vortex_fomod_has_saved_selection(raw_fomod),
            "sourceSelectionState": source_selection_state,
            # Never persist a machine-local staging/install path in the
            # portable package. The FOMOD verifier only uses snapshot.root.
            "sourcePath": None,
        })

    source_record_count = len(source_manager_record_keys | {
        source_key for source_key, _record_key in source_record_keys
    })
    if verify_fomod_archive:
        selected_candidates = list(candidates)
        archive_scan_scope = "all_collection_archives_verify_enabled"
    elif source_record_count == 0:
        selected_candidates = list(candidates)
        archive_scan_scope = "all_collection_archives_no_source_fomod_records"
    else:
        selected_candidates = []
        for item in candidates:
            if convert_vortex_fomod_to_mo2_plus and item.get("hasVortexSelection"):
                selected_candidates.append(item)
                continue
            if (reconstruct_fomod and item.get("hasSavedFomodRecord")
                    and str(item.get("sourceSelectionState") or "").casefold() not in {"known", "complete"}):
                selected_candidates.append(item)
        archive_scan_scope = "source_fomod_records_only"

    logger.info(
        "Collection Vortex FOMOD archive-check scope: scope=%s source_records=%d candidates=%d verify=%s supplement=%s reconstruct=%s",
        archive_scan_scope, source_record_count, len(selected_candidates),
        bool(verify_fomod_archive), bool(convert_vortex_fomod_to_mo2_plus), bool(reconstruct_fomod),
    )

    snapshot = VortexStateFile(
        path=root / "state.v2", root=root, kind="live",
        modified_at=datetime.now(timezone.utc), age_seconds=0.0,
    )
    manifest_profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
    selected_profile_id = None
    if manifest_profiles and isinstance(manifest_profiles[0], dict):
        selected_profile_id = str(manifest_profiles[0].get("id") or "").strip() or None
    if selected_candidates:
        summary = _run_fomod_archive_countercheck(
            state, str(game_id), snapshot, selected_candidates, logger,
            progress_callback=progress_callback,
            fomod_enrichment_callback=fomod_enrichment_callback,
            selected_profile_id=selected_profile_id,
            reconstruct_automatically=bool(reconstruct_fomod),
            convert_to_mo2_plus=bool(convert_vortex_fomod_to_mo2_plus),
        )
    else:
        summary = {
            "enabled": True, "checkedModCount": 0, "archiveConfigFoundCount": 0,
            "archiveConfigMissingCount": 0, "archiveUnverifiedCount": 0,
            "reconstructedCount": 0, "mo2FomodPlusConversionCount": 0,
            "mo2FomodPlusConversionSkippedCount": 0,
            "reconstructionDecision": "not_required",
        }
    summary["scanScope"] = archive_scan_scope
    summary["sourceDatasetRecordCount"] = source_record_count
    summary["candidateModCount"] = len(selected_candidates)
    summary["verifyRequested"] = bool(verify_fomod_archive)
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

def _profile_data_json_output_path(output: str | Path) -> Path:
    """Validate the single supported Collection export extension."""
    path = Path(output).expanduser().resolve()
    if path.suffix.casefold() != ".json":
        raise CollectionTransferError("Collection exports are written as Profile Data JSON (.json).")
    return path


def create_portable_collection_json(
    output: str | Path,
    manifest: dict[str, Any],
    logger: logging.Logger,
    *,
    extra_files: dict[str, bytes] | None = None,
) -> Path:
    """Write a shareable Collection JSON after a final privacy scrub.

    This is deliberately separate from ``create_bundle``: internal Profile
    Transfer handoff bundles may need local provenance for freshness checks,
    while user-facing Collection/Profile Data JSON must not export it.
    """
    output_path = _profile_data_json_output_path(output)
    safe_manifest, safe_files, privacy_stats = sanitize_portable_collection_export(
        manifest, extra_files,
    )
    logger.info(
        "Portable Collection JSON privacy scrub completed: personal_fields=%d local_ids=%d "
        "local_paths=%d private_urls=%d source_choice_fingerprints=%d text_members=%d "
        "binary_members_preserved=%d game_setting_lines_removed=%d",
        privacy_stats.get("personalFieldsRemoved", 0),
        privacy_stats.get("localIdentifiersRemoved", 0),
        privacy_stats.get("localPathFieldsRemoved", 0),
        privacy_stats.get("urlsRemoved", 0),
        privacy_stats.get("sourceChoiceFingerprintsRemoved", 0),
        privacy_stats.get("textMembersScrubbed", 0),
        privacy_stats.get("binaryMembersPreserved", 0),
        privacy_stats.get("gameSettingLinesRemoved", 0),
    )
    return create_bundle(
        output_path, safe_manifest, extra_files=safe_files,
        logger=logger, text_format=True,
    )



def _wabbajack_archive_type(state: dict[str, Any]) -> str:
    raw = str(state.get("$type") or state.get("type") or "unknown")
    return raw.split(",", 1)[0].split("+", 1)[0].strip() or "unknown"


def _wabbajack_hash_is_valid(value: Any) -> bool:
    """Validate Wabbajack's canonical Base64-encoded 64-bit xxHash value."""
    if not isinstance(value, str):
        return False
    encoded = value
    if not encoded or encoded != encoded.strip():
        return False
    try:
        decoded = base64.b64decode(encoded, validate=True)
    except (ValueError, UnicodeEncodeError):
        return False
    return len(decoded) == 8 and base64.b64encode(decoded).decode("ascii") == encoded


def _wabbajack_sensitive_name(value: Any) -> bool:
    """Return whether a metadata key/header name commonly carries credentials."""
    folded = re.sub(r"[^a-z0-9]+", "_", str(value or "").casefold()).strip("_")
    tokens = {token for token in folded.split("_") if token}
    sensitive_tokens = {
        "authorization", "authentication", "auth", "cookie", "cookies",
        "password", "passwd", "token", "secret", "credential", "credentials",
        "apikey", "accesskey", "privatekey", "clientsecret", "sessionid", "signature", "sig",
    }
    if tokens & sensitive_tokens:
        return True
    if "api" in tokens and "key" in tokens:
        return True
    if "access" in tokens and "key" in tokens:
        return True
    if any(fragment in folded for fragment in (
        "accesskey", "apikey", "token", "secret", "password", "passwd",
        "signature", "authorization", "credential", "cookie",
    )):
        return True
    return folded in {"set_cookie", "proxy_authorization", "x_csrf_token"}


def _wabbajack_safe_url(value: Any) -> str | None:
    """Keep useful download query parameters but remove credentials and user-info."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = urlsplit(text)
        if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
            return None
        host = parsed.hostname
        if parsed.port:
            host = f"{host}:{parsed.port}"
        query = []
        for key, val in parse_qsl(parsed.query, keep_blank_values=True):
            if _wabbajack_sensitive_name(key):
                continue
            query.append((key, val))
        # Never preserve URL user-info, fragments, or credential-bearing query keys.
        return urlunsplit((parsed.scheme.casefold(), host, parsed.path, urlencode(query, doseq=True), ""))
    except (TypeError, ValueError):
        return None


def _wabbajack_safe_meta_text(raw: Any) -> str:
    """Preserve INI metadata while redacting secrets, unsafe URLs and local paths."""
    text = str(raw or "")
    if not text.strip():
        return ""
    safe_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith((";", "#", "[")) or "=" not in line:
            safe_lines.append(line)
            continue
        key, value = line.split("=", 1)
        folded = key.strip().casefold().replace("-", "_")
        value_text = value.strip()
        if _wabbajack_sensitive_name(key):
            safe_lines.append(f"{key}=<redacted>")
            continue
        if any(term in folded for term in ("localpath", "sourcepath", "userdata", "downloadpath", "installpath")):
            normalized = value_text.replace("\\", "/")
            if re.match(r"^[A-Za-z]:/", normalized) or normalized.startswith(("/", "//", "~/")):
                safe_lines.append(f"{key}=<local path omitted>")
                continue
        if "url" in folded and value_text:
            safe_url = _wabbajack_safe_url(value_text)
            safe_lines.append(f"{key}={safe_url if safe_url else '<unsafe URL omitted>'}")
            continue
        safe_lines.append(line)
    return "\n".join(safe_lines)


def _wabbajack_meta_fields(raw: Any) -> dict[str, str]:
    """Read safe scalar [General] values from Wabbajack Archive.Meta."""
    import configparser
    text = _wabbajack_safe_meta_text(raw)
    if not text.strip():
        return {}
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str.lower
    try:
        parser.read_string(text)
    except (configparser.Error, ValueError):
        return {}
    if not parser.has_section("General"):
        return {}
    result: dict[str, str] = {}
    for key, value in parser.items("General"):
        key = str(key).strip()
        if isinstance(value, str) and value.strip():
            result[key] = value.strip()
    return result


def _wabbajack_safe_state(state: Any) -> dict[str, Any]:
    """Preserve downloader metadata without leaking credentials or unsafe URLs."""
    def clean(value: Any, key: str = "") -> Any:
        folded = key.casefold()
        if _wabbajack_sensitive_name(key):
            return "<redacted>"
        if isinstance(value, dict):
            return {str(k): clean(v, str(k)) for k, v in value.items()}
        if folded in {"url", "downloadurl", "directurl", "sourceurl", "imageurl", "linkurl"} and isinstance(value, str):
            return _wabbajack_safe_url(value) or "<unsafe URL omitted>"
        if isinstance(value, list):
            if folded == "headers":
                safe_headers = []
                for item in value:
                    header = str(item)
                    name, separator, _header_value = header.partition(":")
                    if separator and _wabbajack_sensitive_name(name):
                        safe_headers.append(f"{name.strip()}: <redacted>")
                    else:
                        safe_headers.append(header)
                return safe_headers
            return [clean(item, key) for item in value]
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        return str(value)
    return clean(state) if isinstance(state, dict) else {}


def _wabbajack_archive_source(state: dict[str, Any], meta: dict[str, str]) -> dict[str, Any]:
    state_type = _wabbajack_archive_type(state)
    folded = state_type.casefold()
    is_nexus_downloader = folded == "nexusdownloader"
    mod_id = (
        state.get("ModID", state.get("ModId", meta.get("modid") or meta.get("mod_id")))
        if is_nexus_downloader else None
    )
    file_id = (
        state.get("FileID", state.get("FileId", meta.get("fileid") or meta.get("file_id")))
        if is_nexus_downloader else None
    )
    game = state.get("GameName", state.get("Game", state.get("game")))
    raw_url = state.get("Url", state.get("URL", state.get("url")))
    url = _wabbajack_safe_url(raw_url) or ""
    state_name = str(state.get("Name") or state.get("ModName") or meta.get("modname") or "").strip()
    version = str(state.get("Version") or state.get("FileVersion") or meta.get("version") or meta.get("fileversion") or "").strip()
    author = str(state.get("Author") or meta.get("author") or "").strip()
    if "gamefilesource" in folded or "gamefile" in folded or "creationclub" in folded:
        kind = "game-file"
    elif folded == "nexusdownloader":
        kind = "nexus"
    elif "google" in folded and "drive" in folded:
        kind = "google-drive"
    elif "wabbajackcdn" in folded or "cdn" in folded:
        kind = "wabbajack-cdn"
    elif "manual" in folded:
        kind = "manual"
    elif "http" in folded or "direct" in folded:
        kind = "direct"
    elif any(site in folded for site in ("mega", "mediafire", "moddb", "loverslab", "vectorplexus")):
        kind = "browse"
    else:
        kind = "unknown"
    reference: dict[str, Any] = {
        "kind": kind,
        "downloadStateType": state_type,
        "url": url or None,
        "nexusModId": mod_id,
        "nexusFileId": file_id,
        "game": str(game) if game not in (None, "") else None,
    }
    # Google Drive states expose an ID rather than a stable direct URL.
    drive_id = state.get("Id", state.get("ID", state.get("id")))
    if kind == "google-drive" and drive_id:
        reference["externalId"] = str(drive_id)
        reference["url"] = f"https://drive.google.com/uc?id={drive_id}&export=download"
    prompt = state.get("Prompt") or state.get("Instructions")
    if prompt:
        reference["instructions"] = str(prompt)
    if kind == "wabbajack-cdn" and url:
        reference["cdnIdentifier"] = url.rstrip("/").rsplit("/", 1)[-1]
        reference["protocol"] = "wabbajack-cdn-parts"
    return {
        "kind": kind, "stateType": state_type, "url": reference.get("url"),
        "modId": mod_id, "fileId": file_id, "game": reference.get("game"),
        "name": state_name, "version": version, "author": author,
        "reference": reference,
    }


def _wabbajack_inline_profile_and_mod_metadata(
    source_path: Path,
    directives: list[Any],
    logger: logging.Logger,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Read only profile text files and per-mod meta.ini files embedded as InlineFile members.

    Wabbajack stores InlineFile payloads in the .wabbajack ZIP under the exact
    SourceDataID member name.  We intentionally do not extract arbitrary files:
    only profiles/*/{plugins.txt,loadorder.txt,modlist.txt} and mods/*/meta.ini
    are read, each with a small size cap and its Wabbajack size/hash checked.
    """
    import configparser
    from .wabbajack import xxhash64_base64

    profile_files: dict[str, dict[str, Any]] = {}
    fomod_meta_files: list[dict[str, Any]] = []
    file_diagnostics: list[dict[str, Any]] = []
    wanted_profiles = {"plugins.txt": 4 * 1024 * 1024,
                       "loadorder.txt": 4 * 1024 * 1024,
                       "modlist.txt": 8 * 1024 * 1024}
    max_meta_ini = 4 * 1024 * 1024
    total_limit = 32 * 1024 * 1024
    total_read = 0

    def safe_target(value: Any) -> list[str] | None:
        text = str(value or "").replace("\\", "/").strip()
        if not text or text.startswith("/") or re.match(r"^[A-Za-z]:", text):
            return None
        parts = [part for part in text.split("/") if part not in {"", "."}]
        if not parts or any(part == ".." or ":" in part for part in parts):
            return None
        return parts

    try:
        with zipfile.ZipFile(source_path, "r") as archive:
            entries_by_casefold: dict[str, list[zipfile.ZipInfo]] = {}
            for entry in archive.infolist():
                if not entry.is_dir():
                    entries_by_casefold.setdefault(entry.filename.casefold(), []).append(entry)
            seen_targets: set[tuple[str, str]] = set()
            for directive_index, raw in enumerate(directives):
                if not isinstance(raw, dict):
                    continue
                directive_type = str(raw.get("$type") or raw.get("type") or "").split(",", 1)[0].split("+", 1)[0].casefold()
                if "inlinefile" not in directive_type:
                    continue
                parts = safe_target(raw.get("To"))
                if not parts:
                    continue
                kind = ""
                profile_name = ""
                target_name = ""
                mod_folder = ""
                if len(parts) == 3 and parts[0].casefold() == "profiles" and parts[2].casefold() in wanted_profiles:
                    kind = "profile"
                    profile_name = parts[1]
                    target_name = parts[2].casefold()
                    limit = wanted_profiles[target_name]
                    target_key = (profile_name.casefold(), target_name)
                elif len(parts) == 3 and parts[0].casefold() == "mods" and parts[2].casefold() == "meta.ini":
                    kind = "mod-meta-ini"
                    mod_folder = parts[1]
                    target_name = "meta.ini"
                    limit = max_meta_ini
                    target_key = (mod_folder.casefold(), target_name)
                else:
                    continue
                if target_key in seen_targets:
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "ambiguous_duplicate_target",
                    })
                    continue
                seen_targets.add(target_key)
                # Upstream Wabbajack marks RemappedInlineFile as non-deterministic:
                # its payload is rewritten during installation. The raw ZIP member
                # must therefore not be treated as final profile state or FOMOD Plus.
                if directive_type == "remappedinlinefile":
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts),
                        "state": "non_deterministic_remapped_inline_file",
                    })
                    continue
                raw_source_id = raw.get("SourceDataID")
                if raw_source_id in (None, ""):
                    raw_source_id = raw.get("SourceDataId")
                if raw_source_id in (None, ""):
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "missing_source_data_id",
                    })
                    continue
                if not isinstance(raw_source_id, str) or raw_source_id != raw_source_id.strip():
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "invalid_source_data_id",
                    })
                    continue
                source_id = raw_source_id
                matching_entries = entries_by_casefold.get(source_id.casefold(), [])
                if not matching_entries:
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "missing_inline_payload",
                        "sourceDataId": source_id,
                    })
                    continue
                if len(matching_entries) > 1:
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "ambiguous_duplicate_source_data_id",
                        "sourceDataId": source_id,
                        "matchingZipMembers": [entry.filename for entry in matching_entries[:5]],
                    })
                    continue
                entry = matching_entries[0]
                if entry.filename != source_id:
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "source_data_id_case_mismatch",
                        "sourceDataId": source_id, "zipMember": entry.filename,
                    })
                    continue

                raw_declared_size = raw.get("Size")
                if raw_declared_size is None:
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "missing_declared_size",
                        "sourceDataId": source_id, "actualSizeBytes": entry.file_size,
                    })
                    continue
                if isinstance(raw_declared_size, bool):
                    declared_size = -1
                elif isinstance(raw_declared_size, int):
                    declared_size = raw_declared_size
                elif isinstance(raw_declared_size, str) and re.fullmatch(r"[0-9]+", raw_declared_size.strip()):
                    declared_size = int(raw_declared_size.strip())
                else:
                    declared_size = -1
                if declared_size < 0:
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "invalid_declared_size",
                        "sourceDataId": source_id,
                        "declaredSize": sanitize_collection_value(raw_declared_size),
                    })
                    continue
                if (entry.file_size < 0 or entry.file_size > limit
                        or declared_size > limit or total_read + entry.file_size > total_limit):
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "metadata_size_limit_exceeded",
                        "sizeBytes": entry.file_size, "declaredSizeBytes": declared_size, "limitBytes": limit,
                    })
                    continue
                if declared_size != entry.file_size:
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "declared_size_mismatch",
                        "declaredSizeBytes": declared_size, "actualSizeBytes": entry.file_size,
                    })
                    continue
                expected_hash = raw.get("Hash")
                if expected_hash in (None, ""):
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "missing_declared_hash",
                        "sizeBytes": entry.file_size,
                    })
                    continue
                if not _wabbajack_hash_is_valid(expected_hash):
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "invalid_declared_hash",
                        "sizeBytes": entry.file_size,
                    })
                    continue
                try:
                    with archive.open(entry, "r") as payload_stream:
                        data = payload_stream.read(limit + 1)
                except (OSError, EOFError, RuntimeError, zipfile.BadZipFile, NotImplementedError) as exc:
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "inline_payload_read_error",
                        "sourceDataId": source_id, "errorType": type(exc).__name__,
                    })
                    logger.warning("Could not read Wabbajack InlineFile %s (%s)", source_id, type(exc).__name__)
                    continue
                except Exception as exc:
                    # ZIP compression/CRC providers may expose implementation-
                    # specific read exceptions (for example zlib.error). Keep
                    # one damaged metadata payload from aborting other snapshots.
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "inline_payload_read_error",
                        "sourceDataId": source_id, "errorType": type(exc).__name__,
                    })
                    logger.warning("Could not read Wabbajack InlineFile %s (%s)", source_id, type(exc).__name__)
                    continue
                if len(data) > limit or len(data) != entry.file_size:
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "inline_payload_size_mismatch",
                        "declaredSizeBytes": entry.file_size, "actualSizeBytes": len(data),
                        "limitBytes": limit,
                    })
                    continue
                total_read += len(data)
                actual_hash = xxhash64_base64(data)
                if actual_hash != expected_hash:
                    file_diagnostics.append({
                        "kind": kind, "target": "/".join(parts), "state": "hash_mismatch",
                        "expectedHash": expected_hash, "actualHash": actual_hash,
                    })
                    continue
                try:
                    text_value = data.decode("utf-8-sig")
                except UnicodeDecodeError:
                    text_value = data.decode("cp1252", errors="replace")
                record = {
                    "target": "/".join(parts), "sourceDataId": source_id,
                    "sizeBytes": len(data), "wabbajackHash": actual_hash,
                    "state": "verified",
                }
                file_diagnostics.append({"kind": kind, **record})
                if kind == "profile":
                    bucket = profile_files.setdefault(profile_name, {})
                    bucket[target_name] = {**record, "text": text_value}
                    continue

                parser = configparser.ConfigParser(interpolation=None)
                parser.optionxform = str
                fomod_record = None
                found_key = False
                try:
                    parser.read_string(text_value)
                    general = {key.casefold(): value.strip() for key, value in (
                        parser.items("General") if parser.has_section("General") else ())}
                    file_diagnostics[-1]["version"] = general.get("version") or None
                    file_diagnostics[-1]["installationFile"] = (
                        general.get("installationfile", "").replace("\\", "/").rsplit("/", 1)[-1] or None)
                    for section in parser.sections():
                        if section.casefold() != "plugins":
                            continue
                        for key, value in parser.items(section):
                            normalized = key.strip().casefold().replace("%20", " ")
                            if normalized in {"fomod plus\\fomod", "fomod plus/fomod"}:
                                found_key = True
                                from .fomod_reconstruction import fomod_plus_meta_record
                                fomod_record = fomod_plus_meta_record(
                                    value, mod_name=mod_folder, logger=logger,
                                )
                                break
                        if found_key:
                            break
                except (configparser.Error, ValueError) as exc:
                    logger.warning("Could not parse embedded MO2 meta.ini for %s: %s", mod_folder, exc)
                if found_key and fomod_record:
                    file_diagnostics[-1]["fomodPlusPresent"] = True
                    file_diagnostics[-1]["fomodPlusState"] = str(fomod_record.get("selectionState") or "unknown")
                    fomod_meta_files.append({
                        "modFolder": mod_folder,
                        "sourceDataId": source_id,
                        "sizeBytes": len(data),
                        "wabbajackHash": actual_hash,
                        "fomod": fomod_record,
                        "state": fomod_record.get("selectionState", "unknown"),
                    })
                else:
                    file_diagnostics[-1]["fomodPlusPresent"] = bool(found_key)
                    file_diagnostics[-1]["fomodPlusState"] = "unparsed" if found_key else "not_present"
    except (OSError, zipfile.BadZipFile) as exc:
        logger.warning("Could not inspect Wabbajack inline profile/mod metadata: %s", exc)
        file_diagnostics.append({"kind": "inline-metadata", "state": "archive_read_error", "reason": str(exc)})

    return profile_files, fomod_meta_files, file_diagnostics



def inspect_wabbajack_local_fomod_inputs(
    original_list_path: str | Path,
    temporary_install_root: str | Path,
    downloads_root: str | Path,
    selected_profile_dir: str | Path,
    logger: logging.Logger,
    *,
    mods: Iterable[str] | None = None,
    open_choices: Iterable[str] | None = None,
    progress_callback: Callable[..., Any] | None = None,
    cancel_check: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Check whether each imported Wabbajack mod has the local inputs needed
    to reconstruct its original FOMOD selection.

    ``mods`` names the imported mods, by default the enabled ones of the profile.
    The list also contains mods of its other profiles; they do not matter here.
    ``open_choices`` names the mods whose FOMOD choice is not known. Only they can
    have a gap: a mod without FOMOD needs neither its archive nor a choice.

    This is deliberately a read-only preflight. It reads verified embedded
    FOMOD Plus InlineFile meta.ini records, checks the selected temporary MO2
    profile's actual mod folders, and verifies locally cached original archives
    against Wabbajack's declared size and xxHash64. It never downloads archives,
    changes the .wabbajack file, or starts FOMOD reconstruction.
    """
    from .wabbajack import XXHash64, read_wabbajack_modlist_document

    started = time.monotonic()
    source_path = Path(original_list_path).expanduser().resolve()
    install_root = Path(temporary_install_root).expanduser().resolve()
    downloads_path = Path(downloads_root).expanduser().resolve()
    profile_dir = Path(selected_profile_dir).expanduser().resolve()
    mods_root = install_root / "mods"
    profile_modlist = profile_dir / "modlist.txt"

    def emit(message: str) -> None:
        logger.info("Wabbajack FOMOD local-input check: %s", message)
        if progress_callback is not None:
            try:
                progress_callback(0, 0, message, "step")
            except TypeError:
                progress_callback(message)

    def check_cancelled() -> None:
        if cancel_check is not None:
            cancel_check()

    def safe_parts(value: Any) -> list[str] | None:
        text_value = str(value or "").replace("\\", "/").strip()
        if not text_value or text_value.startswith("/") or re.match(r"^[A-Za-z]:", text_value):
            return None
        parts = [part for part in text_value.split("/") if part not in {"", "."}]
        if not parts or any(part == ".." or ":" in part for part in parts):
            return None
        return parts

    def parse_size(value: Any) -> int | None:
        if isinstance(value, bool) or value is None:
            return None
        try:
            result = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return result if result >= 0 else None

    if not source_path.is_file():
        raise FileNotFoundError(f"Original Wabbajack list is unavailable for FOMOD input verification: {source_path}")
    profiles_root = (install_root / "profiles").resolve()
    if profile_dir.is_symlink() or profile_dir.parent != profiles_root:
        raise ValueError("Selected temporary MO2 profile is outside the temporary install profiles folder.")
    if mods_root.is_symlink():
        raise ValueError("Temporary Wabbajack mods folder must not be a symlink.")
    if not profile_modlist.is_file() or profile_modlist.is_symlink():
        raise FileNotFoundError(f"Selected temporary MO2 profile has no safe modlist.txt: {profile_modlist}")

    document = read_wabbajack_modlist_document(source_path)
    directives = document.get("Directives") if isinstance(document.get("Directives"), list) else []
    archives = document.get("Archives") if isinstance(document.get("Archives"), list) else []
    _, embedded_fomod_records, inline_diagnostics = _wabbajack_inline_profile_and_mod_metadata(
        source_path, directives, logger,
    )

    # The selected temporary profile is authoritative for which mods belong to
    # this installation.
    try:
        modlist_text = profile_modlist.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        modlist_text = profile_modlist.read_text(encoding="cp1252", errors="replace")
    profile_mod_names: list[str] = []
    seen_profile_names: set[str] = set()
    for raw_line in modlist_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        marker = line[:1] if line[:1] in {"+", "-", "*", "!"} else ""
        name = line[1:].strip() if marker else line
        if not name or name.casefold().endswith("_separator"):
            continue
        folded = name.casefold()
        if marker != "-" and folded not in seen_profile_names:
            profile_mod_names.append(name)
            seen_profile_names.add(folded)

    archive_hash_to_indexes: dict[str, list[int]] = {}
    for archive_index, archive_row in enumerate(archives):
        if not isinstance(archive_row, dict):
            continue
        archive_hash = archive_row.get("Hash")
        if isinstance(archive_hash, str) and _wabbajack_hash_is_valid(archive_hash):
            archive_hash_to_indexes.setdefault(archive_hash, []).append(archive_index)

    folder_archive_hashes: dict[str, dict[str, dict[str, Any]]] = {}
    unresolved_archive_refs: dict[str, list[dict[str, Any]]] = {}
    archive_directive_types = {"fromarchive", "patchedfromarchive", "transformedtexture"}
    for raw_directive in directives:
        check_cancelled()
        if not isinstance(raw_directive, dict):
            continue
        directive_type = str(raw_directive.get("$type") or raw_directive.get("type") or "")
        directive_type_name = directive_type.split(",", 1)[0].split("+", 1)[0].strip().casefold()
        if directive_type_name not in archive_directive_types:
            continue
        target_parts = safe_parts(raw_directive.get("To"))
        if not target_parts or len(target_parts) < 3 or target_parts[0].casefold() != "mods":
            continue
        folder_name = target_parts[1]
        folder_key = folder_name.casefold()
        archive_path = raw_directive.get("ArchiveHashPath")
        archive_hash = archive_path[0] if isinstance(archive_path, list) and archive_path else None
        if not isinstance(archive_hash, str) or not _wabbajack_hash_is_valid(archive_hash):
            unresolved_archive_refs.setdefault(folder_key, []).append({
                "target": str(raw_directive.get("To") or ""),
                "state": "invalid_or_missing_archive_hash_path",
            })
            continue
        matching_indexes = archive_hash_to_indexes.get(archive_hash, [])
        if len(matching_indexes) != 1:
            unresolved_archive_refs.setdefault(folder_key, []).append({
                "target": str(raw_directive.get("To") or ""),
                "archiveHash": archive_hash,
                "state": "archive_hash_not_unique_in_archive_index" if matching_indexes else "archive_hash_not_in_archive_index",
                "matchingArchiveIndexes": matching_indexes,
            })
            continue
        index = matching_indexes[0]
        folder_archive_hashes.setdefault(folder_key, {})[archive_hash] = {
            "archiveIndex": index,
            "archiveHash": archive_hash,
            "archiveName": str(archives[index].get("Name") or f"Wabbajack archive {index + 1}"),
        }

    embedded_by_folder: dict[str, dict[str, Any]] = {}
    ambiguous_embedded_folders: set[str] = set()
    for entry in embedded_fomod_records:
        folder_name = str(entry.get("modFolder") or "").strip()
        if not folder_name:
            continue
        folder_key = folder_name.casefold()
        if folder_key in embedded_by_folder:
            embedded_by_folder.pop(folder_key, None)
            ambiguous_embedded_folders.add(folder_key)
        elif folder_key not in ambiguous_embedded_folders:
            embedded_by_folder[folder_key] = entry
    for diagnostic in inline_diagnostics:
        if diagnostic.get("kind") != "mod-meta-ini":
            continue
        if diagnostic.get("state") != "ambiguous_duplicate_target":
            continue
        target_parts = safe_parts(diagnostic.get("target"))
        if target_parts and len(target_parts) == 3 and target_parts[0].casefold() == "mods":
            folder_key = target_parts[1].casefold()
            embedded_by_folder.pop(folder_key, None)
            ambiguous_embedded_folders.add(folder_key)

    # A folder can be present in the selected profile without an archive-backed
    # file directive (for example metadata-only or externally generated mods).
    folder_names: dict[str, str] = {}
    for mod_name in profile_mod_names if mods is None else mods:
        folder_names.setdefault(mod_name.casefold(), mod_name)
    open_keys = None if open_choices is None else {name.casefold() for name in open_choices}

    # Index only filenames referenced by the Wabbajack Archive table. Candidate
    # files are subsequently validated with the exact Wabbajack hash and size.
    archive_indexes_needed = sorted({
        int(ref["archiveIndex"])
        for folder_key, refs in folder_archive_hashes.items() if folder_key in folder_names for ref in refs.values()
    })
    expected_names: set[str] = set()
    for index in archive_indexes_needed:
        if 0 <= index < len(archives) and isinstance(archives[index], dict):
            raw_name = str(archives[index].get("Name") or "").replace("\\", "/")
            base_name = raw_name.rsplit("/", 1)[-1].strip()
            if base_name:
                expected_names.add(base_name.casefold())
    local_files_by_name: dict[str, list[Path]] = {}
    emit(f"Indexing the Wabbajack downloads cache for {len(expected_names)} referenced archive filename(s)")
    if downloads_path.is_dir():
        for root, dirs, files in os.walk(downloads_path, followlinks=False):
            check_cancelled()
            dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
            for filename in files:
                if filename.casefold() not in expected_names:
                    continue
                candidate = Path(root) / filename
                try:
                    if candidate.is_symlink() or not candidate.is_file():
                        continue
                    resolved = candidate.resolve(strict=True)
                    resolved.relative_to(downloads_path)
                except (OSError, RuntimeError, ValueError):
                    continue
                local_files_by_name.setdefault(filename.casefold(), []).append(resolved)

    archive_results: dict[int, dict[str, Any]] = {}
    for archive_index in archive_indexes_needed:
        check_cancelled()
        if archive_index < 0 or archive_index >= len(archives) or not isinstance(archives[archive_index], dict):
            archive_results[archive_index] = {"archiveIndex": archive_index, "state": "invalid_archive_index"}
            continue
        row = archives[archive_index]
        raw_name = str(row.get("Name") or f"Wabbajack archive {archive_index + 1}").replace("\\", "/")
        file_name = raw_name.rsplit("/", 1)[-1].strip()
        expected_hash = row.get("Hash")
        expected_size = parse_size(row.get("Size"))
        base_result: dict[str, Any] = {
            "archiveIndex": archive_index,
            "archiveName": file_name or raw_name,
            "expectedSizeBytes": expected_size,
            "expectedWabbajackHash": expected_hash if isinstance(expected_hash, str) else None,
            "localSearchRoot": str(downloads_path),
        }
        if not file_name:
            archive_results[archive_index] = {**base_result, "state": "invalid_archive_name"}
            continue
        if expected_size is None or not isinstance(expected_hash, str) or not _wabbajack_hash_is_valid(expected_hash):
            archive_results[archive_index] = {**base_result, "state": "unverifiable_archive_identity"}
            continue
        candidates = local_files_by_name.get(file_name.casefold(), [])
        if not candidates:
            archive_results[archive_index] = {**base_result, "state": "missing"}
            continue
        size_candidates = []
        for candidate in candidates:
            try:
                if candidate.stat().st_size == expected_size:
                    size_candidates.append(candidate)
            except OSError:
                continue
        if not size_candidates:
            archive_results[archive_index] = {
                **base_result, "state": "size_mismatch",
                "candidatePaths": [str(item) for item in candidates[:5]],
            }
            continue
        verified_paths: list[str] = []
        for candidate in size_candidates:
            check_cancelled()
            emit(f"Verifying Wabbajack archive identity: {file_name}")
            archive_started = time.monotonic()
            hasher = XXHash64(0)
            try:
                with candidate.open("rb") as stream:
                    for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
                        check_cancelled()
                        hasher.update(block)
                actual_hash = hasher.wabbajack_base64()
                if actual_hash == expected_hash:
                    verified_paths.append(str(candidate))
                logger.info(
                    "Wabbajack local archive identity checked: archive=%s path=%s size=%d hash_match=%s elapsed=%.3fs",
                    file_name, candidate, expected_size, actual_hash == expected_hash,
                    time.monotonic() - archive_started,
                )
            except (OSError, ValueError) as exc:
                logger.warning("Could not verify local Wabbajack archive %s: %s", candidate, exc)
        if verified_paths:
            archive_results[archive_index] = {
                **base_result, "state": "verified", "verifiedPaths": verified_paths,
                "verifiedCopyCount": len(verified_paths),
            }
        else:
            archive_results[archive_index] = {
                **base_result, "state": "hash_mismatch_or_unreadable",
                "candidatePaths": [str(item) for item in size_candidates[:5]],
            }

    # Count real installed payload files. meta.ini is metadata, not an installed
    # mod output and cannot serve as the installed-file evidence for reconstruction.
    def installed_file_inventory(folder_name: str) -> dict[str, Any]:
        parts = safe_parts(folder_name)
        if not parts or len(parts) != 1:
            return {"state": "unsafe_mod_folder_name", "fileCount": 0, "path": None}
        candidate = mods_root / parts[0]
        try:
            if candidate.is_symlink():
                return {"state": "mod_folder_symlink", "fileCount": 0, "path": str(candidate)}
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(mods_root.resolve())
        except (OSError, RuntimeError, ValueError):
            return {"state": "missing", "fileCount": 0, "path": str(candidate)}
        if not resolved.is_dir():
            return {"state": "missing", "fileCount": 0, "path": str(resolved)}
        count = 0
        sample: list[str] = []
        for root, dirs, files in os.walk(resolved, followlinks=False):
            dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
            for filename in files:
                item = Path(root) / filename
                if filename.casefold() == "meta.ini" or item.is_symlink():
                    continue
                try:
                    if item.is_file():
                        count += 1
                        if len(sample) < 5:
                            sample.append(str(item.relative_to(resolved)).replace("\\", "/"))
                except OSError:
                    continue
        return {
            "state": "present" if count else "missing_payload_files",
            "fileCount": count, "sampleFiles": sample, "path": str(resolved),
        }

    entries: list[dict[str, Any]] = []
    input_gap_entries: list[dict[str, Any]] = []
    unrestorable_entries: list[dict[str, Any]] = []
    for index, (folder_key, folder_name) in enumerate(sorted(folder_names.items(), key=lambda item: item[0])):
        check_cancelled()
        if progress_callback is not None:
            emit(f"Checking Wabbajack FOMOD inputs: {index + 1}/{len(folder_names)} – {folder_name}")
        installed = installed_file_inventory(folder_name)
        embedded_entry = embedded_by_folder.get(folder_key)
        if folder_key in ambiguous_embedded_folders:
            embedded_state = "ambiguous_duplicate_target"
        elif isinstance(embedded_entry, dict):
            embedded_state = str(
                embedded_entry.get("state")
                or _mapping(embedded_entry.get("fomod")).get("selectionState")
                or "unknown"
            ).casefold()
        else:
            diagnostic_states = [
                str(item.get("fomodPlusState") or item.get("state") or "")
                for item in inline_diagnostics
                if item.get("kind") == "mod-meta-ini"
                and (str(item.get("target") or "").replace("\\", "/").split("/")[1:2] or [""])[0].casefold() == folder_key
            ]
            embedded_state = next((value for value in diagnostic_states if value in {"unparsed", "partial"}), "not_present")
        embedded_known = embedded_state == "known"

        refs = list(folder_archive_hashes.get(folder_key, {}).values())
        unresolved_refs = list(unresolved_archive_refs.get(folder_key, []))
        archive_inputs: list[dict[str, Any]] = []
        seen_indexes: set[int] = set()
        for ref in refs:
            archive_index = int(ref["archiveIndex"])
            if archive_index in seen_indexes:
                continue
            seen_indexes.add(archive_index)
            archive_inputs.append(dict(archive_results.get(
                archive_index, {"archiveIndex": archive_index, "archiveName": ref.get("archiveName"), "state": "unverified"},
            )))
        for unresolved in unresolved_refs:
            archive_inputs.append({
                **unresolved,
                "state": unresolved.get("state") or "unresolved",
                "localSearchRoot": str(downloads_path),
            })
        if not archive_inputs:
            archive_inputs.append({"archiveName": None, "state": "no_archive_source_reference"})

        missing_inputs: list[str] = []
        if installed.get("state") != "present":
            missing_inputs.append("installed_mod_files")
        for archive_input in archive_inputs:
            if archive_input.get("state") != "verified":
                missing_inputs.append(
                    f"original_archive:{archive_input.get('archiveName') or archive_input.get('state')}:"
                    f"{archive_input.get('state')}"
                )
        local_inputs_complete = not missing_inputs
        can_reconstruct = local_inputs_complete and not embedded_known
        restorable_from_embedded = embedded_known
        selection_restorable = restorable_from_embedded or local_inputs_complete
        entry = {
            "modName": folder_name,
            "modFolder": folder_name,
            "installedModFiles": installed,
            "originalArchives": archive_inputs,
            "fomodPlusEmbeddedState": embedded_state,
            "fomodPlusEmbeddedRecordAvailable": restorable_from_embedded,
            "fomodPlusEmbeddedRecord": deepcopy(embedded_entry.get("fomod"))
            if isinstance(embedded_entry, dict) and isinstance(embedded_entry.get("fomod"), dict) else None,
            "localInputsComplete": local_inputs_complete,
            "missingInputs": missing_inputs,
            "canReconstructFromLocalFiles": can_reconstruct,
            "selectionRestorable": selection_restorable,
            "selectionRestoreSource": "wabbajack_embedded_fomod_plus" if restorable_from_embedded
            else "local_archive_and_installed_files" if local_inputs_complete else "unavailable",
        }
        entries.append(entry)
        if missing_inputs and (open_keys is None or folder_key in open_keys):
            input_gap_entries.append(entry)
            if not restorable_from_embedded:
                unrestorable_entries.append(entry)
        logger.info(
            "Wabbajack FOMOD input result: mod=%s installed_files=%s(%d) archives=%s embedded_fomod_plus=%s selection_restorable=%s missing=%s",
            folder_name, installed.get("state"), installed.get("fileCount", 0),
            ",".join(str(item.get("state")) for item in archive_inputs), embedded_state,
            selection_restorable, missing_inputs or "none",
        )

    elapsed = time.monotonic() - started
    result = {
        "originalListFile": source_path.name,
        "selectedProfile": profile_dir.name,
        "modsChecked": len(entries),
        "embeddedFomodPlusKnownCount": sum(1 for item in entries if item.get("fomodPlusEmbeddedRecordAvailable")),
        "embeddedFomodPlusPartialCount": sum(1 for item in entries if item.get("fomodPlusEmbeddedState") == "partial"),
        "localInputGapCount": len(input_gap_entries),
        "unrestorableCount": len(unrestorable_entries),
        "localInputGaps": input_gap_entries,
        "unrestorableMods": unrestorable_entries,
        "entries": entries,
        "inlineFileDiagnostics": inline_diagnostics,
        "elapsedSeconds": round(elapsed, 3),
    }
    logger.info(
        "Wabbajack FOMOD local-input check completed: mods=%d embedded_known=%d local_gaps=%d unrestorable=%d elapsed=%.3fs",
        result["modsChecked"], result["embeddedFomodPlusKnownCount"], result["localInputGapCount"],
        result["unrestorableCount"], elapsed,
    )
    return result


def _wabbajack_fomod_sidecar_root() -> Path:
    """Return MMT's per-user store for reconstructed Wabbajack FOMOD metadata."""
    appdata = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
    if appdata:
        return Path(appdata).expanduser() / "MO2VortexTransferBridge" / "WabbajackFomodMetadata"
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "MO2VortexTransferBridge" / "WabbajackFomodMetadata"


def _wabbajack_list_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def load_wabbajack_fomod_sidecar(
    original_list_path: str | Path,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Load MMT-owned FOMOD selections only when bound to this exact list file."""
    source = Path(original_list_path).expanduser().resolve()
    if not source.is_file():
        return {"status": "source_missing", "mods": []}
    try:
        list_sha = _wabbajack_list_sha256(source)
        sidecar_path = _wabbajack_fomod_sidecar_root() / f"{list_sha}.json"
        if sidecar_path.is_symlink() or not sidecar_path.is_file():
            return {"status": "not_found", "mods": []}
        payload = json.loads(sidecar_path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict) or payload.get("format") != "mmt-wabbajack-fomod-sidecar-v1":
            return {"status": "invalid_format", "mods": []}
        if payload.get("originalListSha256") != list_sha:
            return {"status": "source_identity_mismatch", "mods": []}
        records = payload.get("mods") if isinstance(payload.get("mods"), list) else []
        valid = [item for item in records if isinstance(item, dict)
                 and str(item.get("selectionState") or "").casefold() == "known"
                 and isinstance(item.get("fomod"), dict)
                 and str(item.get("moduleConfigSha256") or "").casefold()]
        if logger:
            logger.info("Loaded MMT Wabbajack FOMOD sidecar: list=%s records=%d usable=%d",
                        source.name, len(records), len(valid))
        return {"status": "loaded", "sidecarPath": str(sidecar_path),
                "originalListSha256": list_sha, "mods": deepcopy(valid)}
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        if logger:
            logger.warning("Could not load MMT Wabbajack FOMOD sidecar for %s: %s", source.name, exc)
        return {"status": "read_error", "mods": [], "error": str(exc)}


def _merge_wabbajack_fomod_records(
    source: Path, list_sha: str, accepted: list[dict[str, Any]], logger: logging.Logger,
) -> tuple[Path, int]:
    """Add complete selections to the store of one list; known ones are kept."""
    root = _wabbajack_fomod_sidecar_root()
    root.mkdir(parents=True, exist_ok=True)
    sidecar_path = root / f"{list_sha}.json"
    if sidecar_path.is_symlink():
        raise ValueError("MMT Wabbajack FOMOD sidecar path is a symlink")
    existing: dict[str, Any] = {}
    if sidecar_path.is_file():
        loaded = json.loads(sidecar_path.read_text(encoding="utf-8-sig"))
        if isinstance(loaded, dict) and loaded.get("originalListSha256") == list_sha:
            existing = loaded
    old_records = existing.get("mods") if isinstance(existing.get("mods"), list) else []
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for item in old_records:
        if isinstance(item, dict):
            key = (str(item.get("modFolder") or "").casefold(), str(item.get("archiveHash") or ""))
            if key[0] and key[1]:
                merged[key] = deepcopy(item)
    for item in accepted:
        key = (str(item["modFolder"]).casefold(), str(item["archiveHash"]))
        current = merged.get(key)
        if current and str(current.get("selectionState") or "").casefold() == "known":
            # Preserve a previously committed known record unless the new
            # one is tied to a changed ModuleConfig identity.
            if current.get("moduleConfigSha256") == item.get("moduleConfigSha256"):
                continue
        merged[key] = item
    payload = {
        "format": "mmt-wabbajack-fomod-sidecar-v1",
        "sidecarVersion": 1,
        "originalListFile": source.name,
        "originalListSha256": list_sha,
        "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mods": sorted(merged.values(), key=lambda item: (str(item.get("modFolder") or "").casefold(), str(item.get("archiveHash") or ""))),
    }
    temp_path = sidecar_path.with_name(f"{sidecar_path.name}.tmp-{os.getpid()}")
    temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp_path, sidecar_path)
    logger.info("Saved MMT Wabbajack FOMOD sidecar: list=%s new_records=%d total_records=%d path=%s",
                source.name, len(accepted), len(payload["mods"]), sidecar_path)
    return sidecar_path, len(payload["mods"])


def store_wabbajack_fomod_records(
    original_list_path: str | Path, records: list[dict[str, Any]], logger: logging.Logger,
) -> bool:
    """Keep selections that were worked out from the list and its archives."""
    source = Path(original_list_path).expanduser().resolve()
    try:
        _merge_wabbajack_fomod_records(source, _wabbajack_list_sha256(source), records, logger)
        return True
    except (OSError, UnicodeError, ValueError) as exc:
        logger.warning("Could not store the FOMOD selections for %s: %s", source.name, exc)
        return False


def save_wabbajack_fomod_sidecar(
    original_list_path: str | Path,
    bundle_path: str | Path,
    availability_report: dict[str, Any],
    logger: logging.Logger,
) -> dict[str, Any]:
    """Persist fully known, archive-bound FOMOD selections outside a temporary WJ install.

    The downloaded .wabbajack is never modified. Only reconstructed records
    with a verified ModuleConfig identity and one exact Wabbajack archive hash
    are accepted into this MMT-owned sidecar.
    """
    source = Path(original_list_path).expanduser().resolve()
    bundle = Path(bundle_path).expanduser().resolve()
    if not source.is_file() or not bundle.is_file():
        return {"status": "skipped", "reason": "source_or_bundle_missing", "recordsWritten": 0}
    try:
        list_sha = _wabbajack_list_sha256(source)
        manifest, _members = read_bundle_contents(bundle)
        records = manifest.get("mods") if isinstance(manifest.get("mods"), list) else []
        by_folder: dict[str, dict[str, Any]] = {}
        duplicate_folders: set[str] = set()
        for record in records:
            if not isinstance(record, dict):
                continue
            extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
            mo2_extension = extensions.get("mo2") if isinstance(extensions.get("mo2"), dict) else {}
            folder = str(mo2_extension.get("sourceFolderName") or "").strip()
            if not folder:
                continue
            key = folder.casefold()
            if key in by_folder:
                duplicate_folders.add(key)
            else:
                by_folder[key] = record
        report_entries = availability_report.get("entries") if isinstance(availability_report.get("entries"), list) else []
        accepted: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        seen_identity: set[tuple[str, str]] = set()
        for entry in report_entries:
            if not isinstance(entry, dict):
                continue
            folder = str(entry.get("modFolder") or entry.get("modName") or "").strip()
            key = folder.casefold()
            if not folder or key in duplicate_folders:
                skipped.append({"modFolder": folder, "reason": "ambiguous_bundle_mod_folder"})
                continue
            record = by_folder.get(key)
            fomod = record.get("fomod") if isinstance(record, dict) and isinstance(record.get("fomod"), dict) else None
            state = str(fomod.get("selectionState") or "").casefold() if isinstance(fomod, dict) else ""
            selection_source = str(fomod.get("selectionSource") or "").casefold() if isinstance(fomod, dict) else ""
            if (not isinstance(fomod, dict) or state != "known"
                    or selection_source != "reconstructed_from_installed_files"):
                # This sidecar is for MMT's approved reconstructions, not a
                # duplicate cache of records already embedded in Wabbajack.
                continue
            module_sha = str(fomod.get("moduleConfigSha256") or "").casefold()
            if not re.fullmatch(r"[0-9a-f]{64}", module_sha):
                skipped.append({"modFolder": folder, "reason": "module_config_identity_missing"})
                continue
            archive_info = record.get("archive") if isinstance(record.get("archive"), dict) else {}
            expected_archive_name = str(archive_info.get("fileName") or "").strip().casefold()
            archive_inputs = entry.get("originalArchives") if isinstance(entry.get("originalArchives"), list) else []
            verified = [item for item in archive_inputs if isinstance(item, dict) and item.get("state") == "verified"]
            if expected_archive_name:
                named = [item for item in verified
                         if str(item.get("archiveName") or "").casefold() == expected_archive_name]
                verified = named if named else verified
            # A reconstructed selection must resolve to one exact original WJ
            # archive. Multiple archives are not safely interchangeable.
            if len(verified) != 1:
                skipped.append({"modFolder": folder, "reason": "archive_identity_not_unique"})
                continue
            archive = verified[0]
            archive_hash = str(archive.get("expectedWabbajackHash") or "")
            archive_size = archive.get("expectedSizeBytes")
            archive_name = str(archive.get("archiveName") or "")
            if not _wabbajack_hash_is_valid(archive_hash) or not isinstance(archive_size, int) or archive_size < 0:
                skipped.append({"modFolder": folder, "reason": "archive_identity_unverified"})
                continue
            identity = (key, archive_hash)
            if identity in seen_identity:
                skipped.append({"modFolder": folder, "reason": "duplicate_mod_archive_identity"})
                continue
            seen_identity.add(identity)
            accepted.append({
                "modFolder": folder,
                "modName": str(record.get("name") or folder),
                "archiveName": archive_name,
                "archiveHash": archive_hash,
                "archiveSizeBytes": archive_size,
                "moduleConfigSha256": module_sha,
                "selectionState": "known",
                "selectionSource": str(fomod.get("selectionSource") or "mmt_reconstruction"),
                "fomod": deepcopy(fomod),
            })

        sidecar_path, stored = _merge_wabbajack_fomod_records(source, list_sha, accepted, logger)
        return {"status": "saved" if accepted else "no_eligible_records", "sidecarPath": str(sidecar_path),
                "recordsWritten": len(accepted), "recordsStored": stored, "skipped": skipped}
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError, BundleError) as exc:
        logger.warning("Could not save MMT Wabbajack FOMOD sidecar for %s: %s", source.name, exc)
        return {"status": "failed", "reason": "sidecar_write_failed", "error": str(exc), "recordsWritten": 0}


def _wabbajack_parse_profile_snapshot(profile_name: str, files: dict[str, Any], game_type: str) -> dict[str, Any]:
    """Normalize MO2 profile inline files without guessing missing activation/order state."""
    from .profile_data import (
        _normalize_mo2_plugins_for_vortex, _parse_bethesda_loadorder,
        _parse_bethesda_plugins_text,
    )

    plugins_file = files.get("plugins.txt") if isinstance(files.get("plugins.txt"), dict) else None
    loadorder_file = files.get("loadorder.txt") if isinstance(files.get("loadorder.txt"), dict) else None
    modlist_file = files.get("modlist.txt") if isinstance(files.get("modlist.txt"), dict) else None
    plugins_text = str(plugins_file.get("text") or "") if plugins_file else ""
    loadorder_text = str(loadorder_file.get("text") or "") if loadorder_file else ""
    modlist_text = str(modlist_file.get("text") or "") if modlist_file else ""

    active_plugins: list[str] = []
    disabled_plugins: list[str] = []
    plugin_entries: list[dict[str, Any]] = []
    activation_state = "unknown"
    activation_diagnostics: dict[str, Any] = {}
    if plugins_file is not None:
        normalized_plugins, activation_diagnostics = _normalize_mo2_plugins_for_vortex(
            plugins_text, str(game_type or ""),
        )
        names, states = _parse_bethesda_plugins_text(normalized_plugins, "embedded Wabbajack MO2 plugins.txt")
        active_plugins = [name for name in names if states.get(name.casefold(), states.get(name, False))]
        # Preserve the source line order and report disabled entries explicitly.
        for name in names:
            enabled = bool(states.get(name.casefold(), states.get(name, False)))
            plugin_entries.append({"name": name, "enabled": enabled})
            if not enabled:
                disabled_plugins.append(name)
        activation_state = "known"

    load_order: list[str] = []
    order_source = "unknown"
    if loadorder_file is not None:
        load_order = _parse_bethesda_loadorder(loadorder_text, "embedded Wabbajack MO2 loadorder.txt")
        order_source = "loadorder.txt" if load_order else "loadorder.txt_empty"
    elif plugins_file is not None:
        load_order = list(active_plugins)
        order_source = "plugins.txt_fallback"

    mod_entries: list[dict[str, Any]] = []
    active_mods: list[str] = []
    disabled_mods: list[str] = []
    if modlist_file is not None:
        seen_mods: set[str] = set()
        for raw_line in modlist_text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            marker = line[:1] if line[:1] in {"+", "-", "*", "!"} else ""
            name = line[1:].strip() if marker else line
            if not name or name.casefold() in seen_mods:
                continue
            seen_mods.add(name.casefold())
            if marker == "+":
                enabled = True
                active_mods.append(name)
            elif marker == "-":
                enabled = False
                disabled_mods.append(name)
            else:
                enabled = None
            mod_entries.append({"name": name, "enabled": enabled, "marker": marker or None})

    return {
        "sourceProfileName": profile_name,
        "pluginActivationState": activation_state,
        "pluginActivationSource": "plugins.txt" if plugins_file is not None else None,
        "activePlugins": active_plugins,
        "disabledPlugins": disabled_plugins,
        "plugins": plugin_entries,
        "pluginOrderState": "known" if loadorder_file is not None and load_order else ("partial" if load_order else "unknown"),
        "pluginOrderSource": order_source,
        "pluginOrder": load_order,
        "modListState": "known" if modlist_file is not None else "unknown",
        "modEntries": mod_entries,
        "activeMods": active_mods,
        "disabledMods": disabled_mods,
        "inlineFiles": {
            name: {key: value for key, value in item.items() if key != "text"}
            for name, item in files.items() if isinstance(item, dict)
        },
        "pluginsTxt": plugins_text or None,
        "loadorderTxt": loadorder_text or None,
        "modlistTxt": modlist_text or None,
        "activationDiagnostics": activation_diagnostics,
    }


def wabbajack_fomod_plus_states(
    list_path: Path, records: list[dict[str, Any]], diagnostics: list[dict[str, Any]], logger: logging.Logger,
) -> dict[str, str]:
    """Return the state of the saved FOMOD choices by lower-case mod folder.

    ``known`` means complete. Mods without FOMOD Plus data are not included.
    """
    states: dict[str, str] = {}
    for item in diagnostics:
        parts = str(item.get("target") or "").replace("\\", "/").split("/")
        if item.get("fomodPlusState") == "unparsed" and len(parts) > 1:
            states[parts[1].casefold()] = "unparsed"
    for item in records:
        states[str(item["modFolder"]).casefold()] = str(item.get("state") or "unknown").casefold()
    for item in load_wabbajack_fomod_sidecar(list_path, logger).get("mods", []):
        states[str(item.get("modFolder") or "").casefold()] = "known"
    return states


def inspect_wabbajack_profile_snapshots(original_list_path: str | Path,
                                         logger: logging.Logger) -> list[dict[str, Any]]:
    """Return verified, user-selectable summaries of embedded MO2 profiles.

    This is a metadata-only preflight: it reads the original Wabbajack ZIP and
    only the small supported InlineFile profile documents. It never downloads
    or extracts referenced mod archives.
    """
    from .wabbajack import read_wabbajack_modlist_document

    source_path = Path(original_list_path).expanduser().resolve()
    document = read_wabbajack_modlist_document(source_path)
    directives = document.get("Directives") if isinstance(document.get("Directives"), list) else []
    game_type = str(document.get("GameType") or "unknown")
    profile_files, fomod_files, diagnostics = _wabbajack_inline_profile_and_mod_metadata(
        source_path, directives, logger,
    )
    ambiguous_profile_targets = [
        item for item in diagnostics
        if item.get("kind") == "profile" and item.get("state") == "ambiguous_duplicate_target"
    ]
    if ambiguous_profile_targets:
        targets = sorted({str(item.get("target") or "unknown") for item in ambiguous_profile_targets})
        raise CollectionTransferError(
            "Wabbajack contains case-insensitive duplicate embedded profile targets: " + ", ".join(targets)
        )
    snapshots = [
        _wabbajack_parse_profile_snapshot(profile_name, files, game_type)
        for profile_name, files in sorted(profile_files.items(), key=lambda item: item[0].casefold())
    ]
    names_by_casefold: dict[str, list[str]] = {}
    for snapshot in snapshots:
        snapshot_name = str(snapshot.get("sourceProfileName") or "").strip()
        if snapshot_name:
            names_by_casefold.setdefault(snapshot_name.casefold(), []).append(snapshot_name)
    ambiguous_names = sorted(name for name, values in names_by_casefold.items() if len(values) > 1)
    if ambiguous_names:
        raise CollectionTransferError(
            "Wabbajack source profile snapshot names are ambiguous ignoring case: "
            + ", ".join(ambiguous_names)
        )

    fomod_states = wabbajack_fomod_plus_states(source_path, fomod_files, diagnostics, logger)
    embedded = {str(item["modFolder"]).casefold() for item in fomod_files if item.get("state") == "known"}
    from .wabbajack_pack_mods import pack_mods

    additions = pack_mods(document)
    candidates: list[dict[str, Any]] = []
    for snapshot in snapshots:
        name = str(snapshot.get("sourceProfileName") or "").strip()
        if not name:
            continue
        active = [mod.casefold() for mod in snapshot.get("activeMods") or []]
        saved = [mod for mod in active if mod in fomod_states]
        known = [mod for mod in saved if fomod_states[mod] == "known"]
        candidates.append({
            "name": name,
            # What the list alone tells; wabbajack_plan.add_fomod_states knows more.
            "fomodStates": {
                "plus": sum(mod in embedded for mod in known), "list": sum(mod not in embedded for mod in known),
                "missing": len(saved) - len(known),
            },
            # Active mods that the author of the list made for it.
            "packMods": [mod for mod in additions if mod.casefold() in active],
            "activeMods": len(snapshot.get("activeMods") or []),
            "disabledMods": len(snapshot.get("disabledMods") or []),
            "pluginEntries": len(snapshot.get("plugins") or []),
            "pluginOrderEntries": len(snapshot.get("pluginOrder") or []),
            "pluginActivationState": str(snapshot.get("pluginActivationState") or "unknown"),
            "pluginOrderState": str(snapshot.get("pluginOrderState") or "unknown"),
            "modListState": str(snapshot.get("modListState") or "unknown"),
        })
    logger.info(
        "Wabbajack source-profile preflight: file=%s profiles=%d verified_inline_diagnostics=%d",
        source_path.name, len(candidates), len(diagnostics),
    )
    return candidates


def _one_file_per_archive(directives: list[Any]) -> list[Any]:
    """Keep one unchanged file per mod folder and archive, and everything else."""
    seen: set[tuple[str, str]] = set()
    result = []
    for item in directives:
        source = item.get("ArchiveHashPath") if isinstance(item, dict) else None
        parts = str(item.get("To") or "").replace("\\", "/").split("/") if source else []
        if (isinstance(source, list) and len(parts) > 2 and parts[0].casefold() == "mods"
                and str(item.get("$type") or "").split(",", 1)[0].casefold() == "fromarchive"):
            key = (parts[1].casefold(), str(source[0]))
            if key in seen:
                continue
            seen.add(key)
        result.append(item)
    return result


def export_wabbajack_modlist_as_collection_bundle(original_list_path: str | Path,
                                                   output: str | Path,
                                                   logger: logging.Logger,
                                                   *, catalogue_record: dict[str, Any] | None = None,
                                                   selected_profile_name: str | None = None,
                                                   for_matching: bool = False) -> dict[str, Any]:
    """Export only Wabbajack's embedded install description as Collection Profile Data JSON.

    This function never starts Wabbajack CLI and never downloads a mod archive.
    The only input is the original .wabbajack ZIP; its embedded ModList JSON is
    mapped into the normal MMT profile-data manifest plus a loss-preserving
    ``extensions.wabbajack`` section. ``for_matching`` leaves out most file entries:
    Mod Matching only needs to know which archive belongs to which mod.
    """
    from .wabbajack import read_wabbajack_modlist_document, XXHash64, _sha256_file
    from .game_identity import normalize_game_domain
    import hashlib

    source_path = Path(original_list_path).expanduser().resolve()
    output_path = _profile_data_json_output_path(output)
    document = read_wabbajack_modlist_document(source_path)
    catalog = _mapping(catalogue_record)
    name = str(document.get("Name") or catalog.get("title") or source_path.stem).strip()
    author = str(document.get("Author") or catalog.get("author") or "Unknown").strip()
    description = str(document.get("Description") or catalog.get("description") or "").strip()
    game_type = str(document.get("GameType") or catalog.get("game") or "unknown").strip()
    domain = normalize_game_domain(game_type) or re.sub(r"[^a-z0-9_.-]+", "", game_type.casefold()) or "unknown-game"
    version = str(document.get("Version") or catalog.get("version") or "0").strip()
    readme = str(document.get("Readme") or "").strip()
    website = str(document.get("Website") or "").strip()
    community = str(document.get("Community") or "").strip()
    archives = document.get("Archives") if isinstance(document.get("Archives"), list) else []
    directives = document.get("Directives") if isinstance(document.get("Directives"), list) else []
    if for_matching:
        directives = _one_file_per_archive(directives)
    known_archive_hashes: dict[str, list[int]] = {}
    invalid_archive_hashes: dict[str, list[int]] = {}
    for index, row in enumerate(archives):
        if not isinstance(row, dict):
            continue
        raw_archive_hash = row.get("Hash")
        archive_hash = raw_archive_hash if isinstance(raw_archive_hash, str) else ""
        if not archive_hash:
            continue
        if _wabbajack_hash_is_valid(archive_hash):
            known_archive_hashes.setdefault(archive_hash, []).append(index)
        else:
            invalid_archive_hashes.setdefault(archive_hash, []).append(index)

    directives_by_archive: dict[str, list[dict[str, Any]]] = {}
    directive_type_counts: dict[str, int] = {}
    safe_directives: list[dict[str, Any]] = []
    archive_hash_resolution_diagnostics: list[dict[str, Any]] = []
    archive_hash_resolution_counts = {"exact": 0, "ambiguous": 0, "unresolved": 0}
    for raw_directive in directives:
        if not isinstance(raw_directive, dict):
            continue
        directive = deepcopy(raw_directive)
        directive_type = str(raw_directive.get("$type") or raw_directive.get("type") or "unknown")
        directive_type_counts[directive_type] = directive_type_counts.get(directive_type, 0) + 1
        directive_type_name = directive_type.split(",", 1)[0].split("+", 1)[0].strip().casefold()
        # TransformedTexture inherits FromArchive in current Wabbajack DTOs and
        # therefore carries the same required ArchiveHashPath source identity.
        requires_archive_hash = directive_type_name in {
            "fromarchive", "patchedfromarchive", "transformedtexture",
        }
        archive_path = raw_directive.get("ArchiveHashPath")
        has_archive_path = isinstance(archive_path, list) and bool(archive_path)
        if not has_archive_path:
            if requires_archive_hash:
                archive_hash_resolution_counts["unresolved"] += 1
                reason = "missing_archive_hash_path" if archive_path in (None, []) else "malformed_archive_hash_path"
                archive_hash_resolution_diagnostics.append({
                    "directiveType": directive_type,
                    "destination": str(raw_directive.get("To") or ""),
                    "originalArchiveHashPath": deepcopy(archive_path),
                    "status": "unresolved", "reason": reason,
                })
                directive["archiveHashResolution"] = {"status": "unresolved", "reason": reason}
            safe_directives.append(sanitize_collection_value(directive))
            continue

        raw_archive_hash = archive_path[0]
        archive_hash = raw_archive_hash if isinstance(raw_archive_hash, str) else ""
        if not _wabbajack_hash_is_valid(archive_hash):
            archive_hash_resolution_counts["unresolved"] += 1
            matching_invalid_indexes = invalid_archive_hashes.get(archive_hash, []) if archive_hash else []
            reason = (
                "malformed_archive_hash_in_archive_index" if matching_invalid_indexes
                else "malformed_archive_hash_reference"
            )
            diagnostic = {
                "directiveType": directive_type,
                "destination": str(raw_directive.get("To") or ""),
                "originalArchiveHashPath": deepcopy(archive_path),
                "status": "unresolved", "reason": reason,
            }
            if matching_invalid_indexes:
                diagnostic["matchingInvalidArchiveIndexes"] = matching_invalid_indexes
            archive_hash_resolution_diagnostics.append(diagnostic)
            resolution = {"status": "unresolved", "reason": reason}
            if matching_invalid_indexes:
                resolution["matchingInvalidArchiveIndexes"] = matching_invalid_indexes
            directive["archiveHashResolution"] = resolution
            safe_directives.append(sanitize_collection_value(directive))
            continue

        matching_archive_indexes = known_archive_hashes.get(archive_hash, [])
        if len(matching_archive_indexes) == 1:
            archive_hash_resolution_counts["exact"] += 1
            directives_by_archive.setdefault(archive_hash, []).append(directive)
        elif len(matching_archive_indexes) > 1:
            archive_hash_resolution_counts["ambiguous"] += 1
            archive_hash_resolution_diagnostics.append({
                "directiveType": directive_type,
                "destination": str(raw_directive.get("To") or ""),
                "originalArchiveHashPath": deepcopy(archive_path),
                "status": "ambiguous",
                "reason": "duplicate_archive_hash_in_archive_index",
                "matchingArchiveIndexes": matching_archive_indexes,
            })
            directive["archiveHashResolution"] = {
                "status": "ambiguous",
                "reason": "duplicate_archive_hash_in_archive_index",
                "matchingArchiveIndexes": matching_archive_indexes,
            }
        else:
            archive_hash_resolution_counts["unresolved"] += 1
            archive_hash_resolution_diagnostics.append({
                "directiveType": directive_type,
                "destination": str(raw_directive.get("To") or ""),
                "originalArchiveHashPath": deepcopy(archive_path),
                "status": "unresolved",
                "reason": "archive_hash_missing_from_archive_index",
            })
            directive["archiveHashResolution"] = {
                "status": "unresolved",
                "reason": "archive_hash_missing_from_archive_index",
            }
        safe_directives.append(sanitize_collection_value(directive))

    # Wabbajack stores MO2 profile text files and per-mod meta.ini files as
    # InlineFile ZIP members keyed by SourceDataID. Read only the small files
    # needed for plugin activation/order and FOMOD Plus; never expand archives.
    inline_profile_files, fomod_meta_files, inline_file_diagnostics = (
        _wabbajack_inline_profile_and_mod_metadata(source_path, directives, logger)
    )
    ambiguous_profile_targets = [
        item for item in inline_file_diagnostics
        if item.get("kind") == "profile" and item.get("state") == "ambiguous_duplicate_target"
    ]
    if ambiguous_profile_targets:
        targets = sorted({str(item.get("target") or "unknown") for item in ambiguous_profile_targets})
        raise CollectionTransferError(
            "Wabbajack contains case-insensitive duplicate embedded profile targets: " + ", ".join(targets)
        )
    profile_snapshots = [
        _wabbajack_parse_profile_snapshot(profile_name, files, game_type)
        for profile_name, files in sorted(inline_profile_files.items(), key=lambda item: item[0].casefold())
    ]

    folder_to_archive_indexes: dict[str, list[int]] = {}
    archive_folders_by_index: dict[int, set[str]] = {}
    for archive_index, archive_row in enumerate(archives):
        if not isinstance(archive_row, dict):
            continue
        archive_hash_value = str(archive_row.get("Hash") or "").strip()
        related = directives_by_archive.get(archive_hash_value, [])
        folders: set[str] = set()
        for related_directive in related:
            target = str(related_directive.get("To") or "").replace("\\", "/")
            path_parts = [part for part in target.split("/") if part]
            if len(path_parts) >= 3 and path_parts[0].casefold() == "mods":
                folders.add(path_parts[1])
        archive_folders_by_index[archive_index] = folders
        for folder in folders:
            folder_to_archive_indexes.setdefault(folder.casefold(), []).append(archive_index)

    fomod_plus_inline_status_by_folder: dict[str, str] = {}
    ambiguous_fomod_folders: set[str] = set()
    for diagnostic in inline_file_diagnostics:
        if diagnostic.get("kind") != "mod-meta-ini":
            continue
        target = str(diagnostic.get("target") or "").replace("\\", "/")
        target_parts = [part for part in target.split("/") if part]
        if len(target_parts) == 3 and target_parts[0].casefold() == "mods":
            folder_key = target_parts[1].casefold()
            if diagnostic.get("state") == "ambiguous_duplicate_target":
                ambiguous_fomod_folders.add(folder_key)
                fomod_plus_inline_status_by_folder[folder_key] = "ambiguous_duplicate_target"
                continue
            current = fomod_plus_inline_status_by_folder.get(folder_key)
            if current == "ambiguous_duplicate_target":
                continue
            value = str(
                diagnostic.get("fomodPlusState")
                or ("detected" if diagnostic.get("fomodPlusPresent") else "not_present")
            )
            if current is None or value == "unparsed":
                fomod_plus_inline_status_by_folder[folder_key] = value

    fomod_plus_by_archive_index: dict[int, dict[str, Any]] = {}
    fomod_plus_by_folder: dict[str, dict[str, Any]] = {}
    ambiguous_fomod_archive_indexes: set[int] = set()
    fomod_plus_export_entries: list[dict[str, Any]] = []
    for entry_index, inline_fomod in enumerate(fomod_meta_files):
        folder_name = str(inline_fomod.get("modFolder") or "").strip()
        matches = list(dict.fromkeys(folder_to_archive_indexes.get(folder_name.casefold(), [])))
        if not matches:
            # Some packs expose the mod folder only by the download's metadata name.
            normalized_folder = " ".join(folder_name.casefold().split())
            matches = [index for index, archive_row in enumerate(archives)
                       if isinstance(archive_row, dict) and normalized_folder
                       == " ".join(str(_wabbajack_archive_source(
                           _mapping(archive_row.get("State")),
                           _wabbajack_meta_fields(archive_row.get("Meta")),
                       ).get("name") or Path(str(archive_row.get("Name") or "")).stem).casefold().split())]
        matches = list(dict.fromkeys(matches))
        folder_key = folder_name.replace("\\", "/").strip("/").casefold()
        match_state = (
            "ambiguous_duplicate_target" if folder_key in ambiguous_fomod_folders
            else "matched_unique_archive" if len(matches) == 1
            else "ambiguous_archive_match" if matches
            else "unmatched_mod_folder"
        )
        record = {
            "id": f"wabbajack-fomod-plus-{entry_index:04d}",
            "modFolder": folder_name,
            "sourceDataId": inline_fomod.get("sourceDataId"),
            "sizeBytes": inline_fomod.get("sizeBytes"),
            "wabbajackHash": inline_fomod.get("wabbajackHash"),
            "selectionState": inline_fomod.get("state", "unknown"),
            "matchingArchiveIndexes": matches,
            "matchState": match_state,
            "fomod": deepcopy(inline_fomod.get("fomod") or {}),
        }
        fomod_plus_export_entries.append(record)
        if folder_key and folder_key not in ambiguous_fomod_folders:
            # The InlineFile belongs to the MO2 mod folder itself. This remains
            # an exact association even when that folder is backed by multiple
            # Wabbajack archive downloads. Repeated meta.ini records for the
            # same folder are ambiguous; never let a third record silently
            # become authoritative after a two-record collision.
            if folder_key not in fomod_plus_by_folder:
                fomod_plus_by_folder[folder_key] = record
            else:
                fomod_plus_by_folder.pop(folder_key, None)
                ambiguous_fomod_folders.add(folder_key)
        if len(matches) == 1 and folder_key not in ambiguous_fomod_folders:
            archive_index = matches[0]
            if archive_index not in ambiguous_fomod_archive_indexes:
                if archive_index not in fomod_plus_by_archive_index:
                    fomod_plus_by_archive_index[archive_index] = record
                else:
                    fomod_plus_by_archive_index.pop(archive_index, None)
                    ambiguous_fomod_archive_indexes.add(archive_index)

    # MMT-owned sidecars may contain a selection reconstructed during a prior
    # Wabbajack installation. Accept one only when the exact original list,
    # Mod folder, Wabbajack archive hash/size and ModuleConfig identity match.
    sidecar_report = load_wabbajack_fomod_sidecar(source_path, logger)
    sidecar_applied_count = 0
    sidecar_rejected: list[dict[str, Any]] = []
    for sidecar_item in sidecar_report.get("mods", []) if isinstance(sidecar_report.get("mods"), list) else []:
        if not isinstance(sidecar_item, dict):
            continue
        folder_name = str(sidecar_item.get("modFolder") or "").strip()
        folder_key = folder_name.casefold()
        archive_hash = str(sidecar_item.get("archiveHash") or "")
        module_sha = str(sidecar_item.get("moduleConfigSha256") or "").casefold()
        fomod = sidecar_item.get("fomod") if isinstance(sidecar_item.get("fomod"), dict) else None
        if (not folder_name or folder_key in ambiguous_fomod_folders
                or not _wabbajack_hash_is_valid(archive_hash)
                or not re.fullmatch(r"[0-9a-f]{64}", module_sha)
                or not isinstance(fomod, dict)
                or str(fomod.get("selectionState") or "").casefold() != "known"
                or str(fomod.get("moduleConfigSha256") or "").casefold() != module_sha):
            sidecar_rejected.append({"modFolder": folder_name, "reason": "invalid_or_ambiguous_sidecar_record"})
            continue
        matching_indexes = known_archive_hashes.get(archive_hash, [])
        if len(matching_indexes) != 1:
            sidecar_rejected.append({"modFolder": folder_name, "reason": "archive_hash_not_unique_in_source_list"})
            continue
        archive_index = matching_indexes[0]
        if archive_index not in folder_to_archive_indexes.get(folder_key, []):
            sidecar_rejected.append({"modFolder": folder_name, "reason": "archive_not_linked_to_mod_folder"})
            continue
        archive_row = archives[archive_index]
        try:
            archive_size_value = int(archive_row.get("Size")) if isinstance(archive_row, dict) else -1
        except (TypeError, ValueError, OverflowError):
            archive_size_value = -1
        expected_size = sidecar_item.get("archiveSizeBytes")
        if (not isinstance(expected_size, int) or isinstance(expected_size, bool)
                or archive_size_value != expected_size):
            sidecar_rejected.append({"modFolder": folder_name, "reason": "archive_size_mismatch"})
            continue
        existing = fomod_plus_by_archive_index.get(archive_index)
        if isinstance(existing, dict) and str(existing.get("selectionState") or "").casefold() == "known":
            # Original embedded FOMOD Plus data is the source of truth when it
            # is already complete and uniquely linked.
            continue
        source_record = {
            "id": f"mmt-wabbajack-fomod-sidecar-{archive_index:04d}",
            "modFolder": folder_name, "sourceDataId": None, "sizeBytes": None,
            "wabbajackHash": None, "selectionState": "known",
            "matchingArchiveIndexes": [archive_index], "matchState": "matched_unique_archive",
            "selectionSource": "mmt_wabbajack_sidecar", "moduleConfigSha256": module_sha,
            "fomod": deepcopy(fomod),
        }
        fomod_plus_by_archive_index[archive_index] = source_record
        linked_indexes = list(dict.fromkeys(folder_to_archive_indexes.get(folder_key, [])))
        if len(linked_indexes) == 1 and folder_key not in ambiguous_fomod_folders:
            current_folder_record = fomod_plus_by_folder.get(folder_key)
            if not isinstance(current_folder_record, dict) or str(current_folder_record.get("selectionState") or "").casefold() != "known":
                fomod_plus_by_folder[folder_key] = source_record
        fomod_plus_export_entries.append(source_record)
        sidecar_applied_count += 1

    # Preserve every embedded snapshot in extensions.wabbajack.profiles, but
    # never silently choose the "most complete" one for the generic MMT
    # profile. A single snapshot is unambiguous; multiple snapshots require an
    # explicit user selection made by the GUI (or by an API caller).
    selected_profile_snapshot = None
    if profile_snapshots:
        by_name: dict[str, list[dict[str, Any]]] = {}
        for snapshot in profile_snapshots:
            snapshot_name = str(snapshot.get("sourceProfileName") or "").strip()
            if snapshot_name:
                by_name.setdefault(snapshot_name.casefold(), []).append(snapshot)
        duplicate_names = sorted(name for name, items in by_name.items() if len(items) != 1)
        if duplicate_names:
            raise CollectionTransferError(
                "Wabbajack contains profile snapshot names that are ambiguous ignoring case: "
                + ", ".join(duplicate_names)
            )
        if selected_profile_name is None:
            if len(profile_snapshots) == 1:
                selected_profile_snapshot = profile_snapshots[0]
            elif len(profile_snapshots) > 1:
                raise CollectionTransferError(
                    "This Wabbajack list contains multiple embedded MO2 profile snapshots. "
                    "Select the source profile explicitly before exporting Profile Data JSON."
                )
        else:
            requested_name = str(selected_profile_name).strip()
            matches = by_name.get(requested_name.casefold(), [])
            if len(matches) != 1:
                raise CollectionTransferError(
                    f"Selected Wabbajack source profile snapshot is missing or ambiguous: {requested_name!r}"
                )
            selected_profile_snapshot = matches[0]
    elif selected_profile_name not in (None, ""):
        raise CollectionTransferError(
            "A Wabbajack source profile was selected, but the list contains no verified embedded MO2 profile snapshot."
        )

    manifest = _manifest_base(
        domain, domain, "wabbajack", name,
        description or f"Wabbajack modlist metadata exported without downloading mod archives: {name}.",
    )
    manifest["package"]["name"] = f"{name} - Wabbajack Profile Data"
    manifest["package"]["tags"] = ["metadata-companion", "wabbajack", "analysis-only"]
    manifest["source"].update({
        "applicationVersion": str(document.get("WabbajackVersion") or "") or None,
        "profileName": name,
        "url": readme or website or None,
        "externalId": str(catalog.get("namespacedName") or catalog.get("machineURL") or "") or None,
        "revision": version,
    })
    manifest["game"].update({"displayName": game_type or domain})

    # Hash the original Wabbajack file itself; this does not inspect or fetch any
    # of the referenced mod archives.
    wj_hasher = XXHash64(0)
    with source_path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            wj_hasher.update(block)
    original_record = {
        "fileName": source_path.name,
        "sizeBytes": source_path.stat().st_size,
        "wabbajackHash": wj_hasher.wabbajack_base64(),
        "sha256": _sha256_file(source_path),
        "embeddedMember": str(document.get("_mvtbEmbeddedMember") or "modlist"),
    }

    mod_records: list[dict[str, Any]] = []
    profile_entries: list[dict[str, Any]] = []
    rules: list[dict[str, Any]] = []
    rule_map: list[dict[str, Any]] = []
    native_mods: list[dict[str, Any]] = []
    native_mod_map: list[dict[str, Any]] = []
    all_archive_rows: list[dict[str, Any]] = []
    # The version in an archive entry is often outdated: Wabbajack keeps the one it
    # saw first. The meta.ini of the installed mod names its archive and version.
    meta_by_folder = {
        str(item["target"]).split("/")[1].casefold(): item for item in inline_file_diagnostics
        if item.get("kind") == "mod-meta-ini" and item.get("state") == "verified"}
    version_by_archive = {
        str(item["installationFile"]).casefold(): str(item["version"]) for item in meta_by_folder.values()
        if item.get("installationFile") and item.get("version")}
    archive_mod_records_by_index: dict[int, dict[str, Any]] = {}
    used_mod_refs: set[str] = set()
    for index, raw_archive in enumerate(archives):
        if not isinstance(raw_archive, dict):
            continue
        state = _mapping(raw_archive.get("State"))
        meta_fields = _wabbajack_meta_fields(raw_archive.get("Meta"))
        source_info = _wabbajack_archive_source(state, meta_fields)
        archive_hash = str(raw_archive.get("Hash") or "").strip()
        archive_name = str(raw_archive.get("Name") or f"Wabbajack archive {index + 1}").strip()
        file_name = Path(archive_name.replace("\\", "/")).name
        state_name = source_info.get("name") or meta_fields.get("modname")
        mod_name = str(state_name or Path(file_name).stem or f"Wabbajack archive {index + 1}").strip()
        version_value = version_by_archive.get(file_name.casefold()) or source_info.get("version") or meta_fields.get("version") or meta_fields.get("fileversion")
        author_value = source_info.get("author") or meta_fields.get("author") or author
        # Wabbajack's archive Size is an exact byte count from its list
        # metadata. Preserve an explicit zero, but never turn a missing or
        # malformed value into a false 0-byte archive.
        raw_size = raw_archive.get("Size")
        size_bytes = None
        if raw_size is not None and not isinstance(raw_size, bool):
            try:
                parsed_size = int(raw_size)
                if parsed_size >= 0:
                    size_bytes = parsed_size
            except (TypeError, ValueError, OverflowError):
                size_bytes = None
        archive_directives = directives_by_archive.get(archive_hash, [])
        state_type = str(source_info.get("stateType") or "unknown")
        is_game_file = source_info.get("kind") == "game-file"
        archive_id = f"wabbajack-archive-{index:04d}"
        archive_fomod_statuses = [
            fomod_plus_inline_status_by_folder[folder.casefold()]
            for folder in archive_folders_by_index.get(index, set())
            if folder.casefold() in fomod_plus_inline_status_by_folder
        ]
        if any(value == "unparsed" for value in archive_fomod_statuses):
            fomod_archive_state = "unparsed"
        elif any(value == "detected" for value in archive_fomod_statuses):
            fomod_archive_state = "detected_unmatched"
        elif archive_fomod_statuses:
            fomod_archive_state = "not_present_in_embedded_meta_ini"
        else:
            fomod_archive_state = "not_embedded"
        safe_meta = {key: value for key, value in meta_fields.items()}
        reference = deepcopy(source_info.get("reference") or {})
        # Do not let a Wabbajack CDN definition URL masquerade as a normal
        # browser-download URL. The exact CDN protocol endpoint is preserved
        # in the extension and can be consumed by the dedicated downloader.
        if source_info.get("kind") == "wabbajack-cdn":
            standard_source_url = None
            standard_source_kind = "manual"
        else:
            standard_source_url = source_info.get("url")
            standard_source_kind = source_info.get("kind") or "manual"
        mod_record = {
            "id": archive_id,
            "name": mod_name,
            "archive": {
                "fileName": file_name,
                "format": Path(file_name).suffix.lstrip(".") or None,
                "sha256": None,
                "hash": archive_hash or None,
                "hashAlgorithm": "xxHash64" if archive_hash else None,
                "hashEncoding": "base64" if archive_hash else None,
                "sizeBytes": size_bytes,
                "includedInBundle": False,
                "relativePath": None,
            },
            "identifiers": {
                "nexusModId": source_info.get("modId"),
                "nexusFileId": source_info.get("fileId"),
                "other": {
                    "wabbajackArchiveIndex": index,
                    "wabbajackDownloadStateType": state_type,
                },
            },
            "version": str(version_value) if version_value not in (None, "") else None,
            "categories": [],
            "modType": "game-file" if is_game_file else "mod",
            "source": {
                "kind": standard_source_kind,
                "name": source_info.get("kind") or "manual",
                "url": standard_source_url,
                "site": "nexusmods.com" if source_info.get("kind") == "nexus" else None,
                "externalId": str(source_info.get("modId") or "") or None,
            },
            "dependencies": [], "fomod": None,
            "pluginFiles": [], "fileOverrides": [], "notes": [],
            "extensions": {"wabbajack": {
                "archiveIndex": index,
                "originalArchiveName": archive_name,
                "author": str(author_value) if author_value else None,
                "archiveMetadata": safe_meta,
                "rawMeta": _wabbajack_safe_meta_text(raw_archive.get("Meta")) or None,
                "downloadReference": reference,
                "downloadState": _wabbajack_safe_state(state),
                "installDirectiveCount": len(archive_directives),
                "installDirectives": archive_directives,
            }},
        }
        fomod_plus_match = fomod_plus_by_archive_index.get(index)
        if fomod_plus_match is not None:
            mod_record["fomod"] = deepcopy(fomod_plus_match.get("fomod") or None)
            mod_record["extensions"]["wabbajack"]["fomodPlusMetadataRef"] = fomod_plus_match.get("id")
            mod_record["extensions"]["wabbajack"]["fomodPlusMetadataState"] = fomod_plus_match.get("selectionState")
        else:
            mod_record["extensions"]["wabbajack"]["fomodPlusMetadataState"] = fomod_archive_state

        all_archive_rows.append({
            "archiveIndex": index, "archiveHash": archive_hash or None,
            "fileName": file_name, "originalArchiveName": archive_name, "sizeBytes": size_bytes,
            "downloadStateType": state_type, "kind": source_info.get("kind"),
            "version": str(version_value) if version_value not in (None, "") else None,
            "author": str(author_value) if author_value else None,
            "metadata": safe_meta, "rawMeta": _wabbajack_safe_meta_text(raw_archive.get("Meta")) or None,
            "downloadReference": reference,
            "downloadState": _wabbajack_safe_state(state),
            "isGameFile": bool(is_game_file),
            "fomodPlusMetadataRef": fomod_plus_match.get("id") if fomod_plus_match else None,
            "fomodPlusMetadataState": fomod_plus_match.get("selectionState") if fomod_plus_match else fomod_archive_state,
            "installDirectiveCount": len(archive_directives),
            "installDirectives": archive_directives,
        })
        # Game-file sources (official game archives) are retained losslessly in
        # the Wabbajack extension but are not exposed as installable Collection
        # members, matching Wabbajack's own Collection conversion behavior.
        if is_game_file:
            continue
        base_ref = archive_id
        suffix = 1
        while base_ref in used_mod_refs:
            suffix += 1
            base_ref = f"{archive_id}-{suffix}"
        used_mod_refs.add(base_ref)
        mod_record["id"] = base_ref
        mod_records.append(mod_record)
        archive_mod_records_by_index[index] = mod_record
        native_mod = _native_collection_mod_from_manifest_record(
            mod_record, member_domain(mod_record, domain), optional=False, phase=0)
        # The same stable tag is stored on ICollection.mods and all portable
        # references to this member. Vortex uses it to resolve collection rules
        # even when the member has not yet been downloaded or installed.
        native_source = _mapping(native_mod.get("source"))
        native_source["tag"] = _vortex_collection_member_tag(base_ref)
        native_mod["source"] = native_source
        native_index = len(native_mods)
        native_mods.append(native_mod)
        native_mod_map.append({"nativeIndex": native_index, "modRef": base_ref})
        rule_index = len(rules)
        reference_value = {
            "id": archive_hash or file_name,
            "idHint": mod_name,
            "fileName": file_name,
            "wabbajackArchiveIndex": index,
        }
        if version_value not in (None, ""):
            reference_value["version"] = str(version_value)
        if source_info.get("modId") not in (None, ""):
            reference_value["nexusModId"] = source_info.get("modId")
        if source_info.get("fileId") not in (None, ""):
            reference_value["nexusFileId"] = source_info.get("fileId")
        rules.append({"type": "requires", "reference": reference_value, "phase": 0})
        rule_map.append({"ruleIndex": rule_index, "modRef": base_ref})

    # Wabbajack archives are download/file sources, not MO2 profile members.
    # Rebuild the generic MMT profile list from the embedded modlist.txt so
    # the profile holds one row per actual MO2 mod with its true activation
    # state. Keep archive source records intact for the native Collection and
    # lossless Wabbajack extension; profile members reference their related
    # archive records through their own extension metadata.
    profile_member_records: list[dict[str, Any]] = []
    profile_entries = []
    profile_member_stats = {"active": 0, "deactivated": 0, "unknown": 0, "separators": 0, "withoutArchive": 0}
    if selected_profile_snapshot and selected_profile_snapshot.get("modListState") == "known":
        source_entries = selected_profile_snapshot.get("modEntries") if isinstance(selected_profile_snapshot.get("modEntries"), list) else []
        total_source_rows = len(source_entries)
        for source_index, source_entry in enumerate(source_entries):
            if not isinstance(source_entry, dict):
                continue
            source_name = str(source_entry.get("name") or "").strip()
            if not source_name:
                continue
            if source_name.casefold().endswith("_separator"):
                profile_member_stats["separators"] += 1
                continue
            enabled = source_entry.get("enabled") if isinstance(source_entry.get("enabled"), bool) else None
            archive_indexes = list(dict.fromkeys(folder_to_archive_indexes.get(source_name.casefold(), [])))
            archive_records = [archive_mod_records_by_index[index] for index in archive_indexes if index in archive_mod_records_by_index]
            member_meta = meta_by_folder.get(source_name.casefold()) or {}
            all_archive_records = archive_records
            if len(archive_records) > 1 and member_meta.get("installationFile"):
                # Single files may come from other archives; the mod is the one that MO2 installed.
                archive_records = [item for item in archive_records if str(item["archive"]["fileName"]).casefold()
                                   == str(member_meta["installationFile"]).casefold()] or archive_records
            # Keep archive identity only when it is unique or when every
            # associated archive agrees on the same public identity/version.
            def common_record_field(field_path: tuple[str, ...]) -> Any:
                values: list[Any] = []
                for item in archive_records:
                    value: Any = item
                    for part in field_path:
                        value = value.get(part) if isinstance(value, dict) else None
                    if value not in (None, "") and value not in values:
                        values.append(value)
                return values[0] if len(values) == 1 else None

            common_nexus_mod_id = common_record_field(("identifiers", "nexusModId"))
            common_nexus_file_id = common_record_field(("identifiers", "nexusFileId"))
            common_version = member_meta.get("version") or common_record_field(("version",))
            common_source_kind = common_record_field(("source", "kind"))
            common_source = None
            if common_source_kind:
                source_rows = [item.get("source") for item in archive_records if isinstance(item.get("source"), dict)]
                if source_rows and all(row.get("kind") == common_source_kind for row in source_rows):
                    common_source = deepcopy(source_rows[0])
            unique_archive_record = archive_records[0] if len(archive_records) == 1 else None
            archive_refs = [str(item.get("id") or "") for item in all_archive_records if item.get("id")]
            archive_indexes_safe = [int(index) for index in archive_indexes]
            folder_fomod_key = source_name.replace("\\", "/").strip("/").casefold()
            folder_fomod_plus = fomod_plus_by_folder.get(folder_fomod_key)
            folder_fomod_ambiguous = folder_fomod_key in ambiguous_fomod_folders
            member_fomod = (
                deepcopy(folder_fomod_plus.get("fomod"))
                if isinstance(folder_fomod_plus, dict) and isinstance(folder_fomod_plus.get("fomod"), dict)
                else None if folder_fomod_ambiguous
                else deepcopy(unique_archive_record.get("fomod")) if unique_archive_record else None
            )
            member_fomod_state = (
                "ambiguous_duplicate_target" if folder_fomod_ambiguous
                else folder_fomod_plus.get("selectionState") if isinstance(folder_fomod_plus, dict)
                else unique_archive_record.get("extensions", {}).get("wabbajack", {}).get("fomodPlusMetadataState")
                if unique_archive_record else None
            )
            member_fomod_match_state = (
                "ambiguous_duplicate_target" if folder_fomod_ambiguous
                else folder_fomod_plus.get("matchState") if isinstance(folder_fomod_plus, dict)
                else unique_archive_record.get("extensions", {}).get("wabbajack", {}).get("fomodPlusMetadataState")
                if unique_archive_record else None
            )
            member_id = f"wabbajack-profile-member-{len(profile_member_records):04d}"
            member_record: dict[str, Any] = {
                "id": member_id,
                "name": source_name,
                "archive": deepcopy(unique_archive_record.get("archive")) if unique_archive_record else None,
                "identifiers": {
                    "nexusModId": common_nexus_mod_id,
                    "nexusFileId": common_nexus_file_id,
                    "other": {"wabbajackArchiveRefs": archive_refs, "wabbajackArchiveIndexes": archive_indexes_safe},
                },
                "version": str(common_version) if common_version is not None else None,
                "categories": deepcopy(unique_archive_record.get("categories") or []) if unique_archive_record else [],
                "modType": "mod",
                "source": deepcopy(common_source) if common_source else {"kind": "manual", "name": "wabbajack-profile-member"},
                "dependencies": [],
                "fomod": member_fomod,
                "pluginFiles": [], "fileOverrides": [], "notes": [],
                "extensions": {"wabbajack": {
                    "profileMember": True,
                    "sourceProfileName": selected_profile_snapshot.get("sourceProfileName"),
                    "sourceFolderName": source_name,
                    "sourceMarker": source_entry.get("marker"),
                    "sourceEnabled": enabled,
                    "archiveRefs": archive_refs,
                    "archiveIndexes": archive_indexes_safe,
                    "archiveAssociationCount": len(archive_refs),
                    "archiveIdentityAmbiguous": len(archive_refs) > 1,
                    "fomodPlusMetadataRef": folder_fomod_plus.get("id") if isinstance(folder_fomod_plus, dict) else None,
                    "fomodPlusMetadataState": member_fomod_state,
                    "fomodPlusMetadataMatchState": member_fomod_match_state,
                }},
            }
            # A folder with no archive directive can still be a genuine MO2
            # profile member (e.g. a metadata/separator-support mod). Do not
            # discard it just because it has no archive-backed file entries.
            if not all_archive_records:
                profile_member_stats["withoutArchive"] += 1
            profile_member_records.append(member_record)
            # MO2 modlist.txt is stored in reverse left-pane order: the first
            # row has the greatest numeric priority and the last row is zero.
            priority = total_source_rows - 1 - source_index
            profile_entries.append({
                "modRef": member_id,
                "enabled": enabled,
                "priority": priority,
                "installPhase": None,
                "separator": None,
                **({"fomod": deepcopy(member_fomod)} if isinstance(member_fomod, dict) else {}),
            })
            if enabled is True:
                profile_member_stats["active"] += 1
            elif enabled is False:
                profile_member_stats["deactivated"] += 1
            else:
                profile_member_stats["unknown"] += 1

    native_mod_rules, native_order_diagnostics = _wabbajack_native_mod_order_rules(
        profile_entries,
        profile_member_records,
        native_mods,
        native_mod_map,
        game_id=domain,
        directives=directives,
        archive_rows=all_archive_rows,
    )
    logger.info(
        "Wabbajack planned file-overlap candidates collected (not applied): native_members=%d mapped=%d ambiguous=%d without_profile_order=%d overlap_pairs=%d candidate_member_pairs=%d",
        native_order_diagnostics["nativeMembers"],
        native_order_diagnostics["orderMappedMembers"],
        native_order_diagnostics["ambiguousArchiveMembers"],
        native_order_diagnostics["membersWithoutProfileOrder"],
        native_order_diagnostics["fileOverlapPairCount"],
        native_order_diagnostics["candidateNativeMemberPairCount"],
    )
    native_info = {
        "author": "Anonymous", "authorUrl": website,
        "name": name, "description": description or f"Wabbajack modlist for {game_type}.",
        "installInstructions": "Metadata-only export. The original Wabbajack installer is retained separately; no mod archives were downloaded.",
        "domainName": domain,
    }
    native_collection = {"info": native_info, "mods": native_mods}
    collection_ext = {
        "origin": "wabbajack-modlist",
        "name": name, "version": version,
        "author": "Anonymous", "uploader": "Anonymous",
        "recommendNewProfile": True,
        "installMode": {}, "rules": rules, "ruleMap": rule_map,
        "nativeModMap": native_mod_map,
        "nativeCollection": sanitize_collection_value(native_collection),
        "nativeModRules": sanitize_collection_value(native_mod_rules),
        "wabbajackOrderMapping": sanitize_collection_value(native_order_diagnostics),
        "privacy": {"localPathsRemoved": True, "personalIdentityFieldsRemoved": True},
    }
    manifest["mods"] = [*mod_records, *profile_member_records]
    profile_plugin_order = list(selected_profile_snapshot.get("pluginOrder") or []) if selected_profile_snapshot else []
    profile_settings: dict[str, Any] = {"iniTweaks": [], "conflictRules": [], "loadOrderRules": [], "tools": []}
    if selected_profile_snapshot:
        if selected_profile_snapshot.get("pluginsTxt") is not None:
            profile_settings["pluginsTxt"] = selected_profile_snapshot.get("pluginsTxt")
        if selected_profile_snapshot.get("loadorderTxt") is not None:
            profile_settings["loadorderTxt"] = selected_profile_snapshot.get("loadorderTxt")
        profile_settings["sourceProfileName"] = selected_profile_snapshot.get("sourceProfileName")
        profile_settings["pluginActivationState"] = selected_profile_snapshot.get("pluginActivationState")
        profile_settings["pluginOrderState"] = selected_profile_snapshot.get("pluginOrderState")
    source_profile_name = str(selected_profile_snapshot.get("sourceProfileName") or name) if selected_profile_snapshot else name
    manifest["profiles"] = [{
        "id": f"wabbajack-{_safe_id(source_profile_name, 'profile')}",
        "name": source_profile_name, "manager": "mo2", "gameDomain": domain,
        "mods": profile_entries,
        "pluginOrder": profile_plugin_order,
        "settings": profile_settings,
        "extensions": {"wabbajack": {
            "sourceProfile": deepcopy(selected_profile_snapshot) if selected_profile_snapshot else None,
            "sourceProfileName": source_profile_name,
            "profileMemberCount": len(profile_entries),
            "profileMemberStats": dict(profile_member_stats),
        }},
    }]
    digest_counts = directive_type_counts
    manifest["extensions"] = {
        "transferSelection": normalize_selection(None),
        "vortexCollection": deepcopy(collection_ext),
        "wabbajack": {
            "format": "mmtb-wabbajack-modlist-analysis",
            "schemaVersion": 1,
            "analysisOnly": True,
            "modArchivesDownloaded": False,
            "originalList": original_record,
            "metadata": {
                "name": name, "author": author, "description": description,
                "version": version, "gameType": game_type,
                "gameDomain": domain, "wabbajackVersion": str(document.get("WabbajackVersion") or ""),
                "readme": readme, "website": website, "community": community,
                "isNsfw": bool(document.get("IsNSFW", False)),
                "otherGames": sanitize_collection_value(document.get("OtherGames") or []),
                "image": sanitize_collection_value(document.get("Image")),
                "sourceFields": sanitize_collection_value({
                    key: value for key, value in document.items()
                    if str(key).casefold() not in {"archives", "directives"}
                    and not str(key).startswith("_mvtb")
                }),
            },
            "archiveCount": len(all_archive_rows),
            "modCount": len(mod_records),
            "profileMemberCount": len(profile_member_records),
            "profileMemberStats": dict(profile_member_stats),
            "gameFileArchiveCount": sum(1 for entry in all_archive_rows if entry.get("isGameFile")),
            "directiveCount": len(safe_directives),
            "directiveTypeCounts": digest_counts,
            "archiveHashResolution": {
                "exact": archive_hash_resolution_counts["exact"],
                "ambiguous": archive_hash_resolution_counts["ambiguous"],
                "unresolved": archive_hash_resolution_counts["unresolved"],
                "invalidArchiveHashEntryCount": sum(len(items) for items in invalid_archive_hashes.values()),
                "diagnostics": archive_hash_resolution_diagnostics,
            },
            "archives": all_archive_rows,
            "directives": safe_directives,
            "profiles": profile_snapshots,
            "selectedProfileSnapshotName": (
                selected_profile_snapshot.get("sourceProfileName") if selected_profile_snapshot else None
            ),
            "profileMetadataSummary": {
                "profilesFound": len(profile_snapshots),
                "pluginProfilesWithActivation": sum(1 for item in profile_snapshots if item.get("pluginActivationState") == "known"),
                "pluginProfilesWithOrder": sum(1 for item in profile_snapshots if item.get("pluginOrder")),
                "activePluginCount": sum(len(item.get("activePlugins") or []) for item in profile_snapshots),
                "disabledPluginCount": sum(len(item.get("disabledPlugins") or []) for item in profile_snapshots),
                "pluginOrderEntryCount": sum(len(item.get("pluginOrder") or []) for item in profile_snapshots),
                "activeModCount": sum(len(item.get("activeMods") or []) for item in profile_snapshots),
                "disabledModCount": sum(len(item.get("disabledMods") or []) for item in profile_snapshots),
                "sourceProfileName": selected_profile_snapshot.get("sourceProfileName") if selected_profile_snapshot else None,
            },
            "fomodPlus": {
                "available": bool(fomod_plus_export_entries),
                "detected": any(bool(item.get("fomodPlusPresent")) for item in inline_file_diagnostics),
                "source": "Wabbajack embedded InlineFile mods/<mod>/meta.ini [Plugins] FOMOD Plus\\fomod",
                "entryCount": len(fomod_plus_export_entries),
                "mmtSidecarStatus": sidecar_report.get("status"),
                "mmtSidecarAppliedCount": sidecar_applied_count,
                "mmtSidecarRejectedCount": len(sidecar_rejected),
                "mmtSidecarRejected": sidecar_rejected,
                "unparsedCount": sum(1 for item in inline_file_diagnostics if item.get("fomodPlusState") == "unparsed"),
                "matchedArchiveCount": sum(1 for item in fomod_plus_export_entries if item.get("matchState") == "matched_unique_archive"),
                "entries": fomod_plus_export_entries,
                "note": "Entries come from FOMOD Plus data embedded in MO2 meta.ini or were worked out by MMT from the file assignments of the list and local archives. Choices of mods whose archive is not available locally are missing.",
            },
            "inlineFileDiagnostics": inline_file_diagnostics,
            "catalogue": {
                "namespacedName": str(catalog.get("namespacedName") or "") or None,
                "repositoryName": str(catalog.get("repositoryName") or "") or None,
                "catalogStatus": str(catalog.get("catalogStatus") or "") or None,
                "statusLabel": str(catalog.get("statusLabel") or "") or None,
            },
        },
    }
    create_portable_collection_json(output_path, manifest, logger)
    checked = inspect_bundle(output_path, logger)
    active_plugin_count = sum(len(item.get("activePlugins") or []) for item in profile_snapshots)
    plugin_order_count = sum(len(item.get("pluginOrder") or []) for item in profile_snapshots)
    logger.info(
        "Wabbajack metadata-only Profile Data JSON exported: list=%s archives=%d mods=%d directives=%d "
        "profiles=%d active_plugins=%d plugin_order=%d fomod_plus=%d output=%s",
        name, len(all_archive_rows), len(mod_records), len(safe_directives), len(profile_snapshots),
        active_plugin_count, plugin_order_count, len(fomod_plus_export_entries), output_path,
    )
    return {
        "output": str(output_path), "collectionName": name,
        "archives": len(all_archive_rows), "mods": len(profile_entries),
        "archiveRecords": len(mod_records),
        "profileMembers": len(profile_entries),
        "profileActiveMods": profile_member_stats["active"],
        "profileDeactivatedMods": profile_member_stats["deactivated"],
        "archiveHashExact": archive_hash_resolution_counts["exact"],
        "archiveHashUnresolved": archive_hash_resolution_counts["unresolved"],
        "directives": len(safe_directives), "profiles": len(profile_snapshots),
        "activePlugins": active_plugin_count, "pluginOrderEntries": plugin_order_count,
        "fomodPlusEntries": len(fomod_plus_export_entries),
        "fomodPlusAvailable": bool(fomod_plus_export_entries),
        "selectedProfileSnapshot": (
            selected_profile_snapshot.get("sourceProfileName") if selected_profile_snapshot else None
        ),
        "fomodPlusUnparsedCount": sum(1 for item in inline_file_diagnostics if item.get("fomodPlusState") == "unparsed"),
        "fomodPlusMatched": sum(1 for item in fomod_plus_export_entries if item.get("matchState") == "matched_unique_archive"),
        "fomodPlusSidecarStatus": sidecar_report.get("status"),
        "fomodPlusSidecarApplied": sidecar_applied_count,
        "fomodPlusSidecarRejected": len(sidecar_rejected),
        "integrity": checked.get("integrity"),
        "originalFile": original_record,
    }

def export_vortex_collection_bundle(state: dict[str, Any], collection_id: str, output: str | Path,
                                    logger: logging.Logger, selection: dict[str, bool] | None = None,
                                    *, source_root: str | Path | None = None,
                                    progress_callback: Callable[..., Any] | None = None,
                                    fomod_enrichment_callback: Callable[[dict[str, Any]], str] | None = None) -> dict[str, Any]:
    output = _profile_data_json_output_path(output)
    matches = [item for item in list_vortex_collections(state) if item["id"] == collection_id or item["key"] == collection_id]
    if not matches:
        raise CollectionTransferError(f"Vortex collection not found: {collection_id}")
    collection = matches[0]
    manifest = _manifest_for_collection(
        state, collection, selection, logger, source_root=source_root,
    )
    chosen = normalize_selection(selection)
    fomod_summary = None
    if chosen.get("fomod", True):
        fomod_summary = _apply_collection_fomod_archive_check(
            state, str(collection.get("gameId") or ""), source_root,
            manifest, logger, progress_callback=progress_callback,
            fomod_enrichment_callback=fomod_enrichment_callback,
            verify_fomod_archive=bool(chosen.get("fomod_archive_check")),
            reconstruct_fomod=bool(chosen.get("reconstruct_fomod")),
            convert_vortex_fomod_to_mo2_plus=bool(chosen.get("vortex_fomod_to_mo2_plus")),
        )
    source_key_to_ref = {
        str(_mapping(_mapping(_mapping(record.get("extensions")).get("vortex")).get("provenance")).get("vortexModKey")
            or _mapping(_mapping(record.get("extensions")).get("vortex")).get("vortexModKey") or ""): str(record.get("id") or "")
        for record in manifest.get("mods", []) if isinstance(record, dict)
    }
    strip_local_vortex_mod_keys(manifest, source_key_to_ref)
    output_path = create_portable_collection_json(output, manifest, logger)
    checked = inspect_bundle(output_path, logger)
    if checked.get("modCount") != len(manifest["mods"]):
        raise CollectionTransferError("Collection export verification failed: exported mod count differs.")
    return {"output": str(output_path), "collectionId": collection_id,
            "collectionName": collection["name"], "rules": len(collection["rules"]),
            "mods": len(manifest["mods"]), "integrity": checked.get("integrity"),
            "sourceModKeys": {ref: key for key, ref in source_key_to_ref.items() if key},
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
    # The canonical archive record carries the filename paired with the
    # physical byte size. Prefer it over any stale Vortex sidecar filename.
    if archive.get("fileName") not in (None, ""):
        attrs["fileName"] = archive.get("fileName")
    else:
        attrs.setdefault("fileName", meta.get("fileName") or download.get("fileName"))
    attrs.setdefault("fileMD5", archive.get("fileMD5") or record.get("metadata", {}).get("fileMD5")
                      if isinstance(record.get("metadata"), dict) else archive.get("fileMD5"))
    attrs.setdefault("logicalFileName", meta.get("logicalFileName") or meta.get("logicalFilename"))
    attrs.setdefault("version", record.get("version") or meta.get("fileVersion") or meta.get("version"))
    attrs.setdefault("modId", identifiers.get("nexusModId") or details.get("modId"))
    attrs.setdefault("fileId", identifiers.get("nexusFileId") or details.get("fileId"))
    attrs.setdefault("author", record.get("metadata", {}).get("author") if isinstance(record.get("metadata"), dict) else None)
    archive_size = archive.get("sizeBytes")
    if archive_size not in (None, ""):
        attrs["fileSize"] = archive_size
    elif attrs.get("fileSize") in (None, "") and meta.get("fileSizeBytes") not in (None, ""):
        attrs["fileSize"] = meta.get("fileSizeBytes")
    attrs.setdefault("name", record.get("name") or attrs.get("customFileName") or attrs.get("modName"))
    return {key: value for key, value in attrs.items() if value not in (None, "")}


def _add_vortex_dependencies(mod: dict[str, Any], attributes: dict[str, Any]) -> None:
    """Keep the dependency data of an installed mod, as Profile Transfer does."""
    from .companion import _convert_dependency
    from .vortex_files import _VORTEX_DEPENDENCY_FIELD_TYPES, _dependencies

    known, source_field, dependencies = _dependencies([attributes])
    mod["dependencies"] = [item for item in map(_convert_dependency, dependencies) if item]
    names = {name.casefold() for name in _VORTEX_DEPENDENCY_FIELD_TYPES} | {
        "mvtbvortexdependencymetadata", "mvtbnexusfilerequirements", "mvtbnexusmodpagerequirements"}
    kept = {
        key: sanitize_collection_value(value, key=key) for key, value in attributes.items()
        if str(key).casefold() in names and value not in (None, "", [], {})
    }
    mod["extensions"]["vortex"].update({"dependenciesKnown": known, "dependenciesSourceField": source_field})
    if kept:
        mod["extensions"]["vortex"]["modAttributes"] = kept
    for field, name in (("nexusFileRequirements", "mvtbNexusFileRequirements"),
                        ("nexusModPageRequirements", "mvtbNexusModPageRequirements")):
        if isinstance(kept.get(name), dict):
            mod[field] = deepcopy(kept[name])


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
        source["instructions"] = _MANUAL_WITHOUT_SOURCE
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
    # archive.sizeBytes is the paired physical archive measurement. Generic
    # Nexus/Vortex metadata.fileSize is only a fallback and must not override it.
    size = archive.get("sizeBytes")
    if size in (None, ""):
        size = metadata.get("fileSize")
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


def _vortex_collection_member_tag(member_ref: str) -> str:
    """Return a stable, member-unique tag shared by collection mods and rules."""
    value = str(member_ref or "").strip()
    digest = hashlib.sha256(("mmt-vortex-collection-member-tag:" + value).encode("utf-8")).hexdigest()
    return "mmt-" + digest[:24]


def _vortex_collection_member_id_hint(member_ref: str) -> str:
    """Provide a deterministic unique row key for portable, not-yet-installed members.

    Vortex's collection editor keys unresolved rows by ``reference.idHint``. This
    is only a lookup hint: Vortex still falls back to the portable Nexus/file
    identity when no local mod with this key exists. It is not a replacement for
    ``repo``, ``fileMD5``, or the other actual member identity fields.
    """
    value = str(member_ref or "").strip()
    digest = hashlib.sha256(("mmt-vortex-collection-member-row:" + value).encode("utf-8")).hexdigest()
    return "mmt-collection-member-" + digest[:24]


def _native_collection_member_rule(native_mod: dict[str, Any], game_id: str | None = None,
                                   *, optional: bool | None = None,
                                   member_ref: str | None = None) -> dict[str, Any]:
    """Mirror Vortex collectionModToRule() for required/recommended membership.

    ``member_ref`` is an MMT manifest key, not a Nexus identifier. It is used
    only to create a collision-resistant local display hint for Vortex and, when
    the descriptor lacks a tag, a stable per-member tag. Portable Nexus/file
    identity fields are never replaced by these MMT-local values.
    """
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
    if game_id and source_type != "bundle":
        # Like Vortex, use its own game ID: it compares this text with its downloads.
        reference["gameId"] = str(game_id)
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
    tag = source.get("tag")
    if tag in (None, ""):
        tag = (_vortex_collection_member_tag(member_ref) if member_ref
               else hashlib.sha256(f"{name}|{native_mod.get('version')}|{source_type}".encode()).hexdigest()[:8])
    reference["tag"] = str(tag)
    if member_ref:
        reference["idHint"] = _vortex_collection_member_id_hint(member_ref)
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
            "instructions": source.get("instructions") or _MANUAL_INSTALL,
            "mode": source_type,
        }
    mod_type = _mapping(native_mod.get("details")).get("type")
    extra = {
        "name": name, "version": str(native_mod.get("version") or "1.0.0"),
        "author": native_mod.get("author"),
        # Vortex sets this as the mod type. It calls normal mods "" and would not deploy "mod".
        "type": None if mod_type in {"mod", "game-file"} else mod_type,
        "category": _mapping(native_mod.get("details")).get("category"),
        "url": source.get("url"), "instructions": source.get("instructions"),
        "phase": native_mod.get("phase", 0),
        "localPath": f"bundled/{source.get('fileExpression')}" if source_type == "bundle" else None,
    }
    choices = native_mod.get("choices")
    if isinstance(choices, dict) and choices.get("type") == "fomod" and choices.get("options"):
        result["installerChoices"] = deepcopy(choices)
    result["extra"] = {key: sanitize_collection_value(value) for key, value in extra.items() if value not in (None, "")}
    phase = int(native_mod.get("phase") or 0)
    if phase > 0:
        result["phase"] = phase
    return sanitize_collection_value(result)


def _ensure_unique_wabbajack_membership_row_keys(
    membership_rules: list[dict[str, Any]],
    collection_entries: list[dict[str, Any]],
    *,
    reserved_local_ids: set[str] | None = None,
) -> list[str]:
    """Give every unresolved Wabbajack member a unique Vortex editor row key.

    Vortex's current ModsEditPage keys an unresolved member by
    ``reference.idHint``. It keys a resolved member by its real local mod ID.
    We therefore preserve actual local IDs, reject two different collection
    members mapped to the same installed record, and replace only non-local
    hints with deterministic, per-member values. The portable Nexus/file
    identity on each reference remains unchanged.
    """
    if len(membership_rules) != len(collection_entries):
        raise CollectionTransferError(
            "Wabbajack Collection membership rules do not cover every expected native member. "
            f"Expected {len(collection_entries)}, generated {len(membership_rules)}."
        )

    local_ids: list[str] = []
    for rule in membership_rules:
        reference = _mapping(_mapping(rule).get("reference"))
        local_id = str(reference.get("id") or "").strip()
        if local_id:
            local_ids.append(local_id)
    duplicate_local_ids = sorted({value for value in local_ids if local_ids.count(value) > 1})
    if duplicate_local_ids:
        raise CollectionTransferError(
            "Two or more Wabbajack Collection members resolved to the same installed Vortex mod record; "
            "Vortex would collapse those rows. Conflicting target IDs: " + ", ".join(duplicate_local_ids[:8])
        )

    used_keys = set(local_ids)
    used_keys.update(str(value) for value in (reserved_local_ids or set()) if str(value).strip())
    row_keys: list[str] = []
    seen_member_refs: set[str] = set()
    for index, (rule, entry) in enumerate(zip(membership_rules, collection_entries)):
        member_ref = str(_mapping(entry).get("modRef") or "").strip()
        if not member_ref or member_ref in seen_member_refs:
            raise CollectionTransferError(
                f"Wabbajack Collection membership entry #{index + 1} has a missing or duplicate modRef."
            )
        seen_member_refs.add(member_ref)
        reference = _mapping(_mapping(rule).get("reference"))
        local_id = str(reference.get("id") or "").strip()
        if local_id:
            row_key = local_id
        else:
            base_hint = _vortex_collection_member_id_hint(member_ref)
            row_key = base_hint
            suffix = 1
            while row_key in used_keys:
                suffix += 1
                row_key = f"{base_hint}-{suffix}"
            # This is deliberately not a mod key from another Vortex instance.
            # It only gives the unresolved row a stable unique table identity;
            # Vortex still matches it through the untouched portable fields.
            reference["idHint"] = row_key
        if row_key in row_keys:
            raise CollectionTransferError(
                "Wabbajack Collection contains duplicate Vortex member row identities; "
                f"the duplicate key is '{row_key}'."
            )
        used_keys.add(row_key)
        row_keys.append(row_key)
    return row_keys


def _wabbajack_native_mod_order_rules(
    profile_entries: list[dict[str, Any]],
    profile_member_records: list[dict[str, Any]],
    native_mods: list[dict[str, Any]],
    native_mod_map: list[dict[str, Any]],
    *,
    game_id: str | None = None,
    directives: list[dict[str, Any]] | None = None,
    archive_rows: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return planned Wabbajack overlap candidates, never active sort rules.

    MO2's embedded modlist provides relative priorities and Wabbajack install
    directives provide planned destination paths. Those paths are useful
    candidate evidence, but they do not prove that the files actually exist in
    the target Vortex staging folders after native installation. This function
    therefore emits diagnostics only. A later post-install scan must verify
    actual target staging inventories before creating profile-scoped Variant-2
    relationships. Ambiguous archive ownership and equal priorities remain
    diagnostics and never fall back to an all-priority chain.
    """
    mods_by_profile_ref = {
        str(item.get("id") or ""): item
        for item in profile_member_records
        if isinstance(item, dict) and item.get("id")
    }
    profile_entry_by_ref: dict[str, dict[str, Any]] = {}
    archive_to_profile_refs: dict[str, set[str]] = {}
    folder_to_profile_refs: dict[str, set[str]] = {}
    folder_display_names: dict[str, str] = {}

    for entry in profile_entries:
        if not isinstance(entry, dict):
            continue
        profile_ref = str(entry.get("modRef") or "").strip()
        if not profile_ref or profile_ref not in mods_by_profile_ref:
            continue
        raw_priority = entry.get("priority")
        try:
            if isinstance(raw_priority, bool) or raw_priority is None or str(raw_priority).strip() == "":
                continue
            priority = int(raw_priority)
        except (TypeError, ValueError, OverflowError):
            continue
        profile_entry_by_ref[profile_ref] = {**entry, "priority": priority}
        wabbajack_ext = _mapping(_mapping(mods_by_profile_ref[profile_ref].get("extensions")).get("wabbajack"))
        source_folder = str(wabbajack_ext.get("sourceFolderName") or mods_by_profile_ref[profile_ref].get("name") or "").strip()
        if source_folder:
            folder_key = source_folder.replace("\\", "/").casefold()
            folder_to_profile_refs.setdefault(folder_key, set()).add(profile_ref)
            folder_display_names.setdefault(folder_key, source_folder)
        archive_refs = wabbajack_ext.get("archiveRefs")
        if isinstance(archive_refs, list):
            for raw_ref in archive_refs:
                archive_ref = str(raw_ref or "").strip()
                if archive_ref:
                    archive_to_profile_refs.setdefault(archive_ref, set()).add(profile_ref)

    native_mod_by_ref: dict[str, dict[str, Any]] = {}
    for map_item in native_mod_map:
        if not isinstance(map_item, dict):
            continue
        try:
            native_index = int(map_item.get("nativeIndex"))
        except (TypeError, ValueError, OverflowError):
            continue
        member_ref = str(map_item.get("modRef") or "").strip()
        if member_ref and 0 <= native_index < len(native_mods) and isinstance(native_mods[native_index], dict):
            native_mod_by_ref[member_ref] = native_mods[native_index]

    ambiguous_refs = sum(1 for refs in archive_to_profile_refs.values() if len(refs) > 1)
    unlinked_refs = sum(1 for ref in native_mod_by_ref if not archive_to_profile_refs.get(ref))

    # Build an unambiguous owner-to-native-member map. Archive refs claimed by
    # more than one profile folder are intentionally excluded.
    native_refs_by_profile_ref: dict[str, list[str]] = {}
    for archive_ref, profile_refs in archive_to_profile_refs.items():
        if len(profile_refs) != 1 or archive_ref not in native_mod_by_ref:
            continue
        profile_ref = next(iter(profile_refs))
        if profile_ref in profile_entry_by_ref:
            native_refs_by_profile_ref.setdefault(profile_ref, []).append(archive_ref)

    # Normalize target paths as Windows MO2 paths and ignore MMT/MO2 metadata
    # files that do not represent game-file overwrite evidence.
    # Current Wabbajack directives that write a concrete destination path.
    # TransformedTexture inherits FromArchive; MergedPatch writes its merged
    # output to Directive.To. Unknown future types are handled separately below.
    file_directive_types = {
        "fromarchive", "patchedfromarchive", "transformedtexture",
        "inlinefile", "remappedinlinefile", "propertyfile", "createbsa", "mergedpatch",
    }
    metadata_names = {"meta.ini", "modlist.txt", "plugins.txt", "loadorder.txt"}
    metadata_suffixes = (".modgroups", ".mohidden", ".mmtmeta", ".mmt.json")
    files_by_folder: dict[str, set[str]] = {}
    unresolved_target_folders = 0
    ambiguous_target_folders = 0
    file_directive_count = 0
    metadata_directive_excluded = 0
    non_mod_directive_count = 0
    ignored_directive_type_count = 0
    unknown_output_directive_count = 0
    unknown_output_directive_types: set[str] = set()
    unknown_output_folders: set[str] = set()
    for directive in directives or []:
        if not isinstance(directive, dict):
            continue
        raw_type = str(directive.get("$type") or directive.get("type") or "").split(",", 1)[0]
        directive_type = raw_type.strip().casefold()
        known_output_type = directive_type in file_directive_types
        if not known_output_type:
            ignored_directive_type_count += 1
        target = str(directive.get("To") or "").replace("\\", "/").strip()
        parts = [part for part in target.split("/") if part not in {"", "."}]
        if len(parts) < 3 or parts[0].casefold() != "mods":
            non_mod_directive_count += 1
            continue
        if any(part == ".." for part in parts) or ":" in parts[0]:
            unresolved_target_folders += 1
            continue
        folder_key = parts[1].casefold()
        owner_refs = folder_to_profile_refs.get(folder_key, set())
        if len(owner_refs) != 1:
            if len(owner_refs) > 1:
                ambiguous_target_folders += 1
            else:
                unresolved_target_folders += 1
            continue
        relative_parts = parts[2:]
        relative_path = "/".join(relative_parts).strip("/")
        if not relative_path or relative_path.casefold() in metadata_names or relative_path.casefold().endswith(metadata_suffixes):
            metadata_directive_excluded += 1
            continue
        if not known_output_type:
            # A future/unknown directive with a mod destination may write a
            # file that is absent from the known inventory. Do not ignore it
            # and then infer overlaps from an incomplete folder inventory.
            unknown_output_directive_count += 1
            unknown_output_directive_types.add(raw_type.strip() or "unknown")
            unknown_output_folders.add(folder_key)
            continue
        folder_files = files_by_folder.setdefault(folder_key, set())
        folder_files.add(relative_path.casefold())
        file_directive_count += 1

    folder_keys = sorted(set(files_by_folder) | unknown_output_folders)
    file_overlap_pairs: list[dict[str, Any]] = []
    candidate_member_pairs: set[tuple[str, str]] = set()
    same_priority_pairs_skipped = 0
    overlaps_without_native_members = 0

    overlap_pairs_skipped_for_unknown_directives = 0
    for index, first_folder in enumerate(folder_keys):
        if first_folder in unknown_output_folders:
            overlap_pairs_skipped_for_unknown_directives += max(0, len(folder_keys) - index - 1)
            continue
        first_refs = folder_to_profile_refs.get(first_folder, set())
        if len(first_refs) != 1:
            continue
        first_profile_ref = next(iter(first_refs))
        first_entry = profile_entry_by_ref.get(first_profile_ref)
        if first_entry is None:
            continue
        for second_folder in folder_keys[index + 1:]:
            if second_folder in unknown_output_folders:
                overlap_pairs_skipped_for_unknown_directives += 1
                continue
            second_refs = folder_to_profile_refs.get(second_folder, set())
            if len(second_refs) != 1:
                continue
            second_profile_ref = next(iter(second_refs))
            if first_profile_ref == second_profile_ref:
                continue
            second_entry = profile_entry_by_ref.get(second_profile_ref)
            if second_entry is None:
                continue
            shared_paths = files_by_folder[first_folder] & files_by_folder[second_folder]
            if not shared_paths:
                continue
            first_priority = int(first_entry["priority"])
            second_priority = int(second_entry["priority"])
            if first_priority == second_priority:
                same_priority_pairs_skipped += 1
                continue

            if first_priority < second_priority:
                earlier_folder, later_folder = first_folder, second_folder
                earlier_profile_ref, later_profile_ref = first_profile_ref, second_profile_ref
                earlier_priority, later_priority = first_priority, second_priority
            else:
                earlier_folder, later_folder = second_folder, first_folder
                earlier_profile_ref, later_profile_ref = second_profile_ref, first_profile_ref
                earlier_priority, later_priority = second_priority, first_priority

            earlier_native_refs = sorted(set(native_refs_by_profile_ref.get(earlier_profile_ref, [])), key=str.casefold)
            later_native_refs = sorted(set(native_refs_by_profile_ref.get(later_profile_ref, [])), key=str.casefold)
            if not earlier_native_refs or not later_native_refs:
                overlaps_without_native_members += 1
            else:
                for later_ref in later_native_refs:
                    for earlier_ref in earlier_native_refs:
                        if later_ref != earlier_ref:
                            candidate_member_pairs.add((later_ref, earlier_ref))

            examples = sorted(shared_paths)[:5]
            file_overlap_pairs.append({
                "earlierSourceFolder": folder_display_names.get(earlier_folder, earlier_folder),
                "laterSourceFolder": folder_display_names.get(later_folder, later_folder),
                "earlierProfileMemberRef": earlier_profile_ref,
                "laterProfileMemberRef": later_profile_ref,
                "earlierPriority": earlier_priority,
                "laterPriority": later_priority,
                "sharedPathCount": len(shared_paths),
                "sharedPathExamples": examples,
                "earlierMembers": len(earlier_native_refs),
                "laterMembers": len(later_native_refs),
                "evidenceStage": "planned_wabbajack_directive_targets",
                "applicationReady": False,
            })

    mapped_member_refs = {ref for pair in candidate_member_pairs for ref in pair}
    mapped_priorities = {
        int(profile_entry_by_ref[profile_ref]["priority"])
        for profile_ref in profile_entry_by_ref
        if any(ref in mapped_member_refs for ref in native_refs_by_profile_ref.get(profile_ref, []))
    }
    diagnostics = {
        "source": "wabbajack-install-directive-overlap-candidates",
        "mappingStrategy": "planned-shared-mod-relative-file-paths-only",
        "direction": "higher_mo2_priority_after_lower_mo2_priority",
        "nativeMembers": len(native_mod_by_ref),
        "orderMappedMembers": len(mapped_member_refs),
        "ambiguousArchiveMembers": ambiguous_refs,
        "membersWithoutProfileOrder": unlinked_refs,
        "orderedPriorityGroups": len(mapped_priorities),
        "profileFoldersWithFileEvidence": len(files_by_folder),
        "fileProducingDirectives": file_directive_count,
        "metadataDirectivesExcluded": metadata_directive_excluded,
        "nonModTargetDirectives": non_mod_directive_count,
        "unresolvedTargetFolders": unresolved_target_folders,
        "ambiguousTargetFolders": ambiguous_target_folders,
        "ignoredDirectiveTypes": ignored_directive_type_count,
        "unknownOutputDirectiveCount": unknown_output_directive_count,
        "unknownOutputDirectiveTypes": sorted(unknown_output_directive_types, key=str.casefold),
        "foldersWithUnknownOutputDirectives": sorted(unknown_output_folders),
        "overlapPairsSkippedForUnknownDirectives": overlap_pairs_skipped_for_unknown_directives,
        "fileEvidenceCompleteForKnownFolders": not unknown_output_folders,
        "samePriorityOverlapPairsSkipped": same_priority_pairs_skipped,
        "overlapPairsWithoutNativeMembers": overlaps_without_native_members,
        "fileOverlapPairs": file_overlap_pairs,
        "fileOverlapPairCount": len(file_overlap_pairs),
        "candidateNativeMemberPairCount": len(candidate_member_pairs),
        "candidateNativeMemberPairs": [
            {"laterModRef": later_ref, "earlierModRef": earlier_ref}
            for later_ref, earlier_ref in sorted(candidate_member_pairs, key=lambda pair: (pair[0].casefold(), pair[1].casefold()))
        ],
        "nativeModRulesGenerated": 0,
        "rulesReadyForApplication": False,
        "fileEvidenceAvailable": bool(directives),
        "fileEvidenceStage": "planned_wabbajack_directive_targets_only",
        "postInstallStagingScanRequired": True,
    }
    return [], diagnostics


_WABBAJACK_STAGING_METADATA_NAMES = {
    "meta.ini", "modlist.txt", "plugins.txt", "loadorder.txt",
}
_WABBAJACK_STAGING_METADATA_SUFFIXES = (
    ".mohidden", ".modgroups", ".mmtmeta", ".mmt.json",
)


def _scan_vortex_staging_mod_files(staging_folder: str | Path) -> dict[str, Any]:
    """Return a conservative, complete inventory of regular files in one Vortex staging folder.

    Directory traversal never follows symlinks/junctions/reparse points. Any
    unreadable entry or link makes the inventory incomplete, so it cannot be
    used to infer a global mod-pair ordering edge.
    """
    root = Path(os.path.abspath(os.fspath(Path(staging_folder).expanduser())))
    result: dict[str, Any] = {
        "complete": False, "fileCount": 0, "files": set(),
        "skippedReparsePoints": 0, "scanErrors": [],
    }
    try:
        # Inspect the original absolute path before resolving anything. Calling
        # Path.resolve() first would follow a symlink/junction and hide the fact
        # that the supplied staging root itself was a reparse point.
        current = Path(root.anchor)
        for index, part in enumerate(root.parts[1:]):
            current = current / part
            info = current.lstat()
            attributes = getattr(info, "st_file_attributes", 0)
            if stat.S_ISLNK(info.st_mode) or attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                result["skippedReparsePoints"] += 1
                result["scanErrors"].append("staging_path_contains_reparse_point")
                return result
            if index < len(root.parts[1:]) - 1 and not stat.S_ISDIR(info.st_mode):
                result["scanErrors"].append("staging_parent_not_directory")
                return result
        root_info = root.lstat()
        if not stat.S_ISDIR(root_info.st_mode):
            result["scanErrors"].append("staging_root_not_directory")
            return result
    except (OSError, RuntimeError, ValueError) as exc:
        result["scanErrors"].append(f"staging_root_unavailable:{type(exc).__name__}")
        return result

    files: set[str] = set()
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as iterator:
                entries = list(iterator)
        except OSError as exc:
            result["scanErrors"].append(f"directory_unreadable:{current.relative_to(root).as_posix()}:{type(exc).__name__}")
            continue
        for entry in entries:
            candidate = current / entry.name
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                result["scanErrors"].append(f"entry_unreadable:{candidate.relative_to(root).as_posix()}:{type(exc).__name__}")
                continue
            attributes = getattr(info, "st_file_attributes", 0)
            is_reparse = stat.S_ISLNK(info.st_mode) or bool(
                attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            )
            if is_reparse:
                result["skippedReparsePoints"] += 1
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.append(candidate)
                continue
            if not stat.S_ISREG(info.st_mode):
                result["scanErrors"].append(f"non_regular_entry:{candidate.relative_to(root).as_posix()}")
                continue
            basename = entry.name.casefold()
            if basename in _WABBAJACK_STAGING_METADATA_NAMES or basename.endswith(_WABBAJACK_STAGING_METADATA_SUFFIXES):
                continue
            relative = candidate.relative_to(root).as_posix().strip("/")
            if not relative:
                result["scanErrors"].append("empty_relative_file_path")
                continue
            files.add("/".join(part.casefold() for part in relative.split("/") if part))

    if result["skippedReparsePoints"]:
        result["scanErrors"].append("reparse_points_excluded")
    result["files"] = files
    result["fileCount"] = len(files)
    result["complete"] = not result["scanErrors"]
    return result


def _build_wabbajack_staging_variant2_relationships(
    profile_entries: list[dict[str, Any]],
    profile_member_records: list[dict[str, Any]],
    *,
    staging_inventory_by_archive_ref: dict[str, dict[str, Any]],
    target_mod_key_by_archive_ref: dict[str, str],
    portable_reference_by_archive_ref: dict[str, dict[str, Any]],
    include_deactivated: bool = False,
    existing_relationships: list[dict[str, Any]] | None = None,
    logger: logging.Logger | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Create Variant-2 profile relationships only from verified target staging overlaps.

    Wabbajack profile members can contain one or more archive refs. Each
    archive's *actual target Vortex staging folder* is inventoried independently
    and inherits its owning MO2 folder's numeric priority. Ambiguous archive
    ownership, disabled/unselected memberships, incomplete scans, duplicate
    target identities, equal priorities and existing Variant-1 order pairs are
    excluded with diagnostics. Conflicts alone do not suppress Variant 2.
    """
    records_by_ref = {
        str(item.get("id") or ""): item for item in profile_member_records
        if isinstance(item, dict) and item.get("id")
    }
    member_data: dict[str, dict[str, Any]] = {}
    archive_owners: dict[str, set[str]] = {}
    for entry in profile_entries:
        if not isinstance(entry, dict):
            continue
        member_ref = str(entry.get("modRef") or "").strip()
        record = records_by_ref.get(member_ref)
        if not member_ref or not isinstance(record, dict):
            continue
        enabled = entry.get("enabled")
        if enabled is not True and not (enabled is False and include_deactivated):
            continue
        raw_priority = entry.get("priority")
        try:
            if isinstance(raw_priority, bool) or raw_priority is None or str(raw_priority).strip() == "":
                continue
            priority = int(raw_priority)
        except (TypeError, ValueError, OverflowError):
            continue
        wj = _mapping(_mapping(record.get("extensions")).get("wabbajack"))
        folder_name = str(wj.get("sourceFolderName") or record.get("name") or "").strip()
        refs = wj.get("archiveRefs") if isinstance(wj.get("archiveRefs"), list) else []
        refs = list(dict.fromkeys(str(value or "").strip() for value in refs if str(value or "").strip()))
        if not folder_name or not refs:
            continue
        member_data[member_ref] = {
            "folder": folder_name,
            "folderKey": folder_name.replace("\\", "/").casefold(),
            "priority": priority,
            "enabled": enabled,
            "archiveRefs": refs,
        }
        for archive_ref in refs:
            archive_owners.setdefault(archive_ref, set()).add(member_ref)

    archive_owner_by_ref = {
        archive_ref: next(iter(owners)) for archive_ref, owners in archive_owners.items() if len(owners) == 1
    }
    ambiguous_archive_refs = sorted(
        archive_ref for archive_ref, owners in archive_owners.items() if len(owners) > 1
    )
    files_by_archive: dict[str, set[str]] = {}
    incomplete_archive_refs: list[dict[str, str]] = []
    missing_archive_refs: list[str] = []
    unmapped_archive_refs: list[str] = []
    duplicate_target_keys: list[str] = []
    target_key_owners: dict[str, list[str]] = {}
    for archive_ref, target_key in target_mod_key_by_archive_ref.items():
        if target_key:
            target_key_owners.setdefault(str(target_key), []).append(str(archive_ref))
    duplicate_target_keys = sorted(key for key, refs in target_key_owners.items() if len(set(refs)) > 1)
    duplicate_target_key_refs = {ref for key in duplicate_target_keys for ref in target_key_owners[key]}

    for archive_ref, owner_ref in archive_owner_by_ref.items():
        target_key = str(target_mod_key_by_archive_ref.get(archive_ref) or "").strip()
        inventory = staging_inventory_by_archive_ref.get(archive_ref)
        if not target_key:
            missing_archive_refs.append(archive_ref)
            continue
        if archive_ref in duplicate_target_key_refs:
            unmapped_archive_refs.append(archive_ref)
            continue
        if not isinstance(inventory, dict) or inventory.get("complete") is not True:
            incomplete_archive_refs.append({
                "archiveRef": archive_ref,
                "reason": "missing_inventory" if not isinstance(inventory, dict) else "incomplete_inventory",
            })
            continue
        raw_files = inventory.get("files")
        if not isinstance(raw_files, (set, list, tuple)):
            incomplete_archive_refs.append({"archiveRef": archive_ref, "reason": "invalid_inventory"})
            continue
        files_by_archive[archive_ref] = {
            "/".join(part.casefold() for part in str(path).replace("\\", "/").split("/") if part)
            for path in raw_files if str(path).strip()
        }

    # Only unique ownership is eligible. A repeated Wabbajack archive source
    # used by two MO2 folders cannot identify one native target mod's owner.
    folder_by_archive = {
        archive_ref: member_data[member_ref]["folderKey"]
        for archive_ref, member_ref in archive_owner_by_ref.items()
        if member_ref in member_data
    }
    priority_by_archive = {
        archive_ref: int(member_data[member_ref]["priority"])
        for archive_ref, member_ref in archive_owner_by_ref.items()
        if member_ref in member_data
    }
    display_folder_by_archive = {
        archive_ref: str(member_data[member_ref]["folder"])
        for archive_ref, member_ref in archive_owner_by_ref.items()
        if member_ref in member_data
    }

    variant1_pairs: set[frozenset[str]] = set()
    for item in existing_relationships or []:
        if not isinstance(item, dict):
            continue
        relation_type = str(item.get("type") or "").strip().casefold().replace("-", "_")
        if relation_type not in {"before", "after", "load_before", "load_after", "loadbefore", "loadafter"}:
            continue
        source_ref = str(item.get("sourceModRef") or "").strip()
        target_ref = str(item.get("targetModRef") or "").strip()
        if source_ref and target_ref and source_ref != target_ref:
            variant1_pairs.add(frozenset((source_ref, target_ref)))

    # The shared evidence contract receives source-specific identities and
    # inventories, but owns normalization, pair generation and winner choice.
    # Keep both archive and profile-member aliases so explicit Variant-1 rules
    # suppress the corresponding pair regardless of which identity they use.
    owner_member_by_archive = {
        archive_ref: member_ref for archive_ref, member_ref in archive_owner_by_ref.items()
    }
    overlap_records = [
        {
            "ref": archive_ref,
            "ownerRef": folder_by_archive.get(archive_ref, owner_member_by_archive.get(archive_ref, archive_ref)),
            "aliases": [archive_ref, owner_member_by_archive.get(archive_ref, "")],
            "enabled": member_data[owner_member_by_archive[archive_ref]]["enabled"],
            "priority": priority_by_archive.get(archive_ref),
            "complete": True,
            "files": files_by_archive.get(archive_ref, set()),
        }
        for archive_ref in files_by_archive
        if owner_member_by_archive.get(archive_ref) in member_data
    ]
    overlap_evidence = build_priority_overlap_evidence(
        overlap_records, include_deactivated=include_deactivated,
        suppressed_pairs=variant1_pairs,
    )
    shared_paths_by_pair = {
        (item["winnerRef"], item["loserRef"]): set(item["sharedPaths"])
        for item in overlap_evidence["candidatePairs"]
    }
    same_priority_pairs_skipped = set(overlap_evidence["samePriorityPairs"])

    relationships: list[dict[str, Any]] = []
    variant1_suppressed = len(overlap_evidence["suppressedPairs"])
    unresolved_reference_pairs = 0
    for evidence_pair in overlap_evidence["pairs"]:
        later_ref = evidence_pair["winnerRef"]
        earlier_ref = evidence_pair["loserRef"]
        shared_paths = set(evidence_pair["sharedPaths"])
        later_key = str(target_mod_key_by_archive_ref.get(later_ref) or "")
        earlier_key = str(target_mod_key_by_archive_ref.get(earlier_ref) or "")
        if not later_key or not earlier_key or later_key == earlier_key:
            unresolved_reference_pairs += 1
            log_order_pair_decision(
                logger, source="wabbajack-collection-variant2",
                left=later_ref, right=earlier_ref, winner=later_ref, loser=earlier_ref,
                winner_priority=priority_by_archive.get(later_ref), loser_priority=priority_by_archive.get(earlier_ref),
                shared_paths=shared_paths, result="unresolved_target_mapping",
                evidence={"winnerTargetKey": later_key, "loserTargetKey": earlier_key},
            )
            continue
        later_reference = portable_reference_by_archive_ref.get(later_ref)
        earlier_reference = portable_reference_by_archive_ref.get(earlier_ref)
        if not isinstance(later_reference, dict) or not isinstance(earlier_reference, dict):
            unresolved_reference_pairs += 1
            log_order_pair_decision(
                logger, source="wabbajack-collection-variant2",
                left=later_ref, right=earlier_ref, winner=later_ref, loser=earlier_ref,
                winner_priority=priority_by_archive.get(later_ref), loser_priority=priority_by_archive.get(earlier_ref),
                shared_paths=shared_paths, result="unresolved_portable_reference",
                evidence={"winnerReferenceAvailable": isinstance(later_reference, dict),
                          "loserReferenceAvailable": isinstance(earlier_reference, dict)},
            )
            continue
        evidence_paths = sorted(shared_paths)
        relationship = {
            "type": "after",
            "sourceModRef": later_ref,
            "targetModRef": earlier_ref,
            "origin": "wabbajack-post-install-staging-file-overlap",
            "variant": 2,
            "confidence": "verified_target_staging_overlap",
            "sourceFolder": display_folder_by_archive.get(later_ref),
            "targetFolder": display_folder_by_archive.get(earlier_ref),
            "sourcePriority": priority_by_archive.get(later_ref),
            "targetPriority": priority_by_archive.get(earlier_ref),
            "evidence": {
                "kind": "shared_relative_file_paths_in_vortex_staging",
                "sharedPathCount": len(shared_paths),
                "samplePaths": evidence_paths[:3],
                "inventoryStage": "post_install_vortex_staging",
            },
            "sourceRule": {
                "type": "after",
                "source": deepcopy(later_reference),
                "reference": deepcopy(earlier_reference),
            },
        }
        relationships.append(sanitize_collection_value(relationship))
        log_order_pair_decision(
            logger, source="wabbajack-collection-variant2",
            left=display_folder_by_archive.get(later_ref, later_ref),
            right=display_folder_by_archive.get(earlier_ref, earlier_ref),
            winner=display_folder_by_archive.get(later_ref, later_ref),
            loser=display_folder_by_archive.get(earlier_ref, earlier_ref),
            winner_priority=priority_by_archive.get(later_ref), loser_priority=priority_by_archive.get(earlier_ref),
            shared_paths=evidence_paths, result="applied_profile_scoped_variant2",
            evidence={"inventoryStage": "post_install_vortex_staging",
                      "confidence": "verified_target_staging_overlap"},
        )

    diagnostics = {
        "source": "vortex-post-install-staging-inventory",
        "status": (
            "no_archive_backed_profile_members" if not member_data
            else "completed_with_gaps" if (ambiguous_archive_refs or missing_archive_refs or incomplete_archive_refs or unmapped_archive_refs)
            else "completed"
        ),
        "profileMembersConsidered": len(member_data),
        "archiveRefsWithUniqueProfileOwner": len(archive_owner_by_ref),
        "ambiguousArchiveRefs": ambiguous_archive_refs,
        "ambiguousArchiveRefCount": len(ambiguous_archive_refs),
        "completeStagingInventories": len(files_by_archive),
        "missingArchiveRefs": sorted(set(missing_archive_refs)),
        "unmappedArchiveRefs": sorted(set(unmapped_archive_refs)),
        "incompleteInventories": incomplete_archive_refs,
        "duplicateTargetModKeys": duplicate_target_keys,
        "actualOverlapPairCount": len(shared_paths_by_pair),
        "samePriorityPairsSkipped": len(same_priority_pairs_skipped),
        "variant1PairsSuppressed": variant1_suppressed,
        "orderEvidenceContract": "priority-overlap-v1",
        "unresolvedReferencePairs": unresolved_reference_pairs,
        "variant2RelationshipsGenerated": len(relationships),
        "deactivatedMembersIncluded": bool(include_deactivated),
        "rulesReadyForProfileStorage": True,
    }
    if logger is not None:
        for evidence_pair in overlap_evidence.get("suppressedPairs", []):
            log_order_pair_decision(
                logger, source="wabbajack-collection-variant2",
                left=display_folder_by_archive.get(evidence_pair.get("winnerRef"), evidence_pair.get("winnerRef", "")),
                right=display_folder_by_archive.get(evidence_pair.get("loserRef"), evidence_pair.get("loserRef", "")),
                winner=display_folder_by_archive.get(evidence_pair.get("winnerRef"), evidence_pair.get("winnerRef")),
                loser=display_folder_by_archive.get(evidence_pair.get("loserRef"), evidence_pair.get("loserRef")),
                winner_priority=evidence_pair.get("winnerPriority"), loser_priority=evidence_pair.get("loserPriority"),
                shared_paths=evidence_pair.get("sharedPaths", ()), result="suppressed_by_variant1",
                evidence={"suppression": "existing_explicit_before_after"},
            )
        log_order_scan_summary(
            logger, source="wabbajack-collection-variant2", status=diagnostics["status"],
            inventories_scanned=len(files_by_archive), pairs_considered=overlap_evidence.get("overlapPairCount", 0),
            pairs_applied=len(relationships), pairs_suppressed=variant1_suppressed,
            pairs_skipped=len(same_priority_pairs_skipped), pairs_unresolved=unresolved_reference_pairs,
        )
    return relationships, diagnostics


def _mo2_file_conflict_order(
    entries: list[dict[str, Any]], folders: dict[str, Path | None], logger: logging.Logger, *,
    suppressed_pairs: set[frozenset[str]] = frozenset(),
    progress_callback: Callable[[int, int, str, str], None] | None = None,
    cancel_check: Callable[[], None] | None = None,
) -> tuple[list[tuple[str, str, int]], set[str]]:
    """Return (winner, loser, shared files) of active mods with equal files, and the mods that were read.

    In MO2 the mod with the higher priority wins. Vortex needs a rule for the same result.
    """
    records: list[dict[str, Any]] = []
    for position, entry in enumerate(entries, start=1):
        mod_ref = str(entry.get("modRef") or "")
        folder = folders.get(mod_ref)
        if entry.get("enabled") is not True or folder is None:
            continue
        if cancel_check is not None:
            cancel_check()
        if progress_callback is not None:
            progress_callback(position, len(entries), "Inspecting and matching Collection rules", "mods")
        inventory = _scan_vortex_staging_mod_files(folder)
        records.append({
            "ref": mod_ref, "enabled": True, "priority": entry.get("priority"),
            "complete": inventory["complete"], "files": inventory["files"],
        })
    evidence = build_priority_overlap_evidence(records, suppressed_pairs=suppressed_pairs)
    log_order_scan_summary(
        logger, source="mo2-collection-file-conflicts", status="completed",
        inventories_scanned=evidence["eligibleInventoryCount"], pairs_considered=evidence["overlapPairCount"],
        pairs_applied=len(evidence["pairs"]), pairs_suppressed=len(evidence["suppressedPairs"]),
        pairs_skipped=evidence["samePriorityPairCount"], pairs_unresolved=evidence["incompleteRecords"],
    )
    return (
        [(pair["winnerRef"], pair["loserRef"], len(pair["sharedPaths"])) for pair in evidence["pairs"]],
        {record["ref"] for record in records if record["complete"]},
    )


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
                                              selection: dict[str, bool] | None = None,
                                              progress_callback: Callable[[int, int, str, str], None] | None = None,
                                              fomod_enrichment_callback: Callable[[dict[str, Any]], str] | None = None) -> dict[str, Any]:
    """Export an MO2 profile as portable Profile Data JSON.

    The MO2 profile remains a normal, fully portable profile internally;
    the Collection extension identifies that it can also be imported into
    Vortex as a local user-generated Collection.
    """
    from .transfer import export_mo2_bundle

    output_path = _profile_data_json_output_path(output)
    with tempfile.TemporaryDirectory(prefix="mvtb-mo2-collection-export-") as temp_dir:
        source_bundle = Path(temp_dir) / "source-profile.mvtb"
        mo2_export_result = export_mo2_bundle(
            instance, profile_name, game_domain, source_bundle, logger,
            downloads_dir=downloads_dir,
            selection=selection,
            progress_callback=progress_callback,
            fomod_enrichment_callback=fomod_enrichment_callback,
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
        transfer_deactivated_mods = bool(
            _mapping(_mapping(manifest.get("extensions")).get("transferSelection")).get("transfer_deactivated_mods", False)
        )
        for entry in sorted(profile_entries, key=lambda item: int(item.get("priority", 0) or 0)):
            if not isinstance(entry, dict):
                continue
            deactivated = entry.get("enabled") is False
            if deactivated and not transfer_deactivated_mods:
                continue
            mod_ref = str(entry.get("modRef") or "")
            record = records_by_id.get(mod_ref)
            if not record:
                continue
            native_mod = _native_collection_mod_from_manifest_record(
                record, member_domain(record, domain), optional=deactivated, phase=0,
            )
            native_source = _mapping(native_mod.get("source"))
            native_source.setdefault("tag", _vortex_collection_member_tag(mod_ref))
            native_mod["source"] = native_source
            native_index = len(native_mods)
            native_mods.append(native_mod)
            native_mod_map.append({"nativeIndex": native_index, "modRef": mod_ref})
            membership_rules.append(_native_collection_member_rule(native_mod, member_ref=mod_ref))
            active_refs.add(mod_ref)
        native_mod_rules = _native_mod_rules_from_mo2_records(
            [records_by_id[key] for key in active_refs if key in records_by_id], active_refs, logger,
        )
        # The target cannot see the files of mods that Vortex downloads later.
        file_conflict_order: list[tuple[str, str, int]] = []
        if normalize_selection(selection)["mod_rules"]:
            from .mo2_instance import mo2_instance_paths, resolve_mo2_instance
            mods_dir = Path(mo2_instance_paths(resolve_mo2_instance(instance))["mods"])
            folder_names = {
                ref: str(_mapping(_mapping(records_by_id[ref].get("extensions")).get("mo2")).get("sourceFolderName")
                         or records_by_id[ref].get("name") or "")
                for ref in active_refs
            }
            file_conflict_order, _read_refs = _mo2_file_conflict_order(
                [item for item in profile_entries if isinstance(item, dict)],
                {ref: mods_dir / name if name else None for ref, name in folder_names.items()},
                logger, progress_callback=progress_callback,
            )
        native_info = {
            "author": "Anonymous", "authorUrl": "", "name": str(profile_name),
            "description": f"MO2 profile '{profile_name}' exported as a portable Vortex Collection.",
            "installInstructions": "", "domainName": domain,
        }
        # Keep collection-level rules only in nativeModRules. Duplicating the
        # same records in nativeCollection.modRules needlessly doubles package
        # data and creates two possible sources of truth.
        native_collection = {"info": native_info, "mods": native_mods}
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
            "mo2FileConflictOrder": [
                {"winnerRef": winner, "loserRef": loser} for winner, loser, _shared in file_conflict_order
            ],
            "installMode": {},
            "privacy": {"localPathsRemoved": True, "personalIdentityFieldsRemoved": True},
        }
        manifest.setdefault("extensions", {})["vortexCollection"] = deepcopy(collection_info)
        profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
        source_key_to_ref = {
            str(_mapping(_mapping(_mapping(record.get("extensions")).get("vortex")).get("provenance")).get("vortexModKey")
                or _mapping(_mapping(record.get("extensions")).get("vortex")).get("vortexModKey") or ""): str(record.get("id") or "")
            for record in manifest.get("mods", []) if isinstance(record, dict)
        }
        strip_local_vortex_mod_keys(manifest, source_key_to_ref)
        result_path = create_portable_collection_json(output_path, manifest, logger, extra_files=extra_files)
        checked = inspect_bundle(result_path, logger)

    logger.info("MO2 profile exported as Profile Data JSON: profile=%s mods=%d",
                profile_name, checked.get("modCount", 0))
    return {"output": str(result_path), "collectionName": str(profile_name),
            "mods": checked.get("modCount", 0), "integrity": checked.get("integrity"),
            "mo2FomodPlusDetection": deepcopy(
                mo2_export_result.get("mo2FomodPlusDetection")
                if isinstance(mo2_export_result, dict) else None
            )}


def export_vortex_profile_as_collection_bundle(state: dict[str, Any], game_id: str,
                                               profile_id: str, output: str | Path,
                                               logger: logging.Logger,
                                               selection: dict[str, bool] | None = None,
                                               *, source_root: str | Path | None = None,
                                               progress_callback: Callable[..., Any] | None = None,
                                               fomod_enrichment_callback: Callable[[dict[str, Any]], str] | None = None) -> dict[str, Any]:
    output = _profile_data_json_output_path(output)
    from .vortex_direct import _find_game_profiles
    profiles = _find_game_profiles(state, game_id)
    profile = _mapping(profiles.get(profile_id))
    if not profile:
        raise CollectionTransferError(f"Vortex profile '{profile_id}' was not found for game '{game_id}'.")
    mod_state = _mapping(profile.get("modState"))
    game_mods = _mapping(_mapping(_mapping(state.get("persistent")).get("mods")).get(game_id))
    chosen = normalize_selection(selection)
    transfer_deactivated_mods = bool(chosen.get("transfer_deactivated_mods", False))
    rules: list[dict[str, Any]] = []
    member_enabled_by_rule: dict[str, bool] = {}
    missing_profile_records: list[str] = []
    profile_members_without_downloads: list[str] = []
    linked_download_members = 0
    enabled_members = 0
    disabled_members = 0
    for mod_key, status_raw in mod_state.items():
        status = _mapping(status_raw)
        enabled = status.get("enabled") is True
        if status.get("enabled") not in (True, False):
            continue
        if not enabled and not transfer_deactivated_mods:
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
        rule_index = len(rules)
        rules.append({"type": "requires", "reference": reference})
        member_enabled_by_rule[str(rule_index)] = bool(enabled)
        if enabled:
            enabled_members += 1
        else:
            disabled_members += 1
    logger.info(
        "Vortex profile download source lookup (Profile Transfer method): %d enabled mod(s), %d deactivated mod(s); "
        "linked_download_records=%d without_linked_download_records=%d",
        enabled_members, disabled_members, linked_download_members,
        len(profile_members_without_downloads),
    )
    if missing_profile_records:
        raise CollectionTransferError(
            f"The selected Vortex profile references {len(missing_profile_records)} selected mod(s) whose Vortex mod records are missing. "
            "Those entries cannot be exported reliably. First entries: "
            + "; ".join(missing_profile_records[:12])
        )
    if profile_members_without_downloads:
        logger.info(
            "Vortex profile contains %d selected mod(s) without a linked local downloads.files record; "
            "their source metadata is evaluated independently and these entries are not treated as source errors.",
            len(profile_members_without_downloads),
        )
    logger.info(
        "Vortex profile Profile Data JSON source audit: enabled_mods=%d deactivated_mods=%d linked_download_records=%d entries_without_linked_download_records=%d",
        enabled_members, disabled_members, linked_download_members, len(profile_members_without_downloads),
    )
    synthetic_id = f"vortex_profile_{_safe_id(profile_id)}"
    collection = {"id": synthetic_id, "key": synthetic_id, "gameId": game_id,
                  "name": str(profile.get("name") or profile_id),
                  "attributes": {"name": str(profile.get("name") or profile_id), "version": "0",
                                 "author": "Mod Manager Toolkit", "source": "user-generated",
                                 "editable": True, "uploader": "", "recommendNewProfile": False,
                                 "collection": {"installMode": {}}}, "rules": rules}
    if not rules:
        suffix = " Enable Transfer Deactivated Mods to include disabled profile members." if not transfer_deactivated_mods else ""
        raise CollectionTransferError("The selected Vortex profile has no transferable, exportable mod entries." + suffix)
    state_for_build = state
    result = _manifest_for_collection(
        state_for_build, collection, chosen, logger,
        profile_override={
            "id": profile_id, "name": collection["name"],
            "memberEnabledByRule": member_enabled_by_rule,
        },
        source_root=source_root,
    )
    fomod_summary = None
    if chosen.get("fomod", True):
        fomod_summary = _apply_collection_fomod_archive_check(
            state, str(game_id), source_root, result, logger,
            progress_callback=progress_callback,
            fomod_enrichment_callback=fomod_enrichment_callback,
            verify_fomod_archive=bool(chosen.get("fomod_archive_check")),
            reconstruct_fomod=bool(chosen.get("reconstruct_fomod")),
            convert_vortex_fomod_to_mo2_plus=bool(chosen.get("vortex_fomod_to_mo2_plus")),
        )
    extra_files: dict[str, bytes] = {}
    if source_root is not None:
        from .profile_data import capture_vortex_profile_payload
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


    else:
        logger.warning("Vortex profile export has no source user-data root; profile-specific saves, INIs and plugin files were not captured.")
    # Preserve MMT profile-scoped sorting layers as portable interchange data.
    # The capture routine intentionally drops Vortex-local mod keys and source
    # installation paths; only stable portable endpoint references survive.
    from .dataset_enrichment import capture_profile_order_layers
    captured_order_layers = capture_profile_order_layers(profile.get("features"))
    if any(captured_order_layers.values()):
        result.setdefault("extensions", {}).setdefault("mmt", {})["orderLayers"] = captured_order_layers

    source_key_to_ref = {
        str(_mapping(_mapping(_mapping(record.get("extensions")).get("vortex")).get("provenance")).get("vortexModKey")
            or _mapping(_mapping(record.get("extensions")).get("vortex")).get("vortexModKey") or ""): str(record.get("id") or "")
        for record in result.get("mods", []) if isinstance(record, dict)
    }
    strip_local_vortex_mod_keys(result, source_key_to_ref)
    create_portable_collection_json(output, result, logger, extra_files=extra_files)
    checked = inspect_bundle(output, logger)
    return {"output": str(output), "collectionId": synthetic_id,
            "collectionName": collection["name"], "rules": len(rules),
            "mods": len(result["mods"]), "integrity": checked.get("integrity"),
            "sourceModKeys": {ref: key for key, ref in source_key_to_ref.items() if key},
            "fomodArchiveCheckSummary": fomod_summary}


def _extract_profile_members(
    manifest: dict[str, Any], selection: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    mods = {str(item.get("id")): item for item in manifest.get("mods", []) if isinstance(item, dict) and item.get("id")}
    profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
    profile = next((item for item in profiles if isinstance(item, dict)), None)
    if profile is None:
        raise CollectionTransferError("Profile Data package contains no profile record.")
    entries_value = profile.get("mods")
    entries = entries_value if isinstance(entries_value, list) else []
    extension_data = manifest.get("extensions") if isinstance(manifest.get("extensions"), dict) else {}
    stored_selection = extension_data.get("transferSelection") if isinstance(extension_data.get("transferSelection"), dict) else {}
    # The choice made for an import counts, not the one stored by the export.
    include_deactivated = normalize_selection(
        selection if isinstance(selection, dict) else stored_selection)["transfer_deactivated_mods"]
    selected = [
        entry for entry in entries
        if isinstance(entry, dict)
        and (not is_deactivated_profile_member(entry) or include_deactivated)
    ]
    if not isinstance(entries_value, list):
        raise CollectionTransferError("Profile Data package profile record has no 'mods' membership list.")
    return selected, mods


def _native_collection_member_entries(
    collection_info: dict[str, Any],
    profile_entries: list[dict[str, Any]],
    mods_by_id: dict[str, dict[str, Any]],
    native_mod_by_ref: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Return the member list for a native Collection, not necessarily profile membership.

    Wabbajack deliberately exports two different views: MO2 profile members
    (``wabbajack-profile-member-*``) and archive-based native Collection members
    (``wabbajack-archive-*``). Profile Transfer and MO2/Vortex Profile imports use
    the former; a native Vortex Collection must use the latter together with its
    ``rules``/``ruleMap`` and ``nativeCollection.mods``/``nativeModMap`` tables.

    The returned second mapping is safe only for one-to-one profile-member to
    archive associations. It is used to reuse a mod record created by the
    optional Collection mod-file transfer, never to infer an ambiguous mapping.
    """
    origin = str(collection_info.get("origin") or "").strip().casefold()
    if origin != "wabbajack-modlist":
        return [deepcopy(item) for item in profile_entries if isinstance(item, dict)], {}

    raw_rules = collection_info.get("rules")
    raw_rule_map = collection_info.get("ruleMap")
    if not isinstance(raw_rules, list) or not raw_rules:
        raise CollectionTransferError(
            "Wabbajack native Collection data has no membership rules; refusing to build an incomplete Collection."
        )
    if not isinstance(raw_rule_map, list) or len(raw_rule_map) != len(raw_rules):
        raise CollectionTransferError(
            "Wabbajack native Collection ruleMap does not cover every membership rule."
        )

    rule_ref_by_index: dict[int, str] = {}
    for item in raw_rule_map:
        if not isinstance(item, dict):
            raise CollectionTransferError("Wabbajack native Collection ruleMap contains an invalid entry.")
        try:
            index = int(item.get("ruleIndex"))
        except (TypeError, ValueError, OverflowError) as exc:
            raise CollectionTransferError("Wabbajack native Collection ruleMap contains an invalid ruleIndex.") from exc
        mod_ref = str(item.get("modRef") or "").strip()
        if index < 0 or index >= len(raw_rules) or not mod_ref or index in rule_ref_by_index:
            raise CollectionTransferError("Wabbajack native Collection ruleMap contains a duplicate or out-of-range mapping.")
        if mod_ref not in mods_by_id:
            raise CollectionTransferError(
                f"Wabbajack Collection member '{mod_ref}' has no matching manifest mod record."
            )
        if mod_ref not in native_mod_by_ref:
            raise CollectionTransferError(
                f"Wabbajack Collection member '{mod_ref}' has no nativeCollection descriptor."
            )
        rule_ref_by_index[index] = mod_ref

    if set(rule_ref_by_index) != set(range(len(raw_rules))):
        raise CollectionTransferError("Wabbajack native Collection ruleMap has missing membership indexes.")

    # A native ICollection.mod is mapped independently from profile membership.
    # Require the maps to describe one complete collection catalogue so a
    # profile's merged/multi-archive folders cannot silently replace archive rows.
    native_refs = set(native_mod_by_ref)
    rule_refs = set(rule_ref_by_index.values())
    if len(rule_refs) != len(raw_rules):
        raise CollectionTransferError(
            "Wabbajack native Collection ruleMap assigns the same archive to more than one membership rule."
        )
    if native_refs != rule_refs:
        missing_rules = sorted(native_refs - rule_refs)
        missing_descriptors = sorted(rule_refs - native_refs)
        details = []
        if missing_rules:
            details.append(f"native descriptors without membership rules: {', '.join(missing_rules[:5])}")
        if missing_descriptors:
            details.append(f"membership rules without native descriptors: {', '.join(missing_descriptors[:5])}")
        raise CollectionTransferError(
            "Wabbajack native Collection rules and nativeModMap do not describe the same members. "
            + "; ".join(details)
        )

    collection_entries: list[dict[str, Any]] = []
    for rule_index in range(len(raw_rules)):
        raw_rule = raw_rules[rule_index]
        if not isinstance(raw_rule, dict):
            raise CollectionTransferError(f"Wabbajack Collection membership rule #{rule_index + 1} is invalid.")
        mod_ref = rule_ref_by_index[rule_index]
        kind = str(raw_rule.get("type") or "requires").strip().casefold()
        entry: dict[str, Any] = {
            "modRef": mod_ref,
            "priority": rule_index,
            "collectionRuleType": kind,
            "collectionRulePhase": raw_rule.get("phase", 0),
            "collectionRuleIgnored": bool(raw_rule.get("ignored", False)),
            "collectionRuleIndex": rule_index,
        }
        collection_entries.append(entry)

    # A profile member can represent exactly one archive. Multi-archive or
    # archive-less folders are intentionally not reduced to a guessed archive.
    profile_candidates_by_archive: dict[str, list[str]] = {}
    for profile_entry in profile_entries:
        if not isinstance(profile_entry, dict):
            continue
        profile_ref = str(profile_entry.get("modRef") or "").strip()
        record = mods_by_id.get(profile_ref)
        if not profile_ref or not isinstance(record, dict):
            continue
        wabbajack_ext = _mapping(_mapping(record.get("extensions")).get("wabbajack"))
        archive_refs = wabbajack_ext.get("archiveRefs")
        if not isinstance(archive_refs, list) or len(archive_refs) != 1:
            continue
        if bool(wabbajack_ext.get("archiveIdentityAmbiguous", False)):
            continue
        archive_ref = str(archive_refs[0] or "").strip()
        if archive_ref in rule_refs:
            profile_candidates_by_archive.setdefault(archive_ref, []).append(profile_ref)

    unique_archive_to_profile = {
        archive_ref: profile_refs[0]
        for archive_ref, profile_refs in profile_candidates_by_archive.items()
        if len(profile_refs) == 1
    }
    return collection_entries, unique_archive_to_profile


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



def _complete_member_reference(reference: dict[str, Any], domain: str) -> None:
    """Let Vortex find the file of a member in its downloads and on Nexus.

    Vortex asks Nexus for all members at once and repeats the question for every file that the
    answer lacks. Without the game or the file ID it can never find the file, so its Collection
    page stays at "Checking Dependencies" forever.

    With a ``repo`` Vortex compares both of its IDs and not the file hash. A file from another
    website has no IDs, so it would never be recognized in the downloads.
    """
    repo = _mapping(reference.get("repo"))
    if repo:
        if any(re.fullmatch(r"0*[1-9]\d*", str(repo.get(key) or "")) is None for key in ("modId", "fileId")):
            # Vortex then uses the file hash and name.
            del reference["repo"]
        elif str(repo.get("repository") or "").casefold() == "nexus" and not repo.get("gameId") and domain:
            repo["gameId"] = domain
    version = str(reference.get("versionMatch") or "")
    if not reference.get("repo") and reference.get("fileMD5") and (version == "*" or version.endswith("+prefer")):
        # Vortex ignores fileMD5 if any version is allowed, but not this field.
        reference.setdefault("md5Hint", reference["fileMD5"])


def _member_has_usable_data(
    record: dict[str, Any], installed: dict[str, Any] | None, download: dict[str, Any], source: dict[str, Any],
    *, state: dict[str, Any], root: Path, game: str, download_root: Path | None,
) -> bool:
    """Tell whether MMT or Vortex can link, install or download this Collection member.

    One of these is enough: its installed files, its archive file, or where to get it
    (the exact Nexus file or a website).
    """
    from .plugin_dependencies import resolve_vortex_mod_staging_folder

    attributes = _mapping(_mapping(installed).get("attributes"))
    if installed and resolve_vortex_mod_staging_folder(
            state, root, game, installed.get("installationPath") or attributes.get("installationPath")):
        return True
    name = str(download.get("localPath") or "").replace("\\", "/").rpartition("/")[2]
    games = download.get("game") if isinstance(download.get("game"), list) else [download.get("game")]
    if name and games and games[0] and download_root is not None and (download_root / str(games[0]) / name).is_file():
        return True
    identifiers = _mapping(record.get("identifiers"))
    return bool(source.get("url") or any(str(mod_id or "").isdigit() and str(file_id or "").isdigit() for mod_id, file_id in (
        (source.get("modId"), source.get("fileId")), (attributes.get("modId"), attributes.get("fileId")),
        (identifiers.get("nexusModId"), identifiers.get("nexusFileId")))))


def _missing_download_hashes(downloads: dict[str, Any], archive_ids: list[str], download_root: Path | None,
                             logger: logging.Logger, progress: Callable[[int, int, str], None]) -> dict[str, str]:
    """Calculate the MD5 of downloads that Vortex registered without one.

    Vortex calculates it once, when it first sees a file. If it is closed before a large file
    is done, the hash stays empty, and Vortex cannot recognize the file for a Collection.
    """
    from .vortex_direct import _hash_archive_file

    files: dict[str, Path] = {}
    for archive_id in dict.fromkeys(archive_ids):
        row = _mapping(downloads.get(archive_id))
        name = str(row.get("localPath") or "").replace("\\", "/").rpartition("/")[2]
        games = row.get("game") if isinstance(row.get("game"), list) else [row.get("game")]
        if (download_root is None or not name or not games or not games[0] or row.get("state") != "finished"
                or row.get("fileMD5") or row.get("fileMd5")):
            continue
        path = download_root / str(games[0]) / name
        if path.is_file():
            files[archive_id] = path
    hashes: dict[str, str] = {}
    for index, (archive_id, path) in enumerate(files.items()):
        progress(index, len(files), path.name)
        try:
            hashes[archive_id] = _hash_archive_file(path)["fileMD5"]
        except OSError as exc:
            logger.warning("Could not calculate the missing hash of a Vortex download: %s (%s)", path.name, exc)
    if hashes:
        logger.info("Missing hashes of Vortex downloads calculated: downloads=%d", len(hashes))
    return hashes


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
    for field in ("id", "repo", "fileMD5", "md5Hint", "gameId", "logicalFileName"):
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
    if reference.get("versionMatch") in (None, ""):
        # The Collection page of Vortex shows this as the version of a mod that is not installed yet.
        version_match = _exact_version_match(reference.get("version") or meta.get("fileVersion"))
        if version_match:
            reference["versionMatch"] = version_match
    _complete_member_reference(reference, _game_domain(str(reference["gameId"]), meta))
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
                                         pre_resolved_mod_ids: dict[str, str] | None = None,
                                         pre_resolved_mod_ids_partial: bool = False,
                                         pre_resolved_mod_refs_authoritative: set[str] | list[str] | None = None,
                                         fomod_version_matching: bool = True,
                                         profile_scoped_rule_storage: bool = False,
                                                                              order_rule_storage: str | None = None) -> dict[str, Any]:
    """Create a local user-generated Collection in Vortex and attach it to a profile.

    Collection members are resolved through the same ModMatchingContext and configured
    OR/AND rows as Profile Transfer. Wabbajack native Collections use their distinct
    archive-level ruleMap/nativeModMap catalogue; Vortex/MO2 profile imports continue
    to use profile membership rows. Installed target mods are linked by their actual
    persistent.mods key (even when they have no Nexus/archive identity). When no installed
    target exists, an attached mod-file sidecar is represented using Vortex's native
    `bundle` source and bundled/<fileExpression> staging layout; otherwise the member
    remains a portable browse/manual/Nexus source.

    With ``profile_scoped_rule_storage`` and ``order_rule_storage="global"``, whole-mod
    Before/After rules go to the global mod rules, the only ones stock Vortex sorts by.
    Other relationships stay in the profile feature.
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
    from .vortex_files import _normalize_installer_choices
    from .fomod_matching import MATCH as FOMOD_MATCH, MISMATCH as FOMOD_MISMATCH, UNKNOWN as FOMOD_UNKNOWN, choose_equal_variant, compare_fomod_selections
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
    # The archive resolver requires the same explicit snapshot context used by
    # the Vortex profile-transfer FOMOD verifier. Keep it local to this import
    # operation; it is never serialized into the Collection package.
    target_snapshot = VortexStateFile(
        path=root / "state.v2", root=root, kind="live",
        modified_at=datetime.now(timezone.utc), age_seconds=0.0,
    )
    target_game = _resolve_vortex_game_id(state, game_id, str(_mapping(manifest.get("game")).get("domain") or ""))
    profiles = _find_game_profiles(state, target_game)
    if profile_id not in profiles:
        raise CollectionTransferError(f"Target Vortex profile '{profile_id}' does not exist for game '{target_game}'.")
    target_profile_name = str(_mapping(profiles.get(profile_id)).get("name") or profile_id)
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
    selected_entries, mods_by_id = _extract_profile_members(manifest, chosen)
    # Keep the selected MO2 profile-member rows separate from the archive-level
    # native Collection entries. Wabbajack order verification needs the source
    # profile's original folder priorities and enabled states after installation.
    selected_source_profile_entries = deepcopy(selected_entries)
    source_ext_for_collection = _mapping(_mapping(manifest.get("extensions")).get("vortexCollection"))
    collection_info = source_ext_for_collection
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
    is_wabbajack_native_collection = str(collection_info.get("origin") or "").casefold() == "wabbajack-modlist"
    if is_wabbajack_native_collection:
        native_indexes: list[int] = []
        native_refs: list[str] = []
        for item in native_mod_map_for_import:
            if not isinstance(item, dict):
                continue
            try:
                native_indexes.append(int(item.get("nativeIndex")))
            except (TypeError, ValueError, OverflowError):
                continue
            native_refs.append(str(item.get("modRef") or "").strip())
        expected_indexes = set(range(len(native_collection_mods)))
        if (
            len(native_mod_map_for_import) != len(native_collection_mods)
            or set(native_indexes) != expected_indexes
            or len(native_indexes) != len(set(native_indexes))
            or len(native_refs) != len(set(native_refs))
            or any(not ref for ref in native_refs)
            or set(native_refs) != set(native_mod_by_ref)
        ):
            raise CollectionTransferError(
                "Wabbajack nativeCollection.mods and nativeModMap do not form a complete one-to-one mapping."
            )
    if is_wabbajack_native_collection:
        mark_unused_archives_optional(
            collection_info, selected_entries, mods_by_id, bool(chosen.get("transfer_deactivated_mods")), logger)
    collection_entries, wabbajack_archive_to_profile_ref = _native_collection_member_entries(
        collection_info, selected_entries, mods_by_id, native_mod_by_ref,
    )
    downloads_root = _mapping(_mapping(state.get("persistent")).get("downloads"))
    target_downloads = _mapping(downloads_root.get("files"))
    target_game_mods = _mapping(_mapping(_mapping(state.get("persistent")).get("mods")).get(target_game))
    global_order_storage = profile_scoped_rule_storage and order_rule_storage == ORDER_RULE_STORAGE_GLOBAL
    original_global_mod_rules = (
        {
            str(key): sanitize_collection_value(_mapping(value).get("rules"))
            for key, value in target_game_mods.items()
            if isinstance(value, dict) and str(value.get("type") or "").casefold() != "collection"
        }
        if profile_scoped_rule_storage else {}
    )
    # Use Profile Transfer's single authoritative matcher, not a second
    # filename/Nexus-ID-only approximation. The collection UI passes the same
    # configured rows; defaults mirror Profile Transfer when called by API/tests.
    matching_context = ModMatchingContext(
        matching_rows or [["file_id", "nexus_mod_id"], ["archive_filename", "archive_file_size"], ["name", "version"]], logger,
        game_id=target_game,
    )
    matching_mod_records = {
        str(key): value for key, value in target_game_mods.items()
        if isinstance(value, dict) and str(value.get("type") or "").casefold() != "collection"
    }
    target_archive_hashes: dict[str, str] = {}
    if any("archive_hash" in row for row in matching_context.rows):
        from .vortex_files import build_vortex_archive_hash_inventory
        target_archive_hashes = build_vortex_archive_hash_inventory(
            state, matching_mod_records, target_downloads, target_game, root, logger,
        )
    target_archive_sizes = (
        build_vortex_archive_size_inventory(
            state, matching_mod_records, target_downloads, target_game, root, logger,
        ) if any("archive_file_size" in row for row in matching_context.rows) else {}
    )
    matching_context.add_vortex_targets(
        matching_mod_records, target_downloads, include_unlinked_downloads=True,
        archive_hashes=target_archive_hashes, archive_sizes=target_archive_sizes,
    )
    logger.info(
        "Collection -> Vortex Mod Matching catalog indexed using Profile Transfer rules: "
        "installed_mods=%d target_candidates=%d rows=%s",
        sum(1 for value in target_game_mods.values() if isinstance(value, dict)
            and str(value.get("type") or "").casefold() != "collection"),
        matching_context.target_count, matching_context.rows,
    )
    unresolved: list[str] = []
    authoritative_pre_resolved_refs = {
        str(value).strip() for value in (pre_resolved_mod_refs_authoritative or [])
        if str(value).strip()
    }
    source_to_target_archive_ids: dict[str, str] = {}
    target_by_mod_ref: dict[str, tuple[str, dict[str, Any], dict[str, Any]]] = {}
    target_installed_mod_key_by_ref: dict[str, str] = {}
    target_installed_mod_record_by_ref: dict[str, dict[str, Any]] = {}
    matching_diagnostics: list[dict[str, Any]] = []
    fomod_matching_stats = {"enabled": bool(fomod_version_matching), "checked": 0,
                            "matched": 0, "mismatched": 0, "unknown": 0}
    for entry in sorted(collection_entries, key=lambda item: int(item.get("priority", 0) or 0)):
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
        pre_resolved_key = ""
        if pre_resolved_mod_ids is not None:
            pre_resolved_key = str(pre_resolved_mod_ids.get(mod_ref) or "").strip()
            if not pre_resolved_key and is_wabbajack_native_collection:
                profile_member_ref = wabbajack_archive_to_profile_ref.get(mod_ref)
                if profile_member_ref:
                    pre_resolved_key = str(pre_resolved_mod_ids.get(profile_member_ref) or "").strip()
        # For a normal profile import, Profile Transfer's source-ref mapping is
        # exhaustive and remains mandatory. A Wabbajack native Collection has
        # archive refs, while the optional mod-file transfer returns profile-
        # member refs; only a proven one-to-one association may reuse that key.
        # Multi-archive/manual Wabbajack members fall through to the shared
        # ModMatchingContext rather than being dropped or guessed.
        use_pre_resolved_mapping = (
            pre_resolved_mod_ids is not None
            and (
                bool(pre_resolved_key)
                or (not pre_resolved_mod_ids_partial and not is_wabbajack_native_collection)
            )
        )
        if use_pre_resolved_mapping:
            resolved_key = pre_resolved_key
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
                report_progress(len(target_by_mod_ref) + len(unresolved), max(len(collection_entries), 1),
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
            report_progress(len(target_by_mod_ref), max(len(collection_entries), 1),
                            "Linking transferred Vortex mods", "mods")
            continue

        if (
            pre_resolved_mod_ids_partial
            and mod_ref in authoritative_pre_resolved_refs
            and not pre_resolved_key
        ):
            # Its archive was missing or could not be installed. Do not match again:
            # that could link another variant. The member stays open in the
            # Collection, as in the pass before the installation.
            logger.info("Collection member stays open because it is not installed: name=%s", record.get("name") or mod_ref)
            target_by_mod_ref[mod_ref] = ("", {}, record)
            matching_diagnostics.append({
                "sourceModRef": mod_ref,
                "sourceName": str(record.get("name") or mod_ref),
                "outcome": "authoritative_post_install_unresolved",
                "ambiguous": False,
                "matchingRows": deepcopy(matching_context.rows),
                "candidateKeys": [],
                "resolved": False,
                "reason": "source_ref_was_present_in_final_post_install_mapping_without_target",
                "portableCollectionFallback": True,
            })
            report_progress(len(target_by_mod_ref) + len(unresolved), max(len(collection_entries), 1),
                            "Linking transferred Vortex mods", "mods")
            continue

        matched_targets = matching_context.find_candidates_across_rows(
            record_for_match, logger=logger, target_label="Vortex Collection destination",
            defer_ambiguity_warning=True,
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
        # FOMOD Version Matching is a comparison-only layer over the user's
        # ordinary Mod Matching candidates.  Keep the raw choices attached to
        # their source records; only detached canonical views are compared.
        source_fomod = record.get("fomod") if isinstance(record.get("fomod"), dict) else None
        if fomod_version_matching and source_fomod is not None and candidate_values:
            from .vortex_direct import _vortex_target_archive, _vortex_target_fomod_for_matching
            fomod_matching_stats["checked"] += 1
            assessed: list[tuple[str, dict[str, Any], str]] = []
            for candidate_key, candidate_raw in candidate_values:
                candidate_payload = _mapping(candidate_raw)
                candidate_fomod = None
                if str(candidate_key) in matching_mod_records:
                    attributes = _mapping(candidate_payload.get("attributes"))
                    raw_choices = attributes.get("installerChoices")
                    if isinstance(raw_choices, str):
                        try:
                            raw_choices = json.loads(raw_choices)
                        except (TypeError, ValueError):
                            raw_choices = None
                    try:
                        candidate_fomod = _normalize_installer_choices(raw_choices, None)
                        if source_fomod.get("moduleConfigSha256"):
                            candidate_fomod = _vortex_target_fomod_for_matching(
                                state, root, target_game, str(candidate_key), candidate_payload,
                                target_downloads, logger, require_module_config_identity=True,
                            )
                    except Exception as exc:
                        logger.debug("Could not normalize/verify Vortex target FOMOD choices for %s: %s", candidate_key, exc)
                comparison = compare_fomod_selections(
                    source_fomod, candidate_fomod,
                    lambda: _vortex_target_archive(state, target_game, candidate_payload, target_downloads)[0])
                assessed.append((str(candidate_key), candidate_payload, comparison))
                logger.info(
                    "Collection FOMOD Version Matching: source=%s target=%s result=%s",
                    record.get("name") or mod_ref, candidate_key, comparison,
                )
            exact_matches = [item for item in assessed if item[2] == FOMOD_MATCH]
            definite_mismatches = [item for item in assessed if item[2] == FOMOD_MISMATCH]
            unknown_candidates = [item for item in assessed if item[2] == FOMOD_UNKNOWN]
            if len(exact_matches) == 1:
                candidate_values = [(exact_matches[0][0], exact_matches[0][1])]
                ambiguous = False
                match_diagnostic.update({
                    "fomodVersionMatching": "match",
                    "fomodMatchingCandidates": [item[0] for item in exact_matches],
                    "candidateKeys": [exact_matches[0][0]],
                })
                fomod_matching_stats["matched"] += 1
            elif len(exact_matches) > 1:
                # The choice is installed more than once: link one of the variants.
                from .vortex_direct import _enabled_mod_state_keys, _find_game_profiles
                chosen_key = choose_equal_variant([item[0] for item in exact_matches], {
                    key: _enabled_mod_state_keys(value.get("modState"))
                    for key, value in _find_game_profiles(state, target_game).items()}, profile_id)
                candidate_values = [(item[0], item[1]) for item in exact_matches if item[0] == chosen_key]
                ambiguous = False
                match_diagnostic.update({
                    "ambiguous": False,
                    "fomodVersionMatching": "match",
                    "fomodMatchingCandidates": [item[0] for item in exact_matches],
                    "candidateKeys": [chosen_key],
                })
                fomod_matching_stats["matched"] += 1
            elif assessed and len(definite_mismatches) == len(assessed):
                candidate_values = []
                ambiguous = False
                match_diagnostic.update({
                    "fomodVersionMatching": "mismatch",
                    "fomodMismatchedCandidates": [item[0] for item in definite_mismatches],
                    "candidateKeys": [],
                    "reason": "all_mod_matching_candidates_have_different_fomod_selections",
                    "portableCollectionFallback": True,
                })
                fomod_matching_stats["mismatched"] += 1
            elif unknown_candidates:
                # Historical or download-only candidates without persisted
                # installer choices remain unknown, never false mismatches.
                candidate_values = [(item[0], item[1]) for item in unknown_candidates]
                ambiguous = len(candidate_values) > 1
                match_diagnostic.update({
                    "fomodVersionMatching": "unknown",
                    "fomodUnknownCandidates": [item[0] for item in unknown_candidates],
                    "candidateKeys": [item[0] for item in candidate_values],
                })
                fomod_matching_stats["unknown"] += 1
        matching_context.settle_ambiguity(
            not ambiguous, str(candidate_values[0][0]) if candidate_values else None)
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
        report_progress(len(target_by_mod_ref), max(len(collection_entries), 1),
                        "Matching existing Vortex downloads", "downloads")
    from .vortex_direct import _resolve_vortex_download_root, _vortex_archive_id

    download_root = _resolve_vortex_download_root(state, root, logger)

    def report_hashing(current: int, total: int, label: str) -> None:
        if cancel_check:
            cancel_check()
        report_progress(current, total, label, "downloads")

    calculated_hashes = _missing_download_hashes(
        target_downloads,
        [archive_id for member_ref, (archive_id, _download, _record) in target_by_mod_ref.items()
         if archive_id and member_ref not in target_installed_mod_key_by_ref],
        download_root, logger, report_hashing)
    for archive_id, file_md5 in calculated_hashes.items():
        target_downloads[archive_id]["fileMD5"] = file_md5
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
    manifest_domain = str(_mapping(manifest.get("game")).get("domain") or target_game)

    def reference_game(native_mod: dict[str, Any]) -> str:
        """Tools have their own Nexus domain, everything else belongs to the target game."""
        member = str(native_mod.get("domainName") or "")
        return member if member == "site" else target_game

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

    # A verified .mods.zip index is normally keyed by profile member. For
    # Wabbajack, expose only unique one-archive profile folders under their
    # corresponding native archive refs. Composite/manual folders are not
    # assigned to a single archive.
    if is_wabbajack_native_collection:
        for archive_ref, profile_member_ref in wabbajack_archive_to_profile_ref.items():
            profile_folder = sidecar_mod_folders.get(profile_member_ref)
            if profile_folder is not None:
                sidecar_mod_folders[archive_ref] = profile_folder

    uploader_ids = known_uploader_ids(state.get("persistent"))

    def member_credits(record: dict[str, Any], member_ref: str) -> dict[str, Any]:
        matched = target_by_mod_ref.get(member_ref)
        credits = public_mod_credits(_mapping(record.get("metadata")), matched[1] if matched else None)
        if credits.get("uploader") in uploader_ids:
            credits.setdefault("uploaderId", uploader_ids[credits["uploader"]])
        return credits

    category_catalog = _vortex_category_catalog_for_game(
        _mapping(state.get("persistent")), target_game, _game_domain(target_game), logger)[0]

    def member_category(record: dict[str, Any], preserved: Any) -> str:
        """Return the category name; exports up to v0.152 contain the ID instead."""
        entries = record.get("categories") if isinstance(record.get("categories"), list) else []
        entry = _mapping(entries[0]) if entries else {}
        return next(filter(None, (
            vortex_category_name(value, category_catalog) for value in (entry.get("name"), preserved, entry.get("id"))
        )), "")

    def _attach_member_credits(new_rule: dict[str, Any], member_ref: str, record: dict[str, Any]) -> None:
        """Vortex shows ``extra`` for missing members and stores its author and version on install."""
        if member_ref in target_installed_mod_key_by_ref:
            return
        extra = _mapping(new_rule.get("extra"))
        extra.pop("author", None)
        extra.update(member_credits(record, member_ref))
        category = member_category(record, extra.pop("category", None))
        if category:
            extra["category"] = category
        if record.get("version") not in (None, ""):
            extra.setdefault("version", str(record["version"]))
            # Vortex shows versionMatch while a member is missing or downloaded: keep the source's spelling.
            reference = _mapping(new_rule.get("reference"))
            if reference.get("versionMatch") and reference["versionMatch"] == _vortex_coerce_to_semver(record["version"]):
                reference["versionMatch"] = _exact_version_match(record["version"])
        if extra:
            new_rule["extra"] = extra

    native_collection_mods_by_ref: dict[str, dict[str, Any]] = {}
    bundle_folder_names_by_ref: dict[str, str] = {}
    selected_entry_by_ref = {
        str(item.get("modRef") or ""): item for item in collection_entries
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
            record, manifest_domain, optional=member_optional, phase=member_phase,
        ))
        native_mod["domainName"] = member_domain(record, str(native_mod.get("domainName") or manifest_domain))
        if member_optional:
            native_mod["optional"] = True
        if member_phase:
            native_mod["phase"] = member_phase
        # Older Wabbajack Profile Data JSON files predate stable member tags.
        # Assign one from the manifest member ref so ICollection.mods and
        # generated membership/modRules references share an unambiguous key.
        native_source = _mapping(native_mod.get("source"))
        native_source["tag"] = _vortex_collection_member_tag(member_ref)
        if member_ref in target_installed_mod_key_by_ref or target_by_mod_ref[member_ref][0]:
            # Vortex builds the member rules from this file again.
            _drop_generic_instructions(native_source)
            _drop_generic_instructions(native_mod)
        native_mod["source"] = native_source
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
                    "tag": _vortex_collection_member_tag(member_ref),
                }
                bundle_folder_names_by_ref[member_ref] = generated_name
        # Vortex checks this format, finds the category by name and uses "type" as the mod type.
        native_details = _mapping(native_mod.get("details"))
        native_type = str(native_details.get("type") or "")
        native_details["type"] = "" if native_type in {"mod", "game-file"} else native_type
        category = member_category(record, native_details.pop("category", None))
        if category:
            native_details["category"] = category
        native_mod["details"] = native_details
        # Older exports name every mod author "Anonymous"; Vortex would store that on install.
        native_mod.pop("author", None)
        author = member_credits(record, member_ref).get("author")
        if author:
            native_mod["author"] = author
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

    def _reconstruct_collection_member_fomod_from_installed_target() -> None:
        if not chosen.get("reconstruct_fomod", True):
            return
        from .fomod_install_check import skipped_for_wrong_files
        from .vortex_direct import _vortex_target_fomod_for_matching
        for member_ref, member_record in mods_by_id.items():
            if not isinstance(member_record, dict):
                continue
            current_fomod = member_record.get("fomod") if isinstance(member_record.get("fomod"), dict) else None
            current_state = str(current_fomod.get("selectionState") or "").casefold() if isinstance(current_fomod, dict) else "missing"
            conversion = current_fomod.get("fomodPlusConversion") if isinstance(current_fomod, dict) else None
            needs_reconstruction = (
                current_state not in {"known", "complete"}
                or (isinstance(conversion, dict) and conversion.get("status") == "skipped")
            )
            if not needs_reconstruction or skipped_for_wrong_files(current_fomod):
                continue
            target_mod_key = target_installed_mod_key_by_ref.get(member_ref)
            target_record = target_installed_mod_record_by_ref.get(member_ref)
            target_match = target_by_mod_ref.get(member_ref)
            if not target_mod_key or not isinstance(target_record, dict) or not target_match:
                continue
            target_download = target_match[1] if isinstance(target_match[1], dict) else {}
            source_archive = member_record.get("archive") if isinstance(member_record.get("archive"), dict) else {}
            source_name = Path(str(source_archive.get("fileName") or "").replace("\\", "/")).name.casefold()
            target_attrs = _mapping(target_record.get("attributes"))
            target_download_attrs = _mapping(target_download.get("attributes"))
            target_name = str(
                target_attrs.get("fileName") or target_download.get("fileName")
                or target_download_attrs.get("fileName") or target_download.get("name") or ""
            ).casefold()
            source_size = source_archive.get("sizeBytes")
            target_size = target_attrs.get("fileSize", target_attrs.get("modSize", target_download.get("size")))
            source_module_sha = str(current_fomod.get("moduleConfigSha256") or "").casefold() if isinstance(current_fomod, dict) else ""
            same_archive = bool(source_module_sha) or bool(
                source_name and target_name and source_name == target_name
                and isinstance(source_size, int) and not isinstance(source_size, bool)
                and isinstance(target_size, int) and not isinstance(target_size, bool)
                and source_size == target_size
            )
            if not same_archive:
                continue
            try:
                rebuilt = _vortex_target_fomod_for_matching(
                    state, root, str(game_id), str(target_mod_key), target_record,
                    target_downloads, logger,
                    require_module_config_identity=bool(current_fomod and current_fomod.get("moduleConfigSha256")),
                )
            except (OSError, RuntimeError, ValueError, TypeError) as exc:
                logger.warning(
                    "Collection import could not reconstruct FOMOD data from installed Vortex files: mod=%s error=%s",
                    member_record.get("name") or member_ref, exc,
                )
                continue
            if not isinstance(rebuilt, dict) or rebuilt.get("selectionState") != "known":
                continue
            if (current_fomod and current_fomod.get("moduleConfigSha256")
                    and str(current_fomod.get("moduleConfigSha256")).casefold()
                    != str(rebuilt.get("moduleConfigSha256") or "").casefold()):
                continue
            rebuilt = deepcopy(rebuilt)
            rebuilt["selectionSource"] = "reconstructed_from_installed_vortex_target"
            rebuilt["reconstructionEvidence"] = {
                "archiveFileName": source_archive.get("fileName"),
                "archiveSizeBytes": source_size,
                "targetModKey": str(target_mod_key),
            }
            member_record["fomod"] = rebuilt
            logger.info(
                "Collection import reconstructed missing/invalid FOMOD selection from installed target files: member=%s groups=%d",
                member_ref, len(rebuilt.get("selections") or []),
            )

    def _archive_of_member(mod_ref: str) -> Path | None:
        """Return the archive of a member in this Vortex instance."""
        from .vortex_files import _resolve_vortex_download_archive
        target_match = target_by_mod_ref.get(mod_ref)
        target_download = target_match[1] if target_match and isinstance(target_match[1], dict) else {}
        target_record = target_installed_mod_record_by_ref.get(mod_ref)
        if not isinstance(target_record, dict):
            target_record = {
                "id": mod_ref,
                "attributes": {"fileName": (target_download.get("fileName") or _mapping(target_download.get("attributes")).get("fileName") or target_download.get("name"))} if target_download else {},
            }
        if not target_download and not target_record.get("attributes"):
            return None
        return _resolve_vortex_download_archive(
            state, target_record, target_download, target_snapshot, str(target_game),
        )[0]

    def _read_member_installers_ahead() -> None:
        """Let threads read the installers, which takes seconds for each large archive."""
        if not chosen.get("fomod", True) or not chosen.get("vortex_fomod_to_mo2_plus", False):
            return
        from .archive_read_ahead import read_ahead
        paths = []
        for mod_ref, record in mods_by_id.items():
            fomod = _mapping(_mapping(record).get("fomod"))
            if isinstance(fomod.get("rawMO2Selection"), dict) or isinstance(fomod.get("rawVortexChoices"), dict):
                try:
                    paths.append(_archive_of_member(mod_ref))
                except (OSError, RuntimeError, ValueError, TypeError):
                    continue  # reported when the member is handled
        read_ahead([path for path in paths if path is not None], logger)

    def _mmt_fomod_plus_data_for_member(mod_ref: str, record: dict[str, Any]) -> dict[str, Any] | None:
        if not chosen.get("fomod", True) or not chosen.get("vortex_fomod_to_mo2_plus", False):
            return None
        fomod = record.get("fomod") if isinstance(record.get("fomod"), dict) else {}
        vortex_ext = _mapping(_mapping(record.get("extensions")).get("vortex"))
        install_spec = _mapping(vortex_ext.get("installSpec"))
        existing_mmt = install_spec.get("mvtbFomodPlusData")
        if isinstance(existing_mmt, dict) and isinstance(_mapping(existing_mmt.get("payload")).get("steps"), list):
            return sanitize_collection_value(existing_mmt, key="mvtbFomodPlusData")
        payload = fomod.get("rawMO2Selection")
        conversion_source = str(fomod.get("selectionSource") or "").casefold()
        conversion_report: dict[str, Any] = {"status": "already_present"}
        has_plus_payload = isinstance(payload, dict) and isinstance(payload.get("steps"), list)
        raw_vortex = fomod.get("rawVortexChoices")
        target_archive = None
        if has_plus_payload or isinstance(raw_vortex, dict):
            try:
                target_archive = _archive_of_member(mod_ref)
            except (OSError, RuntimeError, ValueError, TypeError) as archive_exc:
                logger.info(
                    "Collection import could not resolve the exact target archive for FOMOD Plus enrichment: member=%s error=%s",
                    mod_ref, archive_exc,
                )
        if not has_plus_payload:
            if not isinstance(raw_vortex, dict) or target_archive is None:
                logger.info(
                    "Collection import left FOMOD Plus enrichment unchanged because source choices or the exact local archive are unavailable: member=%s",
                    mod_ref,
                )
                return None
            try:
                from .fomod_conversion import convert_vortex_choices_to_mo2_fomod_plus
                payload, conversion_report = convert_vortex_choices_to_mo2_fomod_plus(raw_vortex, target_archive, logger)
            except (OSError, RuntimeError, ValueError, TypeError) as exc:
                logger.warning("Collection import FOMOD Plus conversion failed for %s: %s", mod_ref, exc)
                return None
            if not isinstance(payload, dict):
                logger.info(
                    "Collection import skipped FOMOD Plus conversion for %s: %s",
                    mod_ref, conversion_report.get("reason"),
                )
                return None
            source_module_sha = str(fomod.get("moduleConfigSha256") or "").casefold()
            target_module_sha = str(conversion_report.get("moduleConfigSha256") or "").casefold()
            if source_module_sha and source_module_sha != target_module_sha:
                logger.warning("Collection import rejected FOMOD Plus conversion because ModuleConfig identity differs: member=%s", mod_ref)
                return None
            source_archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
            source_archive_name = Path(str(source_archive.get("fileName") or "").replace("\\", "/")).name.casefold()
            source_archive_size = source_archive.get("sizeBytes")
            target_archive_size = target_archive.stat().st_size
            if not source_module_sha and not (
                source_archive_name == target_archive.name.casefold()
                and isinstance(source_archive_size, int) and not isinstance(source_archive_size, bool)
                and source_archive_size == target_archive_size
            ):
                logger.warning("Collection import rejected FOMOD Plus conversion because source archive identity is unavailable or differs: member=%s", mod_ref)
                return None
            if source_archive_name and source_archive_name != target_archive.name.casefold() and not source_module_sha:
                logger.warning("Collection import rejected FOMOD Plus conversion because archive names differ: member=%s", mod_ref)
                return None
            if isinstance(source_archive_size, int) and source_archive_size != target_archive_size and not source_module_sha:
                logger.warning("Collection import rejected FOMOD Plus conversion because archive sizes differ: member=%s", mod_ref)
                return None
            conversion_source = "vortex_fomod_plus_conversion"
        if target_archive is None:
            # Preserve a previously converted payload without pretending that
            # its archive identity has been freshly checked on this machine.
            module_sha = str(fomod.get("moduleConfigSha256") or "").casefold()
            if not module_sha:
                return None
            return {
                "schemaVersion": 1, "format": "mo2-fomod-plus",
                "payload": deepcopy(payload), "moduleConfigSha256": module_sha,
                "archiveFileName": record.get("archive", {}).get("fileName") if isinstance(record.get("archive"), dict) else None,
                "archiveSizeBytes": record.get("archive", {}).get("sizeBytes") if isinstance(record.get("archive"), dict) else None,
                "source": conversion_source or "preserved_mo2_fomod_plus",
            }
        try:
            from .fomod_reconstruction import read_fomod_module_config_identity
            identity = read_fomod_module_config_identity(target_archive, logger)
        except (OSError, RuntimeError, ValueError, TypeError):
            return None
        module_sha = str(identity.get("moduleConfigSha256") or "").casefold()
        if identity.get("moduleConfigIdentityState") != "verified":
            return None
        source_module_sha = str(fomod.get("moduleConfigSha256") or "").casefold()
        if source_module_sha and source_module_sha != module_sha:
            return None
        if not source_module_sha:
            source_archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
            source_archive_name = Path(str(source_archive.get("fileName") or "").replace("\\", "/")).name.casefold()
            source_archive_size = source_archive.get("sizeBytes")
            if not (source_archive_name == target_archive.name.casefold()
                    and isinstance(source_archive_size, int) and not isinstance(source_archive_size, bool)
                    and source_archive_size == target_archive.stat().st_size):
                logger.warning(
                    "Collection import did not reuse FOMOD Plus data without a matching source archive identity: member=%s",
                    mod_ref,
                )
                return None
        if not (isinstance(payload, dict) and isinstance(payload.get("steps"), list)):
            return None
        return {
            "schemaVersion": 1, "format": "mo2-fomod-plus",
            "payload": deepcopy(payload), "moduleConfigSha256": module_sha,
            "moduleConfigPath": identity.get("moduleConfigPath"),
            "archiveFileName": target_archive.name,
            "archiveSizeBytes": target_archive.stat().st_size,
            "source": conversion_source or "preserved_mo2_fomod_plus",
        }

    def _attach_member_fomod_plus_data(new_rule: dict[str, Any], mod_ref: str, record: dict[str, Any]) -> None:
        plus_data = _mmt_fomod_plus_data_for_member(mod_ref, record)
        if plus_data is None:
            return
        extra = _mapping(new_rule.get("extra"))
        extra["mvtbFomodPlusData"] = plus_data
        new_rule["extra"] = extra

    _reconstruct_collection_member_fomod_from_installed_target()
    _read_member_installers_ahead()

    def portable_member_rule(mod_ref: str, record: dict[str, Any], kind: str,
                             original: dict[str, Any] | None = None) -> dict[str, Any]:
        native_mod = native_collection_mods_by_ref.get(mod_ref)
        if native_mod is None:
            native_mod = deepcopy(native_mod_by_ref.get(mod_ref) or _native_collection_mod_from_manifest_record(
                record, member_domain(record, str(_mapping(manifest.get("game")).get("domain") or target_game)),
                optional=(kind == "recommends"), phase=0,
            ))
        generated = _native_collection_member_rule(
            native_mod, reference_game(native_mod), member_ref=mod_ref,
        )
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
        _attach_member_fomod_plus_data(generated, mod_ref, record)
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
            if generated["reference"].get("gameId"):
                portable["gameId"] = generated["reference"]["gameId"]
            generated["reference"] = portable
        generated_reference = _mapping(generated.get("reference"))
        if generated_reference.get("id") in (None, ""):
            generated_reference["idHint"] = _vortex_collection_member_id_hint(mod_ref)
        generated["reference"] = generated_reference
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
                member_record = mods_by_id.get(mod_ref)
                if isinstance(member_record, dict):
                    _attach_member_fomod_plus_data(preserved_rule, mod_ref, member_record)
                new_rules.append(preserved_rule)
            elif mod_ref and rule_kind in {"requires", "recommends"} and mod_ref in bundle_folder_names_by_ref:
                record = mods_by_id.get(mod_ref, {})
                bundled_rule = portable_member_rule(mod_ref, record, rule_kind, preserved_rule)
                _attach_member_credits(bundled_rule, mod_ref, record)
                new_rules.append(bundled_rule)
            elif target_archive_id:
                target_download = _mapping(target_downloads.get(target_archive_id))
                original_ref = deepcopy(reference)
                reference = _vortex_reference_for_download(
                    target_download, target_archive_id, target_game,
                    str(reference.get("idHint") or (target_match[2].get("name") if target_match else name)),
                    original_ref,
                )
                preserved_rule["reference"] = reference
                member_record = mods_by_id.get(mod_ref or "")
                if isinstance(member_record, dict):
                    _attach_member_fomod_plus_data(preserved_rule, mod_ref or "", member_record)
                    _attach_member_credits(preserved_rule, mod_ref or "", member_record)
                new_rules.append(preserved_rule)
            elif rule_kind is not None:
                # No target download is not a broken Collection member. Generate
                # Vortex's portable rule from ICollectionMod's source descriptor.
                record = mods_by_id.get(mod_ref or "", {})
                if not isinstance(record, dict):
                    unresolved.append(f"{rule_kind} rule #{raw_index + 1}: missing source member descriptor")
                    continue
                open_rule = portable_member_rule(mod_ref or str(record.get("id") or ""), record, rule_kind, preserved_rule)
                _attach_member_credits(open_rule, mod_ref or "", record)
                new_rules.append(open_rule)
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
            _attach_member_fomod_plus_data(new_rule, mod_ref, record)
            _attach_member_credits(new_rule, mod_ref, record)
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
    for rule in new_rules:
        if _collection_dependency_kind(rule) in {"requires", "recommends"} and isinstance(rule.get("reference"), dict):
            _complete_member_reference(rule["reference"], _game_domain(str(rule["reference"].get("gameId") or target_game)))
            if rule["reference"].get("id") or rule["reference"].get("archiveId"):
                _drop_generic_instructions(rule.get("extra"))

    expected_wabbajack_member_count: int | None = None
    expected_wabbajack_membership_row_keys: list[str] | None = None
    expected_wabbajack_membership_rule_fingerprints: dict[str, str] | None = None
    expected_wabbajack_native_member_count: int | None = None
    if is_wabbajack_native_collection:
        expected_member_refs = [str(item.get("modRef") or "") for item in collection_entries]
        if len(expected_member_refs) != len(set(expected_member_refs)) or any(not item for item in expected_member_refs):
            raise CollectionTransferError("Wabbajack native Collection member map contains missing or duplicate member references.")
        if set(native_collection_mods_by_ref) != set(expected_member_refs):
            missing_native = sorted(set(expected_member_refs) - set(native_collection_mods_by_ref))
            extra_native = sorted(set(native_collection_mods_by_ref) - set(expected_member_refs))
            raise CollectionTransferError(
                "Wabbajack native Collection descriptors do not cover exactly the expected members. "
                f"Missing={missing_native[:5]} extra={extra_native[:5]}"
            )
        expected_wabbajack_member_count = len(expected_member_refs)
        expected_wabbajack_native_member_count = len(native_collection_mods_by_ref)
        expected_wabbajack_membership_row_keys = _ensure_unique_wabbajack_membership_row_keys(
            new_rules, collection_entries,
            reserved_local_ids={str(key) for key in target_game_mods},
        )
        expected_wabbajack_membership_rule_fingerprints = {
            row_key: json.dumps(
                sanitize_collection_value(rule), ensure_ascii=False,
                sort_keys=True, separators=(",", ":"),
            )
            for row_key, rule in zip(expected_wabbajack_membership_row_keys, new_rules)
        }
        if len(expected_wabbajack_membership_rule_fingerprints) != expected_wabbajack_member_count:
            raise CollectionTransferError(
                "Wabbajack Collection membership rules do not have one unique, verifiable identity per expected member."
            )
        logger.info(
            "Wabbajack Collection membership identity prepared: expected_members=%d generated_rules=%d unique_vortex_row_keys=%d installed_links=%d portable_or_download_members=%d",
            expected_wabbajack_member_count, len(new_rules), len(expected_wabbajack_membership_row_keys),
            len(target_installed_mod_key_by_ref),
            sum(1 for rule in new_rules if not _mapping(rule.get("reference")).get("id")),
        )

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
    raw_native_mod_rules = [deepcopy(item) for item in raw_native_mod_rules if isinstance(item, dict)] \
        if isinstance(raw_native_mod_rules, list) else []
    if not chosen["requires_recommends"]:
        before_relation_count = len(raw_native_mod_rules)
        raw_native_mod_rules = [
            item for item in raw_native_mod_rules
            if str(
                _mapping(item.get("rule")).get("type") or item.get("type") or ""
            ).strip().casefold() not in {"requires", "required", "recommends", "recommend", "recommended"}
        ]
        if before_relation_count != len(raw_native_mod_rules):
            logger.info(
                "Collection import excluded native Requires/Recommends rules by selection: skipped=%d",
                before_relation_count - len(raw_native_mod_rules),
            )
    if raw_native_mod_rules:
        native_collection_rules_for_record.extend(deepcopy(raw_native_mod_rules))

    native_mod_map_raw = native_mod_map_for_import
    native_index_to_ref = {
        int(item.get("nativeIndex")): str(item.get("modRef"))
        for item in native_mod_map_raw if isinstance(item, dict)
        and str(item.get("nativeIndex", "")).isdigit() and isinstance(item.get("modRef"), str)
    }
    # Resolve rule endpoints against the final descriptors that will be written
    # to collection.json. This matters when an attached sidecar changes a member
    # from Nexus/manual to bundle: its stable per-member tag must match the rule.
    native_mods = [
        native_collection_mods_by_ref.get(native_index_to_ref.get(index, ""),
                                          native_collection_mods[index])
        for index in range(len(native_collection_mods))
    ]

    # Wabbajack metadata exports before v0.150 may have a complete native
    # Collection catalogue but an empty nativeModRules array. Reconstruct the
    # Vortex order graph from the full MO2 profile priority list at import time
    # as well, so older Profile Data JSON files get the same behavior as fresh
    # Wabbajack analysis exports. Use the final member descriptors (after local
    # sidecar bundling) so the rules' reference tags exactly match ICollection.mods.
    wabbajack_order_mapping_for_import = deepcopy(_mapping(collection_info.get("wabbajackOrderMapping")))
    if is_wabbajack_native_collection:
        profile_records_for_order = [
            record for record in mods_by_id.values()
            if isinstance(record, dict)
            and bool(_mapping(_mapping(record.get("extensions")).get("wabbajack")).get("profileMember"))
        ]
        source_profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
        source_profile_for_order = next(
            (item for item in source_profiles if isinstance(item, dict)), {}
        )
        full_profile_entries_for_order = (
            source_profile_for_order.get("mods")
            if isinstance(source_profile_for_order.get("mods"), list) else []
        )
        final_native_mods_for_order: list[dict[str, Any]] = []
        complete_native_mapping = True
        for native_index in range(len(native_mods)):
            member_ref = native_index_to_ref.get(native_index)
            final_member = native_collection_mods_by_ref.get(str(member_ref or ""))
            if not isinstance(final_member, dict):
                complete_native_mapping = False
                break
            final_native_mods_for_order.append(final_member)
        if complete_native_mapping and len(final_native_mods_for_order) == len(native_mods):
            wabbajack_manifest_extension = _mapping(_mapping(manifest.get("extensions")).get("wabbajack"))
            import_wabbajack_directives = (
                wabbajack_manifest_extension.get("directives")
                if isinstance(wabbajack_manifest_extension.get("directives"), list) else []
            )
            import_wabbajack_archives = (
                wabbajack_manifest_extension.get("archives")
                if isinstance(wabbajack_manifest_extension.get("archives"), list) else []
            )
            generated_order_rules, generated_order_diagnostics = _wabbajack_native_mod_order_rules(
                full_profile_entries_for_order,
                profile_records_for_order,
                final_native_mods_for_order,
                native_mod_map_raw,
                game_id=target_game,
                directives=import_wabbajack_directives,
                archive_rows=import_wabbajack_archives,
            )
            # Planned Wabbajack directive targets are diagnostics only. Remove
            # obsolete MMT-generated pre-install Wabbajack order rules from old
            # packages, but preserve all unrelated/native user-authored rules.
            previous_mapping_was_generated = str(wabbajack_order_mapping_for_import.get("source") or "") in {
                "wabbajack-profile-modlist-priority",
                "wabbajack-file-overlap-priority",
            }
            order_types_for_import = {
                "before", "after", "load_before", "load_after", "loadbefore", "loadafter",
            }
            retained_native_rules = []
            for raw_native_rule in raw_native_mod_rules:
                rule_type_value = str(
                    _mapping(raw_native_rule).get("type")
                    or _mapping(_mapping(raw_native_rule).get("rule")).get("type")
                    or ""
                ).strip().casefold().replace("-", "_")
                if previous_mapping_was_generated and rule_type_value in order_types_for_import:
                    continue
                if raw_native_rule not in retained_native_rules:
                    retained_native_rules.append(raw_native_rule)
            if previous_mapping_was_generated or generated_order_diagnostics.get("fileOverlapPairCount", 0):
                raw_native_mod_rules = retained_native_rules
                wabbajack_order_mapping_for_import = generated_order_diagnostics
            elif not raw_native_mod_rules:
                raw_native_mod_rules = retained_native_rules
                wabbajack_order_mapping_for_import = generated_order_diagnostics
            logger.info(
                "Wabbajack planned MO2 file-overlap candidates prepared for post-install verification: "
                "members=%d mapped=%d ambiguous=%d no_profile_order=%d overlap_pairs=%d candidate_member_pairs=%d",
                generated_order_diagnostics.get("nativeMembers", 0),
                generated_order_diagnostics.get("orderMappedMembers", 0),
                generated_order_diagnostics.get("ambiguousArchiveMembers", 0),
                generated_order_diagnostics.get("membersWithoutProfileOrder", 0),
                generated_order_diagnostics.get("fileOverlapPairCount", 0),
                generated_order_diagnostics.get("candidateNativeMemberPairCount", 0),
            )
        else:
            logger.warning(
                "Wabbajack MO2 priority rules were not reconstructed because the final native member map is incomplete: "
                "expected=%d final=%d",
                len(native_mods), len(final_native_mods_for_order),
            )
        native_collection_rules_for_record = deepcopy(raw_native_mod_rules)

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
        # Current Vortex references use idHint or id.
        for field in ("idHint", "id"):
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

    def _resolve_native_collection_mod(reference: dict[str, Any]) -> tuple[str | None, str]:
        """Resolve an ICollection IModReference to a unique collection member.

        A rule.reference may point outside Collection membership, but multiple
        matching member descriptors are not an external endpoint. Callers must
        distinguish that ambiguity from a genuine portable external reference.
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
            return matches[0], "resolved_native_collection_member"
        if len(matches) > 1:
            return None, f"ambiguous_native_collection_member_matches={len(matches)}"
        # A local LevelDB-derived bundle may not carry ICollection.mods. Resolve
        # a member only from its exact saved metadata, never by display name.
        saved = _exact_saved_descriptor_mod_ref({
            "modId": want_mod, "fileId": want_file, "fileMD5": want_md5,
            "logicalFileName": want_logical, "fileExpression": want_expression,
            "tag": want_tag,
        })
        if saved:
            return saved, "resolved_saved_descriptor"
        return None, "no_matching_collection_member"

    def _unlinked_download_for_manifest_record(record: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
        """Find one available download by exact Nexus file identity or archive name."""
        identifiers = _mapping(record.get("identifiers"))
        wanted_mod = str(identifiers.get("nexusModId") or "").strip()
        wanted_file = str(identifiers.get("nexusFileId") or "").strip()
        wanted_name = str(_mapping(record.get("archive")).get("fileName") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
        matches: list[tuple[str, dict[str, Any]]] = []
        for raw_download_id, raw_download in target_downloads.items():
            download = _mapping(raw_download)
            info = _mapping(download.get("modInfo"))
            meta = _mapping(info.get("meta"))
            details = _mapping(meta.get("details")) or _mapping(info.get("details"))
            actual_mod = str(details.get("modId") or meta.get("modId") or "").strip()
            actual_file = str(details.get("fileId") or meta.get("fileId") or "").strip()
            candidate_name = str(meta.get("fileName") or _download_filename(download) or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
            if wanted_mod and wanted_file:
                matched = actual_mod == wanted_mod and actual_file == wanted_file
            elif wanted_file:
                matched = actual_file == wanted_file
            elif wanted_name:
                matched = candidate_name == wanted_name
            else:
                matched = False
            if matched:
                matches.append((str(raw_download_id), download))
        return matches[0] if len(matches) == 1 else None

    def _portable_collection_rule_reference(reference: dict[str, Any]) -> dict[str, Any] | None:
        """Return a native Vortex reference, deriving it from saved portable metadata when needed."""
        ref = deepcopy(_mapping(reference))
        bridge_fields = {"mvtbTargetDescriptor", "mvtbTargetProfileMember", "mvtbSourceDescriptor"}
        if _has_vortex_portable_reference_identity(ref):
            return sanitize_collection_value({key: value for key, value in ref.items() if key not in bridge_fields})
        # Profile Transfer descriptors are not themselves valid Vortex
        # ICollection references. Convert their exact archive filename and
        # version to Vortex's portable fileExpression/versionMatch pair so an
        # endpoint outside the selected profile can still be deferred safely.
        descriptor = _mapping(ref.get("mvtbTargetDescriptor"))
        if descriptor:
            portable = _native_mod_reference_from_manifest_record(descriptor)
            if portable:
                return sanitize_collection_value(portable)
        return None

    def _portable_profile_member_reference(mod_ref: str | None) -> dict[str, Any] | None:
        """Build a portable endpoint from the exact selected manifest record.

        A local Vortex id/idHint/archiveId is not portable. The manifest modRef
        remains the authoritative member key; this additional descriptor lets
        a future MMT reader rebind either endpoint after the target is installed.
        Do not manufacture a filename from the display name for local-only mods.
        """
        reference_key = str(mod_ref or "").strip()
        record = _mapping(mods_by_id.get(reference_key)) if reference_key else {}
        if not record:
            return None
        attrs = _manifest_record_vortex_attributes(record)
        if not any(attrs.get(field) not in (None, "") for field in ("fileName", "fileMD5", "logicalFileName")):
            return None
        portable = _native_mod_reference_from_manifest_record(record)
        if not _has_vortex_portable_reference_identity(portable):
            return None
        return sanitize_collection_value(portable)

    pending_mod_rules: list[tuple[str, str | None, dict[str, Any], str, dict[str, Any] | None]] = []
    if chosen["mod_rules"] and isinstance(raw_native_mod_rules, list) and raw_native_mod_rules:
        for rule_index, raw_rule in enumerate(raw_native_mod_rules):
            if not isinstance(raw_rule, dict):
                continue
            rule_type = _rule_type(raw_rule)
            if rule_type in {"requires", "required", "recommends", "recommend", "recommended"} and not chosen["requires_recommends"]:
                logger.info(
                    "Skipping native Vortex %s rule at index %d because Requires/Recommends transfer is disabled",
                    rule_type, rule_index,
                )
                continue
            if rule_type not in {"before", "after", "load_before", "load_after", "loadbefore", "loadafter", "requires", "required", "conflicts", "recommends", "recommend", "recommended", "provides"}:
                logger.warning("Skipping unsupported native Vortex mod rule type at index %d: %s", rule_index, rule_type)
                continue
            source_mod_ref, source_resolution = _resolve_native_collection_mod(_mapping(raw_rule.get("source")))
            raw_reference = _mapping(raw_rule.get("reference"))
            destination_mod_ref, destination_resolution = _resolve_native_collection_mod(raw_reference)
            portable_reference = _portable_collection_rule_reference(raw_reference)
            if not source_mod_ref:
                if "ambiguous" in source_resolution.casefold():
                    native_mod_rule_unresolved.append(
                        f"modRules[{rule_index}] ({rule_type}): ambiguous Collection source endpoint ({source_resolution})"
                    )
                    continue
                native_mod_rule_unresolved.append(f"modRules[{rule_index}] ({rule_type}): collection source is not one of ICollection.mods")
                continue
            if destination_mod_ref == source_mod_ref:
                native_mod_rule_unresolved.append(f"modRules[{rule_index}] ({rule_type}): source and reference resolve to the same collection member")
                continue
            if not destination_mod_ref and "ambiguous" in destination_resolution.casefold():
                native_mod_rule_unresolved.append(
                    f"modRules[{rule_index}] ({rule_type}): ambiguous Collection target endpoint ({destination_resolution})"
                )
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

    # MMT profile exports preserve the Vortex profile's current per-mod rules.
    # Native Vortex Collection exports use ICollection.modRules instead; when
    # that canonical array is present, do not replay the per-mod copies.
    has_native_collection_rules = bool(raw_native_mod_rules)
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
                # Collection membership requires/recommends are represented by
                # ICollection.mods. Native per-mod relationship rules are only
                # replayed when their dedicated selection option is enabled.
                # Automatically generated remote rules are omitted because the
                # receiving installation may regenerate them independently.
                if rule_type in {"requires", "required", "recommends", "recommend", "recommended"}:
                    if not chosen["requires_recommends"]:
                        continue
                if rule_type not in {"before", "after", "load_before", "load_after", "loadbefore", "loadafter", "requires", "required", "recommends", "recommend", "recommended", "conflicts", "provides"}:
                    continue
                if _mapping(raw_rule.get("extra")).get("automatic") is True:
                    native_mod_rule_external.append(
                        f"{owner_record.get('name') or owner_ref} modRules[{rule_index}] ({rule_type}): automatic rule skipped like Vortex extractModRules"
                    )
                    continue
                reference = _rule_reference(raw_rule)
                destination_ref, resolution = _resolve_bundle_mod_ref(reference)
                portable_reference = _portable_collection_rule_reference(reference)
                if not destination_ref and "ambiguous" in str(resolution).casefold():
                    # A portable-looking reference does not turn an ambiguous
                    # member pointer/descriptor into an external endpoint.
                    # Preserve the diagnostic and fail closed rather than
                    # silently redirecting a rule away from a Collection row.
                    native_mod_rule_unresolved.append(
                        f"{owner_record.get('name') or owner_ref} modRules[{rule_index}] ({rule_type}): ambiguous endpoint mapping ({resolution})"
                    )
                    continue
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

    # For MMT-managed native Collection imports, preserve relationships in the
    # selected profile's namespaced extension data. Vortex ICollection.modRules
    # is consumed by its global per-mod rule pipeline, so it is not a safe place
    # for rules that belong to only one profile.
    order_rule_types = {"before", "after", "load_before", "load_after", "loadbefore", "loadafter"}
    profile_scoped_relationships: list[dict[str, Any]] = []
    for source_mod_ref, destination_mod_ref, raw_rule, origin, portable_reference in pending_mod_rules:
        if not isinstance(raw_rule, dict):
            continue
        source_portable_reference = _portable_profile_member_reference(source_mod_ref)
        target_portable_reference = (
            _portable_profile_member_reference(destination_mod_ref)
            if destination_mod_ref else None
        ) or (deepcopy(portable_reference) if isinstance(portable_reference, dict) else None)
        profile_scoped_relationships.append({
            "type": _rule_type(raw_rule),
            "variant": 1 if _rule_type(raw_rule) in order_rule_types else None,
            "sourceModRef": str(source_mod_ref),
            "targetModRef": str(destination_mod_ref) if destination_mod_ref else None,
            "origin": str(origin),
            # Both endpoints have a portable descriptor when one is available.
            # sourceModRef/targetModRef remain the exact manifest member keys;
            # these descriptors are the stable cross-instance re-resolution aid.
            "portableSourceReference": sanitize_collection_value(source_portable_reference)
                if isinstance(source_portable_reference, dict) else None,
            "portableTargetReference": sanitize_collection_value(target_portable_reference)
                if isinstance(target_portable_reference, dict) else None,
            # Preserve the original rule for provenance, not as a target-local
            # identity source. The explicit portable fields above take priority.
            "sourceRule": sanitize_collection_value(raw_rule),
        })
    from .vortex_direct import _profile_source_manager
    if (profile_scoped_rule_storage and not is_wabbajack_native_collection
            and _profile_source_manager(manifest, "") == "mo2"):
        # MO2 has no before/after rules. Its order is the priority of the mods.
        from .plugin_dependencies import resolve_vortex_mod_staging_folder
        explicit_pairs = {
            frozenset((str(item["sourceModRef"]), str(item["targetModRef"])))
            for item in profile_scoped_relationships
            if str(item.get("type") or "").casefold() in order_rule_types and item.get("targetModRef")
        }
        target_keys = list(target_installed_mod_key_by_ref.values())
        staging_folders: dict[str, Path | None] = {}
        for member_ref, target_key in target_installed_mod_key_by_ref.items():
            target_record = _mapping(target_game_mods.get(target_key))
            if target_record and target_keys.count(target_key) == 1:
                staging_folders[member_ref] = resolve_vortex_mod_staging_folder(
                    state, root, target_game,
                    target_record.get("installationPath") or _mapping(target_record.get("attributes")).get("installationPath"),
                )
        conflict_order, read_refs = _mo2_file_conflict_order(
            selected_source_profile_entries, staging_folders, logger, suppressed_pairs=explicit_pairs,
            progress_callback=report_progress, cancel_check=cancel_check,
        )
        # The package knows the conflicts of mods that are not installed yet.
        active_member_refs = {
            str(item.get("modRef") or "") for item in selected_source_profile_entries if item.get("enabled") is True
        }
        saved_order = collection_info.get("mo2FileConflictOrder")
        for pair in saved_order if isinstance(saved_order, list) else []:
            winner_ref = str(_mapping(pair).get("winnerRef") or "")
            loser_ref = str(_mapping(pair).get("loserRef") or "")
            if (winner_ref != loser_ref and {winner_ref, loser_ref} <= active_member_refs
                    and not {winner_ref, loser_ref} <= read_refs
                    and frozenset((winner_ref, loser_ref)) not in explicit_pairs):
                conflict_order.append((winner_ref, loser_ref, 0))
        for winner_ref, loser_ref, shared_files in conflict_order:
            portable_winner = _portable_profile_member_reference(winner_ref)
            portable_loser = _portable_profile_member_reference(loser_ref)
            if (not {winner_ref, loser_ref} <= set(target_installed_mod_key_by_ref)
                    and (portable_winner is None or portable_loser is None)):
                continue  # Vortex could not find the missing mod by such a rule.
            profile_scoped_relationships.append({
                "type": "after",
                "variant": 2,
                "sourceModRef": winner_ref,
                "targetModRef": loser_ref,
                "origin": "mo2-priority-file-conflict",
                "portableSourceReference": portable_winner,
                "portableTargetReference": portable_loser,
                "evidence": {"sharedPathCount": shared_files},
                "sourceRule": {
                    "type": "after", "source": portable_winner or {}, "reference": portable_loser or {},
                },
            })
    profile_scoped_order_rule_count = sum(
        1 for item in profile_scoped_relationships
        if str(item.get("type") or "").casefold() in order_rule_types
    )
    profile_rule_enforcement = (
        build_profile_rule_enforcement_status(
            profile_scoped_order_rule_count, len(profile_scoped_relationships),
        )
        if profile_scoped_rule_storage else build_profile_rule_enforcement_status(0, 0)
    )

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

    wabbajack_staging_variant2_relationships: list[dict[str, Any]] = []
    wabbajack_staging_scan_diagnostics: dict[str, Any] | None = None
    if is_wabbajack_native_collection and profile_scoped_rule_storage:
        wabbajack_profile_member_records = [
            record for record in mods_by_id.values()
            if isinstance(record, dict)
            and bool(_mapping(_mapping(record.get("extensions")).get("wabbajack")).get("profileMember"))
        ]
        required_archive_refs: set[str] = set()
        for profile_entry in selected_source_profile_entries:
            if not isinstance(profile_entry, dict):
                continue
            profile_member_ref = str(profile_entry.get("modRef") or "").strip()
            member_record = _mapping(mods_by_id.get(profile_member_ref))
            member_wj = _mapping(_mapping(member_record.get("extensions")).get("wabbajack"))
            archive_refs = member_wj.get("archiveRefs") if isinstance(member_wj.get("archiveRefs"), list) else []
            required_archive_refs.update(str(value or "").strip() for value in archive_refs if str(value or "").strip())

        # First-pass collection creation happens before Vortex's native queue.
        # Do not scan a partially-installed target yet. A no-download path is
        # eligible only when every selected source archive already resolves to
        # one installed target record; a post-install reconciliation pass is
        # explicitly signalled by pre_resolved_mod_ids.
        all_selected_archives_installed = bool(required_archive_refs) and all(
            _installed_mod_for_ref(archive_ref) is not None for archive_ref in required_archive_refs
        )
        post_install_scan_allowed = pre_resolved_mod_ids is not None or all_selected_archives_installed
        if post_install_scan_allowed:
            from .plugin_dependencies import resolve_vortex_mod_staging_folder

            staging_inventory_by_archive_ref: dict[str, dict[str, Any]] = {}
            target_mod_key_by_archive_ref: dict[str, str] = {}
            portable_reference_by_archive_ref: dict[str, dict[str, Any]] = {}
            for archive_ref in sorted(required_archive_refs, key=str.casefold):
                installed = _installed_mod_for_ref(archive_ref)
                if installed is None:
                    continue
                target_mod_key, target_mod_record = installed
                target_mod_key_by_archive_ref[archive_ref] = target_mod_key
                attrs = _mapping(target_mod_record.get("attributes"))
                installation_path = target_mod_record.get("installationPath") or attrs.get("installationPath")
                stage_folder = resolve_vortex_mod_staging_folder(
                    state, root, target_game, installation_path,
                )
                if stage_folder is None:
                    staging_inventory_by_archive_ref[archive_ref] = {
                        "complete": False, "files": set(), "fileCount": 0,
                        "scanErrors": ["target_vortex_staging_folder_unavailable"],
                        "skippedReparsePoints": 0,
                    }
                else:
                    staging_inventory_by_archive_ref[archive_ref] = _scan_vortex_staging_mod_files(stage_folder)

                native_member = native_collection_mods_by_ref.get(archive_ref) or native_mod_by_ref.get(archive_ref)
                if isinstance(native_member, dict):
                    membership = _native_collection_member_rule(
                        native_member, reference_game(native_member), member_ref=archive_ref,
                    )
                    portable_ref = deepcopy(_mapping(membership.get("reference")))
                    portable_ref.pop("idHint", None)
                    if portable_ref:
                        portable_reference_by_archive_ref[archive_ref] = portable_ref

            wabbajack_staging_variant2_relationships, wabbajack_staging_scan_diagnostics = (
                _build_wabbajack_staging_variant2_relationships(
                    selected_source_profile_entries,
                    wabbajack_profile_member_records,
                    staging_inventory_by_archive_ref=staging_inventory_by_archive_ref,
                    target_mod_key_by_archive_ref=target_mod_key_by_archive_ref,
                    portable_reference_by_archive_ref=portable_reference_by_archive_ref,
                    include_deactivated=bool(chosen.get("transfer_deactivated_mods", False)),
                    existing_relationships=profile_scoped_relationships,
                    logger=logger,
                )
            )
            if wabbajack_staging_variant2_relationships:
                profile_scoped_relationships.extend(wabbajack_staging_variant2_relationships)
                profile_scoped_order_rule_count += len(wabbajack_staging_variant2_relationships)
            wabbajack_order_mapping_for_import["targetStagingScan"] = deepcopy(wabbajack_staging_scan_diagnostics)
            wabbajack_order_mapping_for_import["profileScopedVariant2RelationshipsGenerated"] = len(
                wabbajack_staging_variant2_relationships
            )
            logger.info(
                "Wabbajack post-install Vortex staging scan completed: status=%s scanned=%d overlaps=%d variant2_rules=%d incomplete=%d",
                wabbajack_staging_scan_diagnostics.get("status"),
                wabbajack_staging_scan_diagnostics.get("completeStagingInventories", 0),
                wabbajack_staging_scan_diagnostics.get("actualOverlapPairCount", 0),
                len(wabbajack_staging_variant2_relationships),
                len(wabbajack_staging_scan_diagnostics.get("incompleteInventories", [])),
            )
        else:
            wabbajack_staging_scan_diagnostics = {
                "source": "vortex-post-install-staging-inventory",
                "status": "deferred_until_native_installation_is_complete",
                "selectedArchiveRefs": len(required_archive_refs),
                "rulesGenerated": 0,
            }
            wabbajack_order_mapping_for_import["targetStagingScan"] = deepcopy(
                wabbajack_staging_scan_diagnostics
            )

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

    def _pointer_set(rule: dict[str, Any]) -> set[str]:
        payload = _rule_payload(rule)
        reference = _mapping(payload.get("reference"))
        return {str(value).strip() for value in (reference.get("idHint"), reference.get("id"))
                if value not in (None, "") and str(value).strip()}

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

    # Overwriting keeps the existing Vortex Collection ID. That preserves its
    # profile associations instead of orphaning every other profile that used
    # the same Collection. A genuinely new import receives a fresh ID.
    new_collection_id = existing_collection_id or (
        "vortex_collection_" + _new_vortex_profile_id(target_game_mods)
    )
    order_rule_total = profile_scoped_order_rule_count
    global_order_result: dict[str, Any] | None = None
    deferred_global_order_rules: list[dict[str, Any]] = []
    if global_order_storage:
        def installed_rule_endpoint(ref: Any, portable: Any) -> str | None:
            key = target_installed_mod_key_by_ref.get(str(ref or ""))
            if key and isinstance(target_game_mods.get(key), dict):
                return str(key)
            installed = _installed_mod_for_ref(str(ref)) if ref else None
            if installed is None and isinstance(portable, dict):
                installed = _find_installed_mod_for_reference(portable)
            return installed[0] if installed else None

        kept_relationships: list[dict[str, Any]] = []
        installed_order_rules: list[dict[str, Any]] = []
        for relationship in profile_scoped_relationships:
            source_rule = _mapping(relationship.get("sourceRule"))
            if (str(relationship.get("type") or "").casefold() not in order_rule_types
                    or vortex_rule_file_scope(source_rule) is not None):
                # A rule for a single file must not become an order for whole mods.
                kept_relationships.append(relationship)
                continue
            portable_source = relationship.get("portableSourceReference") or source_rule.get("source")
            portable_target = relationship.get("portableTargetReference") or source_rule.get("reference")
            source_key = installed_rule_endpoint(relationship.get("sourceModRef"), portable_source)
            target_key = installed_rule_endpoint(relationship.get("targetModRef"), portable_target)
            if source_key and target_key:
                if source_key != target_key:
                    installed_order_rules.append({
                        "type": relationship["type"], "sourceModRef": source_key, "targetModRef": target_key,
                    })
                continue
            if str(relationship.get("targetModRef") or "") not in native_collection_mods_by_ref:
                # The source profile still has rules for mods, or for old versions of mods, that
                # are not in this Collection. Nothing would ever install them through it.
                native_mod_rule_external.append(
                    f"{relationship.get('origin')} ({relationship.get('type')}): the other mod is neither in the Collection nor installed"
                )
                continue
            if not isinstance(portable_source, dict) or not isinstance(portable_target, dict):
                native_mod_rule_unresolved.append(
                    f"{relationship.get('origin')} ({relationship.get('type')}): a mod is not installed and has no portable reference"
                )
                continue
            # Vortex itself applies ICollection.modRules globally when it installs
            # the missing Collection members.
            deferred_rule = _canonical_vortex_collection_rule(source_rule, portable_source, portable_target)
            if deferred_rule not in deferred_global_order_rules:
                deferred_global_order_rules.append(deferred_rule)
                native_mod_rule_deferred.append(
                    f"{relationship.get('origin')} ({relationship.get('type')}): stored in the Collection until both mods are installed"
                )

        game_profiles: dict[str, Any] = {}

        def collect_profiles(node: Any) -> None:
            for key, value in _mapping(node).items():
                if isinstance(value, dict):
                    if isinstance(value.get("modState"), dict):
                        game_profiles[str(key)] = value
                    else:
                        collect_profiles(value)

        collect_profiles(_mapping(state.get("persistent")).get("profiles"))
        # The new Collection starts disabled. Check the order its members will
        # have once the user enables them in the target profile.
        target_profile = dict(_mapping(game_profiles.get(str(profile_id))))
        target_profile["modState"] = {
            **_mapping(target_profile.get("modState")),
            **{key: {"enabled": True} for key in target_installed_mod_key_by_ref.values()},
            **{rule[side]: {"enabled": True} for rule in installed_order_rules
               for side in ("sourceModRef", "targetModRef")},
        }
        game_profiles[str(profile_id)] = target_profile
        changed_mods: dict[str, Any] = {}
        global_order_result = replace_global_order_rules(
            installed_order_rules, changed_mods, target_game_mods, game_profiles,
            str(profile_id), target_game, set(), logger, collection_id=new_collection_id,
        )
        for mod_key in global_order_result["touchedModIds"]:
            updated_rules = changed_mods[mod_key]["rules"]
            native_mod_rule_updates[mod_key] = {"record": changed_mods[mod_key], "rules": updated_rules}
            original_global_mod_rules[mod_key] = sanitize_collection_value(updated_rules)
        profile_scoped_relationships = kept_relationships
        profile_scoped_order_rule_count = sum(
            1 for item in kept_relationships
            if str(item.get("type") or "").casefold() in order_rule_types
        )
        native_order_rule_applied = global_order_result["created"]
        native_order_rule_already_present = global_order_result["alreadyRepresented"]
        native_order_rule_removed = global_order_result["replaced"]
        native_order_rule_cycle_skipped = len(global_order_result["skippedConflicts"])
        order_warning = global_order_rule_warning(global_order_result)
        if profile_scoped_order_rule_count:
            order_warning = (order_warning + " " if order_warning else "") + (
                f"{profile_scoped_order_rule_count} rule(s) for single files were only stored in the profile and are not enforced by Vortex."
            )
        profile_rule_enforcement = {
            **profile_rule_enforcement,
            "nativeProfileSorterSupported": True,
            "nativeProfileSorterEnforced": bool(native_order_rule_applied or native_order_rule_already_present),
            "profileOrderEnforcementStatus": (
                "global_native_rules_created" if native_order_rule_applied
                else "global_native_rules_deferred" if deferred_global_order_rules
                else "no_global_order_rules_created"
            ),
            "profileOrderEnforcementWarning": order_warning,
            "profileOrderEnforcementNotice": global_order_rule_notice(global_order_result),
            "profileOrderEnforcementUpstreamIssue": None,
        }

    if not profile_scoped_rule_storage:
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

            original_source_reference = _mapping(raw_rule.get("source"))
            if _has_vortex_portable_reference_identity(original_source_reference):
                # Native ICollection.modRules are already expressed as portable
                # IModReference values. Preserve that source identity (including
                # Nexus IDs and the member tag) instead of rebuilding it from a
                # possibly sparse local Vortex record.
                source_reference = _portable_collection_rule_reference(original_source_reference)
            elif source_installed:
                source_key, source_record = source_installed
                source_reference = _vortex_mod_reference_from_record(state, target_game, source_key, source_record)
                if not source_reference:
                    # A partially populated LevelDB record can lack the attributes
                    # Vortex normally uses. Its mapped download is the next source.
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
                if destination_download:
                    target_reference = _portable_vortex_reference_for_download(
                        destination_download, str(destination_download_id or ""), target_game,
                        str(destination_manifest_record.get("name") or destination_mod_ref),
                        original_reference,
                        version_hint=destination_version_hint,
                    )
                else:
                    # A download can exist without a persistent.mods installation
                    # entry. Resolve that archive only by exact Nexus file identity
                    # (or exact archive filename when no Nexus IDs were provided)
                    # so the deferred rule carries Vortex's fileMD5 as well.
                    unlinked = _unlinked_download_for_manifest_record(destination_manifest_record)
                    if unlinked:
                        unlinked_id, unlinked_download = unlinked
                        target_reference = _portable_vortex_reference_for_download(
                            unlinked_download, unlinked_id, target_game,
                            str(destination_manifest_record.get("name") or destination_mod_ref),
                            original_reference,
                            version_hint=destination_version_hint,
                        )
                    else:
                        # No unambiguous download is available; preserve the
                        # exact manifest file name/version instead of its display
                        # label, leaving Vortex a useful portable endpoint.
                        target_reference = _native_mod_reference_from_manifest_record(
                            destination_manifest_record,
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
    if profile_scoped_rule_storage:
        # Do not let Vortex's stock collection postprocessor replay these into
        # persistent.mods[gameId][modId].rules. The source relationships are
        # stored in the selected profile feature below instead. With global order
        # storage, only rules waiting for missing members remain here.
        native_collection_rules_for_record = deferred_global_order_rules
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
        for entry in sorted(collection_entries, key=lambda item: int(item.get("priority", 0) or 0))
        if str(entry.get("modRef") or "") in native_collection_mods_by_ref
    ]
    # Vortex's ICollection schema uses info/mods/modRules; collection-level
    # before/after rules are portable descriptors, not target-local mod IDs.
    native_collection_document["modRules"] = deepcopy(native_collection_rules_for_record)
    safe_collection_document = sanitize_collection_value(native_collection_document)
    for safe_mod, member in zip(safe_collection_document["mods"], native_collection_document["mods"]):
        if member.get("author"):
            # The public mod author; only the Collection owner stays anonymous.
            safe_mod["author"] = member["author"]

    members_without_data = [
        str(mods_by_id[ref].get("name") or ref)
        for ref, (_archive_id, download, _record) in target_by_mod_ref.items()
        if ref not in bundle_folder_names_by_ref and mods_by_id[ref].get("modType") != "game-file"
        and not _member_has_usable_data(
            mods_by_id[ref], target_installed_mod_record_by_ref.get(ref), _mapping(download),
            _mapping(_mapping(native_collection_mods_by_ref.get(ref)).get("source")),
            state=state, root=root, game=target_game, download_root=download_root)
    ]
    logger.info(
        "Collection member resolution: installed_mod_links=%d sidecar_bundle_members=%d portable_only_members=%d; new collection initial_state=disabled",
        len(target_installed_mod_key_by_ref), len(bundle_folder_names_by_ref),
        sum(1 for ref, (archive_id, _download, _record) in target_by_mod_ref.items()
            if not archive_id and ref not in target_installed_mod_key_by_ref
            and ref not in bundle_folder_names_by_ref),
    )
    install_mode = deepcopy(_mapping(collection_info.get("installMode"))) if chosen["fomod"] else {}
    now = datetime.now().astimezone()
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
            # Vortex's native "Link Collection to Profile" feature uses this
            # relationship separately from profile.modState membership. The
            # source profile ID is deliberately not exported; always bind the
            # new Collection to the selected target profile.
            "associatedProfile": str(profile_id),
            "collection": {
                "installMode": install_mode,
                **({"modRules": sanitize_collection_value(native_collection_rules_for_record)}
                   if native_collection_rules_for_record else {}),
            },
        },
    }
    # Create it like a Collection that Vortex downloaded itself: it belongs to an
    # archive and is not in the Workshop. Vortex offers "Resume" only for these.
    download_folder = download_root / target_game if download_root is not None else None
    replaced_archives = own_archives(target_downloads, existing_collection_id)
    downloadable_members = members_for_vortex(new_rules)
    collection_archive_id = ""
    if download_folder is not None:
        collection_archive_id = _vortex_archive_id({str(key) for key in target_downloads})
        new_record["archiveId"] = collection_archive_id
        new_record["attributes"]["editable"] = False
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

    expected_profile_relationship_feature: dict[str, Any] | None = None
    if profile_scoped_rule_storage:
        profile_record_cursor: Any = profiles_root
        for part in profile_location:
            profile_record_cursor = _mapping(profile_record_cursor).get(part)
        profile_record = _mapping(profile_record_cursor)
        current_features = _mapping(profile_record.get("features"))
        expected_profile_relationship_feature = build_profile_scoped_relationship_feature(
            current_features.get("mmtProfileRelationships"),
            new_collection_id,
            name,
            profile_scoped_relationships,
        )
        selected_features_patch = selected_profile_patch.setdefault("features", {})
        if isinstance(selected_features_patch, dict):
            selected_features_patch["mmtProfileRelationships"] = deepcopy(expected_profile_relationship_feature)

    mods_patch = {new_collection_id: new_record}
    for mod_key, update in native_mod_rule_updates.items():
        mods_patch[mod_key] = {"rules": update["rules"]}
    patch = {"persistent": {"mods": {target_game: mods_patch}, "profiles": profile_patch}}
    # For a member that is only downloaded, Vortex reads author and uploader from the download.
    credited_downloads: dict[str, Any] = {}
    for member_ref, (archive_id, download, record) in target_by_mod_ref.items():
        if not archive_id or member_ref in target_installed_mod_key_by_ref or archive_id in replaced_archives:
            continue
        credits = missing_nexus_credits(
            download, member_credits(record, member_ref), _mapping(record.get("identifiers")).get("nexusModId"))
        if credits:
            credited_downloads[archive_id] = {"modInfo": {"nexus": {"modInfo": credits}}}
    # Vortex finds a downloaded member by its Nexus file, even if MMT did not match its name and size.
    open_member_by_file = {
        (str(ids.get("nexusModId")), str(ids.get("nexusFileId"))): (member_ref, record)
        for member_ref, record in mods_by_id.items() if member_ref not in target_installed_mod_key_by_ref
        for ids in [_mapping(record.get("identifiers"))] if ids.get("nexusModId") and ids.get("nexusFileId")
    }
    for archive_id, download in target_downloads.items():
        if archive_id in credited_downloads or archive_id in replaced_archives:
            continue
        info = _mapping(_mapping(download).get("modInfo"))
        ids = _mapping(_mapping(info.get("nexus")).get("ids"))
        member_ref, record = open_member_by_file.get((str(ids.get("modId")), str(ids.get("fileId"))), ("", {}))
        games = download.get("game") if isinstance(download.get("game"), list) else [download.get("game")]
        domain = _mapping(info.get("meta")).get("domainName")
        if not member_ref or target_game not in games or (
                domain and str(domain).casefold() != str(member_domain(record, manifest_domain)).casefold()):
            continue
        credits = missing_nexus_credits(download, member_credits(record, member_ref), ids.get("modId"))
        if credits:
            credited_downloads[archive_id] = {"modInfo": {"nexus": {"modInfo": credits}}}
    if credited_downloads:
        logger.info("Author/uploader added to Vortex downloads from local data: downloads=%d", len(credited_downloads))
    for archive_id, file_md5 in calculated_hashes.items():
        if archive_id not in replaced_archives:
            credited_downloads.setdefault(archive_id, {})["fileMD5"] = file_md5
    if credited_downloads:
        patch["persistent"]["downloads"] = {"files": credited_downloads}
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

    overwrite_delete_prefixes.extend(f"persistent###downloads###files###{key}" for key in replaced_archives)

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
                "Vortex", root, backup_path, logger, include_mod_files=False, include_downloads=False,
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
    collection_archive: Path | None = None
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
            json.dumps(safe_collection_document, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if is_wabbajack_native_collection:
            try:
                staged_collection_check = json.loads(collection_json_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise CollectionTransferError(f"Could not read back the staged Wabbajack Collection JSON: {exc}") from exc
            staged_members = staged_collection_check.get("mods") if isinstance(staged_collection_check.get("mods"), list) else []
            staged_mod_rules = staged_collection_check.get("modRules") if isinstance(staged_collection_check.get("modRules"), list) else []
            expected_staged_mod_rules = len(native_collection_rules_for_record)
            expected_member_tags = [
                str(_mapping(_mapping(item).get("source")).get("tag") or "").strip()
                for item in native_collection_mods_by_ref.values()
                if isinstance(item, dict)
            ]
            staged_tags = [
                str(_mapping(item.get("source")).get("tag") or "").strip()
                for item in staged_members if isinstance(item, dict)
            ]
            if (
                len(staged_members) != expected_wabbajack_native_member_count
                or len(staged_mod_rules) != expected_staged_mod_rules
                or len(staged_tags) != expected_wabbajack_native_member_count
                or any(not tag for tag in staged_tags)
                or len(staged_tags) != len(set(staged_tags))
                or set(staged_tags) != set(expected_member_tags)
                or staged_mod_rules != sanitize_collection_value(native_collection_rules_for_record)
            ):
                raise CollectionTransferError(
                    "Staged Vortex collection.json read-back did not preserve the complete Wabbajack catalogue/order rules. "
                    f"Expected members={expected_wabbajack_native_member_count}, got={len(staged_members)}; "
                    f"expected unique member tags={len(set(expected_member_tags))}, got={len(set(staged_tags))}; "
                    f"expected modRules={expected_staged_mod_rules}, got={len(staged_mod_rules)}."
                )
        logger.info(
            "Created Vortex-native Collection staging layout: path=%s collection_json=%s bundled_members=%d",
            staging_folder, collection_json_path, bundled_count,
        )
        if collection_archive_id:
            collection_archive, download_row = write_collection_archive(
                staging_folder, download_folder, collection_archive_id, new_collection_id, name, target_game,
                logger, cancel_check)
            patch["persistent"].setdefault("downloads", {"files": {}})["files"][collection_archive_id] = download_row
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
        if profile_scoped_rule_storage:
            changed_global_rule_owners: list[str] = []
            for prior_mod_key, expected_rules in original_global_mod_rules.items():
                actual_mod = verify_mods.get(prior_mod_key)
                actual_rules = (
                    sanitize_collection_value(_mapping(actual_mod).get("rules"))
                    if isinstance(actual_mod, dict) else None
                )
                if actual_rules != expected_rules:
                    changed_global_rule_owners.append(prior_mod_key)
            if changed_global_rule_owners:
                raise CollectionTransferError(
                    "Vortex read-back verification failed: the global mod.rules of existing mods differ from "
                    "the rules expected after this Collection import: " + ", ".join(changed_global_rule_owners[:12])
                )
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
        actual_membership_rules = actual.get("rules") if isinstance(actual.get("rules"), list) else []
        if not actual or len(actual_membership_rules) != len(new_rules) or enabled is not False:
            raise CollectionTransferError("Vortex read-back verification failed; Collection data or disabled initial state was not verified after the write.")
        verify_downloads = _mapping(_mapping(_mapping(verified.get("persistent")).get("downloads")).get("files"))
        if (str(actual.get("archiveId") or "") != collection_archive_id
                or (collection_archive_id and collection_archive_id not in verify_downloads)
                or any(key in verify_downloads for key in replaced_archives)):
            raise CollectionTransferError(
                "Vortex read-back verification failed: the archive of the Collection was not registered correctly.")
        if profile_scoped_rule_storage:
            actual_profile_relationship_feature = _mapping(_mapping(verify_profile).get("features")).get("mmtProfileRelationships")
            if sanitize_collection_value(actual_profile_relationship_feature) != expected_profile_relationship_feature:
                raise CollectionTransferError(
                    "Vortex read-back verification failed: profile-scoped MMT relationship data was not preserved exactly."
                )
            if (not native_collection_rules_for_record
                    and _mapping(_mapping(actual.get("attributes")).get("collection")).get("modRules")):
                raise CollectionTransferError(
                    "Vortex read-back verification failed: global-scope native Collection modRules were unexpectedly written."
                )
        if is_wabbajack_native_collection:
            actual_rule_fingerprints: dict[str, str] = {}
            duplicate_actual_keys: list[str] = []
            for actual_rule in actual_membership_rules:
                actual_reference = _mapping(_mapping(actual_rule).get("reference"))
                actual_key = str(actual_reference.get("id") or actual_reference.get("idHint") or "").strip()
                if not actual_key:
                    continue
                if actual_key in actual_rule_fingerprints:
                    duplicate_actual_keys.append(actual_key)
                    continue
                actual_rule_fingerprints[actual_key] = json.dumps(
                    sanitize_collection_value(actual_rule), ensure_ascii=False,
                    sort_keys=True, separators=(",", ":"),
                )
            expected_fingerprints = expected_wabbajack_membership_rule_fingerprints or {}
            missing_keys = sorted(set(expected_fingerprints) - set(actual_rule_fingerprints))
            unexpected_keys = sorted(set(actual_rule_fingerprints) - set(expected_fingerprints))
            mismatched_keys = sorted(
                key for key in set(expected_fingerprints).intersection(actual_rule_fingerprints)
                if expected_fingerprints[key] != actual_rule_fingerprints[key]
            )
            if (
                expected_wabbajack_member_count is None
                or len(actual_membership_rules) != expected_wabbajack_member_count
                or expected_wabbajack_membership_row_keys is None
                or len(actual_rule_fingerprints) != expected_wabbajack_member_count
                or duplicate_actual_keys
                or missing_keys or unexpected_keys or mismatched_keys
            ):
                raise CollectionTransferError(
                    "Vortex read-back verification failed: Wabbajack membership identities/rules were missing, duplicated, overwritten, or changed. "
                    f"Expected {expected_wabbajack_member_count} exact member rules; read back {len(actual_rule_fingerprints)} unique rules. "
                    f"Missing={missing_keys[:5]} unexpected={unexpected_keys[:5]} changed={mismatched_keys[:5]} duplicates={duplicate_actual_keys[:5]}"
                )
        if native_collection_rules_for_record:
            actual_collection_rules = _mapping(_mapping(actual.get("attributes")).get("collection")).get("modRules")
            actual_collection_rules = actual_collection_rules if isinstance(actual_collection_rules, list) else []
            expected_native_rule_fingerprints = [
                json.dumps(sanitize_collection_value(item), ensure_ascii=False,
                           sort_keys=True, separators=(",", ":"))
                for item in native_collection_rules_for_record
            ]
            actual_native_rule_fingerprints = [
                json.dumps(sanitize_collection_value(item), ensure_ascii=False,
                           sort_keys=True, separators=(",", ":"))
                for item in actual_collection_rules
            ]
            if Counter(actual_native_rule_fingerprints) != Counter(expected_native_rule_fingerprints):
                raise CollectionTransferError(
                    "Vortex read-back verification failed: collection-level native modRules were missing, duplicated, or changed. "
                    f"Expected {len(expected_native_rule_fingerprints)} exact rules; read back {len(actual_native_rule_fingerprints)}."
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
            if collection_archive is not None:
                remove_archives(download_folder, [collection_archive.name], logger)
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
    remove_archives(download_folder, list(replaced_archives.values()), logger)
    if collection_archive_id and downloadable_members:
        logger.info(
            "Vortex can download %d missing Collection member(s): Vortex > Collections > %s > Resume", downloadable_members, name,
            extra=user_note("vortex_collection_download_notice", count=downloadable_members))
    if preserved_staging_container is not None:
        try:
            shutil.rmtree(preserved_staging_container)
            logger.info("Removed preserved old Collection staging data after verified overwrite: %s", preserved_staging_container)
        except OSError:
            logger.info(
                "New Collection is verified, but old Collection staging data could not be cleaned up: %s",
                preserved_staging_container,
                extra=user_note("user_note_old_folder", [preserved_staging_container.name]),
            )
    if rollback_temp_dir is not None:
        shutil.rmtree(rollback_temp_dir, ignore_errors=True)
    from .vortex_staging_marker import mark_staging_folder
    mark_staging_folder(verified, verify_mods, staging_root, target_game, logger)
    report_progress(1, 1, "Vortex Collection verified", "complete")
    effective_order_rule_seen = (
        order_rule_total if profile_scoped_rule_storage else native_order_rule_seen
    )
    if profile_rule_enforcement.get("profileOrderEnforcementNotice"):
        logger.info("%s", profile_rule_enforcement["profileOrderEnforcementNotice"], extra=user_note("user_note_rules_global"))
    if members_without_data:
        logger.info(
            "Collection members without installed files, archive file or download information: %d", len(members_without_data),
            extra={**user_note("user_note_collection_data_missing", members_without_data), **mod_issue_group_extra(
                "Collection mods without usable data", members_without_data,
                issue="Neither installed mod files, an archive file nor download information (website or Nexus file ID) is available.",
                details="Install these mods yourself and import the Collection again.")})
    if profile_rule_enforcement.get("profileOrderEnforcementWarning"):
        logger.warning("%s", profile_rule_enforcement["profileOrderEnforcementWarning"])
    logger.info("Vortex Collection created and verified: id=%s membership_rules=%d native_mod_rules=%d before_after_seen=%d before_after_applied=%d before_after_already_present=%d before_after_cycle_skipped=%d before_after_unresolved=%d profile=%s database_rows=%d",
                new_collection_id, len(new_rules), sum(len(items) for items in native_mod_rule_expected.values()),
                effective_order_rule_seen, native_order_rule_applied, native_order_rule_already_present,
                native_order_rule_cycle_skipped,
                sum(1 for item in native_mod_rule_unresolved if "before" in item.casefold() or "after" in item.casefold()),
                profile_id, row_count)
    required_count = sum(1 for item in new_rules if _collection_dependency_kind(item) == "requires")
    recommended_count = sum(1 for item in new_rules if _collection_dependency_kind(item) == "recommends")
    return {"collectionId": new_collection_id, "collectionName": name,
            "overwrittenCollectionId": existing_collection_id, "overwritten": bool(existing_collection_id),
            "rules": len(new_rules),
            "requiredRules": required_count, "recommendedRules": recommended_count,
            "nativeCollectionMembersWritten": len(native_collection_document.get("mods", [])),
            "nativeCollectionMemberSource": "wabbajack-archive-map" if is_wabbajack_native_collection else "profile-membership",
            "expectedNativeCollectionMembers": expected_wabbajack_native_member_count,
            "wabbajackMembershipRowsVerified": expected_wabbajack_member_count if is_wabbajack_native_collection else None,
            "wabbajackOrderMapping": deepcopy(wabbajack_order_mapping_for_import) if is_wabbajack_native_collection else None,
            "wabbajackStagingVariant2": deepcopy(wabbajack_staging_scan_diagnostics) if is_wabbajack_native_collection else None,
            "profileMembersInSource": len(selected_entries),
            "matchedDownloads": sum(1 for archive_id, _download, _record in target_by_mod_ref.values() if archive_id),
            "vortexDownloadableMembers": downloadable_members if collection_archive_id else 0,
            "linkedInstalledMods": len(target_installed_mod_key_by_ref),
            "bundledMembers": len(bundle_folder_names_by_ref),
            "portableOnlyMembers": sum(1 for ref, (archive_id, _download, _record) in target_by_mod_ref.items()
                                        if not archive_id and ref not in target_installed_mod_key_by_ref
                                        and ref not in bundle_folder_names_by_ref),
            "modMatchingRows": deepcopy(matching_context.rows),
            "modMatchingResolved": sum(1 for item in matching_diagnostics if item.get("resolved")),
            "modMatchingDiagnostics": deepcopy(matching_diagnostics),
            "fomodVersionMatching": deepcopy(fomod_matching_stats),
            "nativeModRulesApplied": sum(len(items) for items in native_mod_rule_expected.values()),
            "nativeModRulesPreserved": len(native_collection_rules_for_record),
            "profileScopedRulesStored": len(profile_scoped_relationships) if profile_scoped_rule_storage else 0,
            "profileScopedOrderRulesStored": profile_scoped_order_rule_count if profile_scoped_rule_storage else 0,
            "profileScopedRuleStorage": bool(profile_scoped_rule_storage),
            "orderRuleStorageMode": (
                "profile_scoped" if profile_scoped_rule_storage and not global_order_storage else "global_native"
            ),
            "globalOrderRules": deepcopy(global_order_result),
            "nativeCollectionModRulesWritten": len(native_collection_rules_for_record),
            "profileOrderEnforcementStatus": profile_rule_enforcement["profileOrderEnforcementStatus"],
            "nativeProfileSorterSupported": profile_rule_enforcement["nativeProfileSorterSupported"],
            "nativeProfileSorterEnforced": profile_rule_enforcement["nativeProfileSorterEnforced"],
            "profileOrderEnforcementWarning": profile_rule_enforcement["profileOrderEnforcementWarning"],
            "profileOrderEnforcementNotice": profile_rule_enforcement.get("profileOrderEnforcementNotice") or None,
            "profileOrderEnforcementUpstreamIssue": profile_rule_enforcement["profileOrderEnforcementUpstreamIssue"],
            "globalModRulesModified": len(native_mod_rule_updates),
            "nativeModRulesUnresolved": native_mod_rule_unresolved,
            "nativeModRulesExternalEndpointSkipped": len(native_mod_rule_external),
            "nativeModRulesExternalEndpointDetails": native_mod_rule_external,
            "nativeModRulesDeferred": native_mod_rule_deferred,
            "loadOrderRulesDeferredUntilInstall": sum(
                1 for item in native_mod_rule_deferred
                if any(kind in item.casefold() for kind in ("before", "after", "load_before", "load_after", "loadbefore", "loadafter"))
            ),
            "loadOrderRulesPreservedInCollection": preserved_collection_order_rules,
            "loadOrderRulesSeen": effective_order_rule_seen,
            "loadOrderRulesDeferredToProfile": profile_scoped_order_rule_count if profile_scoped_rule_storage else 0,
            "loadOrderRulesApplied": native_order_rule_applied,
            "loadOrderRulesAlreadyPresent": native_order_rule_already_present,
            "loadOrderRulesReplaced": native_order_rule_removed,
            "loadOrderRulesCycleSkipped": native_order_rule_cycle_skipped,
            "loadOrderRulesUnresolved": sum(1 for item in native_mod_rule_unresolved if "before" in item.casefold() or "after" in item.casefold()),
            "profileId": profile_id,
            "targetProfileName": target_profile_name,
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
                                    fomod_version_matching: bool = True,
    order_rule_storage: str | None = None,
                                    archive_file_installer: bool = False,
                                    fomod_archive_file_installer_mode: bool = True,
                                    source_download_directory: str | Path | None = None,
                                    preserve_native_fomod_refs: list[str] | set[str] | None = None,
                                    post_install_matching_scope_by_ref: dict[str, list[str] | set[str]] | None = None,
                                    target_choices: dict[str, str | None] | None = None,
                                    overwrite_existing_profile: bool = False,
                                    planning_only: bool = False,
                                    db_factory: Callable[..., Any] | None = None,
                                    progress_callback: Callable[[int, int, str, str], None] | None = None,
                                    cancel_check: Callable[[], None] | None = None,
                                    temporary_parent: str | Path | None = None,
                                    download_folders: list[str | Path] | tuple[str | Path, ...] = ()) -> dict[str, Any]:
    """Create a native Vortex profile from the current Profile Data JSON format.

    When the optional sidecar is selected, its installed mod folders are safely
    extracted into a temporary MO2-compatible source root and consumed by the
    same verified LevelDB profile writer used by the main profile migration.
    When archive installation is selected, the writer stages its native Vortex
    queue and returns a pending result for the GUI to monitor before it performs
    a fresh post-install matching and metadata pass.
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
        extracted: dict[str, Any] | None = None
        if include_mod_files:
            selected_sidecar = Path(sidecar_path).expanduser() if sidecar_path else collection_mod_archive_for_bundle(bundle)
            from .bundle import read_bundle_contents
            from .vortex_direct import plan_collection_vortex_mod_file_refs
            collection_manifest, _bundle_extras = read_bundle_contents(bundle)
            collection_members, _collection_records = _extract_profile_members(collection_manifest, selection)
            needed_mod_refs = plan_collection_vortex_mod_file_refs(
                collection_manifest, collection_members, root, game_id, logger,
                matching_rows=matching_rows, db_factory=db_factory, selection=selection,
                fomod_version_matching=fomod_version_matching, target_choices=target_choices,
            )
            extracted = extract_collection_mod_files_archive(
                bundle, selected_sidecar, source_instance, logger,
                progress_callback=progress_callback, cancel_check=cancel_check,
                include_mod_refs=needed_mod_refs, download_folders=download_folders,
            )
        # The extraction needs an empty folder, so these are created after it.
        for folder in ("mods", "profiles"):
            (source_instance / folder).mkdir(parents=True, exist_ok=True)
        from .vortex_database import migrate_mo2_profile_to_vortex_direct_db
        result = migrate_mo2_profile_to_vortex_direct_db(
            bundle, source_instance, root, name, game_id, logger,
            bundle_data=bundle_with_mod_folders(bundle, extracted) if extracted else None,
            include_mod_files=include_mod_files,
            move_source_files=extracted is not None,
            db_factory=db_factory,
            progress_callback=progress_callback,
            selection=selection,
            matching_rows=matching_rows,
            fomod_version_matching=fomod_version_matching,
        order_rule_storage=order_rule_storage,
            archive_file_installer=archive_file_installer,
            fomod_archive_file_installer_mode=(
                bool(fomod_archive_file_installer_mode)
                and bool((selection or {}).get("fomod", True))
            ),
            source_download_directory=source_download_directory,
            preserve_native_fomod_refs=preserve_native_fomod_refs,
            post_install_matching_scope_by_ref=post_install_matching_scope_by_ref,
            target_choices=target_choices,
            overwrite_existing_profile=overwrite_existing_profile,
            planning_only=planning_only,
            required_managers=("Vortex",),
            cancel_check=cancel_check,
        )
    # Do not mask the pending queue operation: the Collection worker must
    # install the archives and complete the post-install metadata pass.
    if result.get("operation") != "vortex_archive_installation_pending":
        result["operation"] = "collection_bundle_to_vortex_profile"
    else:
        result["collectionOperation"] = "collection_bundle_to_vortex_profile"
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

