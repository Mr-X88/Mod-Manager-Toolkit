"""Read public Nexus mod-page requirements through the GraphQL v2 API.

This optional source is intentionally gated by the caller. It is independent of
the local Vortex state access method: the same query can enrich exports read
from either a JSON snapshot or Direct LevelDB. Most Nexus GraphQL v2 fields are
available without authentication; this module does not consume the separate
Nexus REST API key used for file-level requirement lookups.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import logging
from typing import Any, Callable, Iterable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .version import APP_VERSION

_GRAPHQL_URL = "https://api.nexusmods.com/v2/graphql"
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_TIMEOUT_SECONDS = 10.0
_BATCH_SIZE = 8
_PRIMARY_FILE_BATCH_SIZE = 8
_PAGE_SIZE = 100
_MAX_REQUIREMENTS_PER_MOD = 2000
_USER_AGENT = f"Mod-Manager-Toolkit/{APP_VERSION}"

def _build_mod_batch_query(game_domain: str, mod_ids: Iterable[str], requirement_offset: int) -> str:
    # Use Nexus' documented bulk legacy-ID lookup. Unlike Query.mod (Mod!),
    # this returns a ModPage, so one removed/unavailable ID does not null the
    # entire multi-mod request.
    selected_ids = list(mod_ids)
    ids = ", ".join(
        f'{{ gameDomain: "{game_domain}", modId: {int(mod_id)} }}'
        for mod_id in selected_ids
    )
    return (
        "query MvtbModRequirements { legacyModsByDomain("
        f"ids: [{ids}], offset: 0, count: {max(1, len(selected_ids))}"
        ") { nodes { id gameId modId name version legacyModRequirementsEnabled "
        "modRequirements(skipDisabledRequirements: true) { "
        f"nexusRequirements(offset: {int(requirement_offset)}, count: {_PAGE_SIZE}) {{ "
        "nodes { id gameId modId modName externalRequirement notes url } "
        "nodesCount totalCount } "
        "dlcRequirements { notes gameExpansion { id gameId name } } "
        "} } nodesCount totalCount } }"
    )



def _build_primary_files_query(items: list[tuple[str, str]]) -> str:
    """Build one public GraphQL request for complete mod-file identity metadata.

    ``fileId`` remains the strongest file identity.  ``name`` is the second
    identity, Nexus mod ID third, and ``modUid`` is requested and retained as
    the fourth/final fallback; the other
    fields provide grounded evidence for distinguishing main files from
    optional add-ons without guessing.
    """
    fields: list[str] = []
    for index, (mod_id, game_id) in enumerate(items):
        fields.append(
            f"files_{index}: modFiles(modId: {int(mod_id)}, gameId: {int(game_id)}) "
            "{ fileId modUid uid name primary version date category categoryId }"
        )
    return "query MvtbModFileIdentity { " + " ".join(fields) + " }"


def _is_primary_file(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    return str(value or "").strip().casefold() in {"1", "true", "yes"}


def _fetch_primary_file_ids(
    state: dict[str, dict[str, Any]], mod_ids: Iterable[str],
    *, opener: Callable[..., Any] | None = None,
    logger: logging.Logger | None = None,
) -> None:
    """Attach complete Nexus file identity metadata for selected mod pages.

    Legacy mod-page requirements identify a game + mod page, not an exact
    download. Fetching every candidate file's ``fileId``, ``name`` and
    ``modUid`` lets the resolver apply the requested order: file ID, exact
    name, Nexus mod ID, then ``modUid``. ``primary`` and ``category`` are
    retained as additional explicit Nexus
    evidence; they are never inferred from archive names.
    """
    requested = {str(value).strip() for value in mod_ids if _safe_id(value)}
    pairs: list[tuple[str, str]] = []
    for mod_id in sorted(requested, key=int):
        item = state.get(mod_id)
        game_id = _safe_id(item.get("gameId")) if isinstance(item, dict) else None
        if game_id:
            pairs.append((mod_id, game_id))
        elif isinstance(item, dict):
            item["primaryFileLookupStatus"] = "game_id_unavailable"
            item["primaryFileIds"] = []

    def process_batch(batch: list[tuple[str, str]]) -> None:
        if not batch:
            return
        query = _build_primary_files_query(batch)
        try:
            response = _post_graphql(query, opener=opener)
            data = response.get("data") if isinstance(response.get("data"), dict) else {}
            errors = response.get("errors") if isinstance(response.get("errors"), list) else []
            error_codes = {
                str(error.get("extensions", {}).get("code") or "").strip().upper()
                for error in errors if isinstance(error, dict)
                and isinstance(error.get("extensions"), dict)
            }
            if "QUERY_TOO_COMPLEX" in error_codes and len(batch) > 1:
                midpoint = len(batch) // 2
                process_batch(batch[:midpoint])
                process_batch(batch[midpoint:])
                return
            error_messages = [
                str(error.get("message") or "Nexus GraphQL primary-file lookup failed")[:500]
                for error in errors if isinstance(error, dict)
            ]
            for index, (mod_id, _game_id) in enumerate(batch):
                item = state.get(mod_id)
                if not isinstance(item, dict):
                    continue
                nodes = data.get(f"files_{index}")
                if isinstance(nodes, list):
                    normalized_files: list[dict[str, Any]] = []
                    for node in nodes:
                        if not isinstance(node, dict):
                            continue
                        file_id = _safe_id(node.get("fileId"))
                        if not file_id:
                            continue
                        file_record: dict[str, Any] = {"fileId": file_id}
                        for key in ("modUid", "uid", "name", "version", "date", "category", "categoryId", "primary"):
                            value = node.get(key)
                            if value is not None and str(value).strip() != "":
                                file_record[key] = value
                        normalized_files.append(file_record)

                    primary_ids = sorted({
                        file_id for file in normalized_files
                        if _is_primary_file(file.get("primary"))
                        and (file_id := _safe_id(file.get("fileId")))
                    }, key=int)
                    mod_uids = sorted({
                        str(file.get("modUid")).strip() for file in normalized_files
                        if file.get("modUid") is not None and str(file.get("modUid")).strip()
                    })
                    item["nexusModFiles"] = normalized_files
                    item["primaryFileIds"] = primary_ids
                    item["primaryFileLookupStatus"] = "fetched"
                    item["fileMetadataLookupStatus"] = "fetched"
                    if len(mod_uids) == 1:
                        item["modUid"] = mod_uids[0]
                    elif len(mod_uids) > 1:
                        # Preserve the conflicting values instead of choosing one.
                        item["modUidCandidates"] = mod_uids
                        item["modUidLookupStatus"] = "ambiguous"
                    else:
                        item["modUidLookupStatus"] = "not_returned"
                    if error_messages:
                        item["primaryFileLookupWarnings"] = list(dict.fromkeys(error_messages))
                else:
                    item["nexusModFiles"] = []
                    item["primaryFileIds"] = []
                    item["primaryFileLookupStatus"] = "lookup_failed" if error_messages else "not_returned"
                    item["fileMetadataLookupStatus"] = item["primaryFileLookupStatus"]
                    if error_messages:
                        item["primaryFileLookupWarnings"] = list(dict.fromkeys(error_messages))
        except (HTTPError, URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
            message = f"{type(exc).__name__}: {exc}"
            if len(batch) > 1 and "QUERY_TOO_COMPLEX" in message.upper():
                midpoint = len(batch) // 2
                process_batch(batch[:midpoint])
                process_batch(batch[midpoint:])
                return
            for mod_id, _game_id in batch:
                item = state.get(mod_id)
                if isinstance(item, dict):
                    item["nexusModFiles"] = []
                    item["primaryFileIds"] = []
                    item["primaryFileLookupStatus"] = "lookup_failed"
                    item["fileMetadataLookupStatus"] = "lookup_failed"
                    item["modUidLookupStatus"] = "lookup_failed"
                    item["primaryFileLookupWarnings"] = [message[:500]]

    for start in range(0, len(pairs), _PRIMARY_FILE_BATCH_SIZE):
        process_batch(pairs[start:start + _PRIMARY_FILE_BATCH_SIZE])
    if logger:
        for mod_id, _game_id in pairs:
            item = state.get(mod_id, {})
            status = item.get("primaryFileLookupStatus")
            if status not in {"fetched"}:
                logger.info(
                    "Nexus mod-file identity metadata lookup %s for game_id=%s mod_id=%s: %s",
                    status or "unknown", item.get("gameId"), mod_id,
                    "; ".join(item.get("primaryFileLookupWarnings", [])[:2]),
                )
            else:
                logger.info(
                    "Nexus mod-file identity metadata fetched for game_id=%s mod_id=%s files=%d mod_uid=%s primary_file_ids=%s",
                    item.get("gameId"), mod_id, len(item.get("nexusModFiles", [])),
                    item.get("modUid") or "-", item.get("primaryFileIds", []),
                )

def _post_graphql(query: str, *, opener: Callable[..., Any] | None = None,
                  timeout: float = _TIMEOUT_SECONDS) -> dict[str, Any]:
    body = json.dumps({"query": query}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = Request(
        _GRAPHQL_URL,
        data=body,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": _USER_AGENT,
            "Application-Name": "Mod-Manager-Toolkit",
            "Application-Version": APP_VERSION,
        },
        method="POST",
    )
    open_url = opener or urlopen
    with open_url(request, timeout=timeout) as response:
        raw = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ValueError("Nexus GraphQL response exceeded the 2 MiB safety limit")
    parsed = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(parsed, dict):
        raise ValueError("Nexus GraphQL returned an unexpected response")
    return parsed


def _safe_id(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text.isdigit() or len(text) > 20 or int(text) <= 0:
        return None
    return text


def fetch_nexus_mod_page_requirements(
    game_domain: str,
    nexus_mod_ids: Iterable[Any],
    logger: logging.Logger | None = None,
    *,
    opener: Callable[..., Any] | None = None,
    primary_file_lookup_mod_ids: Iterable[Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Fetch Nexus Mod-page requirements for unique mods in batches.

    GraphQL v2 public bulk mod lookups do not require the REST API key. Each
    Nexus requirement node is retained as a separate requirement; DLC records
    are retained separately. This function does not imply that every returned
    requirement is installed or eligible for MO2 sorting.
    """
    domain = str(game_domain or "").strip().casefold()
    if not domain or not all(ch.isalnum() or ch in "-_." for ch in domain):
        return {}
    mod_ids = sorted({clean for value in nexus_mod_ids if (clean := _safe_id(value))}, key=int)
    if not mod_ids:
        return {}

    results: dict[str, dict[str, Any]] = {}
    state: dict[str, dict[str, Any]] = {
        mod_id: {
            "status": "pending", "source": "Nexus GraphQL API v2",
            "gameDomain": domain, "nexusModId": mod_id,
            "mod": None, "modUid": None, "nexusModFiles": [],
            "primaryFileIds": [], "primaryFileLookupStatus": "not_requested",
            "fileMetadataLookupStatus": "not_requested",
            "nexusRequirements": [], "dlcRequirements": [],
            "pagination": {"totalCount": None, "fetchedCount": 0},
            "errors": [],
        }
        for mod_id in mod_ids
    }

    def consume_mod_value(mod_id: str, value: Any, offset: int) -> bool:
        """Store one valid Mod result and schedule another page when needed."""
        if not isinstance(value, dict):
            return False
        requirements = value.get("modRequirements") if isinstance(value.get("modRequirements"), dict) else {}
        page = requirements.get("nexusRequirements") if isinstance(requirements.get("nexusRequirements"), dict) else {}
        legacy_requirements_enabled = value.get("legacyModRequirementsEnabled")
        # A mod migrated to file-to-file dependencies must not revive
        # disabled legacy mod-page requirements, even if an API response
        # unexpectedly includes stale nodes.
        use_legacy_page_requirements = legacy_requirements_enabled is not False
        nodes = page.get("nodes") if isinstance(page.get("nodes"), list) else []
        if not use_legacy_page_requirements:
            nodes = []
        for node in nodes:
            if isinstance(node, dict):
                state[mod_id]["nexusRequirements"].append({
                    key: node.get(key) for key in (
                        "id", "gameId", "modId", "modName", "externalRequirement", "notes", "url"
                    ) if node.get(key) is not None
                })
        if offset == 0:
            state[mod_id]["mod"] = {
                key: value.get(key) for key in (
                    "id", "modId", "name", "version", "legacyModRequirementsEnabled"
                ) if value.get(key) is not None
            }
            dlc = requirements.get("dlcRequirements")
            if use_legacy_page_requirements and isinstance(dlc, list):
                state[mod_id]["dlcRequirements"] = [
                    item for item in dlc if isinstance(item, dict)
                ]
            total = page.get("totalCount")
            if not use_legacy_page_requirements:
                total_count = 0
                state[mod_id]["requirementsMode"] = "file_to_file"
            else:
                try:
                    total_count = max(0, int(total))
                except (TypeError, ValueError):
                    total_count = len(state[mod_id]["nexusRequirements"])
                state[mod_id]["requirementsMode"] = "legacy_mod_page"
            state[mod_id]["pagination"]["totalCount"] = total_count
        else:
            total_count = state[mod_id]["pagination"].get("totalCount") or 0

        fetched_count = len(state[mod_id]["nexusRequirements"])
        state[mod_id]["pagination"]["fetchedCount"] = fetched_count
        next_offset = offset + len(nodes)
        if (next_offset < total_count and fetched_count < _MAX_REQUIREMENTS_PER_MOD
                and nodes):
            pending[mod_id] = next_offset
        else:
            pending.pop(mod_id, None)
            if fetched_count < total_count:
                state[mod_id]["status"] = "partial"
            else:
                state[mod_id]["status"] = "partial" if state[mod_id]["errors"] else "fetched"
        return True

    pending: dict[str, int] = {mod_id: 0 for mod_id in mod_ids}

    def process_batch(batch_ids: list[str], offset: int) -> None:
        """Fetch one batch and recursively split it when Nexus rejects complexity.

        Nexus currently enforces a query-complexity ceiling. The nested
        requirement page can make a seemingly modest list of mod IDs too
        expensive, so a complexity rejection must not mark every ID as failed.
        Split the batch in half until it fits (or a single ID itself fails).
        """
        try:
            response = _post_graphql(
                _build_mod_batch_query(domain, batch_ids, offset), opener=opener,
            )
            data = response.get("data") if isinstance(response.get("data"), dict) else {}
            errors = response.get("errors") if isinstance(response.get("errors"), list) else []
            page = data.get("legacyModsByDomain") if isinstance(data.get("legacyModsByDomain"), dict) else {}
            nodes = page.get("nodes") if isinstance(page.get("nodes"), list) else []
            returned: dict[str, dict[str, Any]] = {}
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                returned_id = _safe_id(node.get("modId"))
                if returned_id in state and returned_id not in returned:
                    returned[returned_id] = node

            page_errors: list[str] = []
            error_codes: set[str] = set()
            for error in errors:
                if not isinstance(error, dict):
                    continue
                message = str(error.get("message") or "GraphQL legacyModsByDomain field error").strip()
                path = error.get("path") if isinstance(error.get("path"), list) else []
                if path:
                    message = f"{message} (path: {'/'.join(str(part) for part in path[:6])})"
                extensions = error.get("extensions")
                if isinstance(extensions, dict) and extensions.get("code"):
                    code = str(extensions["code"]).strip().upper()
                    error_codes.add(code)
                    message += f" [code: {code[:80]}]"
                if message and message not in page_errors:
                    page_errors.append(message[:500])

            if "QUERY_TOO_COMPLEX" in error_codes and len(batch_ids) > 1:
                midpoint = len(batch_ids) // 2
                first_half, second_half = batch_ids[:midpoint], batch_ids[midpoint:]
                if logger:
                    logger.info(
                        "Nexus GraphQL query exceeded complexity limit; retrying smaller batches "
                        "for game=%s offset=%s mods=%s split=%s+%s",
                        domain, offset, len(batch_ids), len(first_half), len(second_half),
                    )
                process_batch(first_half, offset)
                process_batch(second_half, offset)
                return

            for mod_id in batch_ids:
                value = returned.get(mod_id)
                if not isinstance(value, dict):
                    if page_errors:
                        state[mod_id]["status"] = "lookup_failed"
                        state[mod_id]["errors"].extend(page_errors)
                    else:
                        # A bulk lookup can legitimately omit deleted, hidden,
                        # or game-mismatched IDs. This is not an empty requirement
                        # list and is not treated as a GraphQL/API error.
                        state[mod_id]["status"] = "not_found"
                    pending.pop(mod_id, None)
                    continue
                if value.get("gameId") is not None:
                    state[mod_id]["gameId"] = str(value.get("gameId"))
                if page_errors:
                    state[mod_id]["errors"].extend(page_errors)
                consume_mod_value(mod_id, value, offset)
        except (HTTPError, URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
            message = f"{type(exc).__name__}: {exc}"
            for mod_id in batch_ids:
                state[mod_id]["status"] = "partial" if state[mod_id]["nexusRequirements"] else "lookup_failed"
                state[mod_id]["errors"].append(message)
                pending.pop(mod_id, None)

    while pending:
        # A batch uses the same nested requirement offset for each requested
        # mod. Keep the initial request comfortably below the currently
        # documented Nexus GraphQL complexity ceiling; the adaptive split in
        # process_batch also handles unusually expensive responses safely.
        offset = min(pending.values())
        batch_ids = [mod_id for mod_id, requested_offset in pending.items()
                     if requested_offset == offset][:_BATCH_SIZE]
        process_batch(batch_ids, offset)

    if primary_file_lookup_mod_ids:
        _fetch_primary_file_ids(
            state, primary_file_lookup_mod_ids, opener=opener, logger=logger,
        )

    # Enrich each legacy requirement with the required page's extra identity
    # fields when that page is also represented in the active profile lookup.
    # Nexus' ModRequirement type itself exposes modId/modName, not modUid or a
    # fileId, so these values must come from the required ModFile records.
    for owner in state.values():
        for requirement in owner.get("nexusRequirements", []):
            if not isinstance(requirement, dict):
                continue
            required_id = _safe_id(requirement.get("modId"))
            target_page = state.get(required_id or "")
            if not isinstance(target_page, dict):
                continue
            if target_page.get("modUid"):
                requirement["modUid"] = target_page["modUid"]
            target_mod = target_page.get("mod") if isinstance(target_page.get("mod"), dict) else {}
            target_name = str(target_mod.get("name") or requirement.get("modName") or "").strip()
            if target_name:
                requirement["name"] = target_name
            if target_page.get("fileMetadataLookupStatus") == "fetched":
                requirement["fileMetadataStatus"] = "fetched"

    for mod_id, item in state.items():
        if item.get("status") == "pending":
            item["status"] = "fetched"
        if item.get("errors"):
            item["errors"] = list(dict.fromkeys(item["errors"]))
            if logger and item["status"] in {"partial", "lookup_failed"}:
                logger.warning(
                    "Nexus mod-page requirements lookup %s for game=%s mod_id=%s: %s",
                    item["status"], domain, mod_id, "; ".join(item["errors"][:3]),
                )
        else:
            item.pop("errors", None)
        item["semantics"] = {
            "nexusRequirements": "each node is an independent required mod (AND)",
            "dlcRequirements": "each DLC record is an independent required expansion (AND)",
            "fileToFileMigration": "legacy mod-page requirements are excluded when Nexus has disabled them for this mod",
        }
        results[mod_id] = item
    return results
