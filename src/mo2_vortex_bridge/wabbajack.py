"""Wabbajack gallery, original-list download and official CLI adapter.

The Toolkit can read the metadata-only ModList description embedded in a
Wabbajack archive and export it as Profile Data JSON without installing mods.
The full import downloads/validates the original list; wabbajack_installer then
installs it into an isolated temporary MO2 tree. The official Wabbajack CLI is
only used for lists with steps that MMT cannot do itself.
"""
from __future__ import annotations

import locale
import base64
import gzip
import io
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import struct
import subprocess
import threading
import time
import zipfile
from typing import Any, Callable, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse, urlsplit, urlunsplit
from urllib.request import Request, urlopen

REPOSITORIES_URL = "https://raw.githubusercontent.com/wabbajack-tools/mod-lists/master/repositories.json"
FEATURED_LISTS_URL = "https://raw.githubusercontent.com/wabbajack-tools/mod-lists/master/featured_lists.json"
from .version import APP_VERSION

_USER_AGENT = f"ModManagerToolkit/{APP_VERSION} (Wabbajack gallery adapter)"
_MAX_JSON_BYTES = 64 * 1024 * 1024
_MAX_EMBEDDED_MODLIST_BYTES = 32 * 1024 * 1024
_GALLERY_CACHE_SCHEMA_VERSION = 2
ALLOWED_TAGS_URL = "https://raw.githubusercontent.com/wabbajack-tools/mod-lists/master/allowed_tags.json"
TAG_MAPPINGS_URL = "https://raw.githubusercontent.com/wabbajack-tools/mod-lists/master/tag_mappings.json"
DISABLED_LISTS_URL = "https://raw.githubusercontent.com/wabbajack-tools/mod-lists/master/disabled_mod_lists.json"
UNLISTED_LISTS_URL = "https://raw.githubusercontent.com/wabbajack-tools/mod-lists/master/unlisted_modlists.json"
UTILITY_LISTS_URL = "https://raw.githubusercontent.com/wabbajack-tools/mod-lists/master/utility_modlists.json"
CI_LISTS_URL = "https://raw.githubusercontent.com/wabbajack-tools/mod-lists/master/ci_lists.json"
MODLIST_SUMMARY_URL = "https://raw.githubusercontent.com/wabbajack-tools/mod-lists/master/reports/modListSummary.json"
SEARCH_INDEX_URL = "https://raw.githubusercontent.com/wabbajack-tools/mod-lists/master/reports/searchIndex.json"
_U64 = 0xFFFFFFFFFFFFFFFF
_P1 = 11400714785074694791
_P2 = 14029467366897019727
_P3 = 1609587929392839161
_P4 = 9650029242287828579
_P5 = 2870177450012600261


def _rotl(value: int, count: int) -> int:
    return ((value << count) | (value >> (64 - count))) & _U64


def _round(acc: int, value: int) -> int:
    acc = (acc + value * _P2) & _U64
    acc = _rotl(acc, 31)
    return (acc * _P1) & _U64


class XXHash64:
    """Incremental xxHash64 compatible with Wabbajack's seed-zero hasher."""

    def __init__(self, seed: int = 0) -> None:
        seed &= _U64
        self.seed = seed
        self.total_len = 0
        self.buffer = bytearray()
        self.v1 = (seed + _P1 + _P2) & _U64
        self.v2 = (seed + _P2) & _U64
        self.v3 = seed
        self.v4 = (seed - _P1) & _U64

    @staticmethod
    def _read64(data: bytes | bytearray | memoryview, offset: int) -> int:
        return int.from_bytes(data[offset:offset + 8], "little")

    @staticmethod
    def _read32(data: bytes | bytearray | memoryview, offset: int) -> int:
        return int.from_bytes(data[offset:offset + 4], "little")

    def update(self, data: bytes | bytearray | memoryview) -> None:
        if not data:
            return
        chunk = bytes(data)
        self.total_len += len(chunk)
        if self.buffer:
            needed = 32 - len(self.buffer)
            if len(chunk) < needed:
                self.buffer.extend(chunk)
                return
            self.buffer.extend(chunk[:needed])
            self._consume_block(self.buffer)
            self.buffer.clear()
            chunk = chunk[needed:]
        offset = 0
        limit = len(chunk) - (len(chunk) % 32)
        if limit:
            # Inlined rounds: archives of several GB are checked with this.
            v1, v2, v3, v4 = self.v1, self.v2, self.v3, self.v4
            p1, p2, mask = _P1, _P2, _U64
            for a, b, c, d in struct.iter_unpack("<4Q", memoryview(chunk)[:limit]):
                v1 = (v1 + a * p2) & mask
                v1 = (((v1 << 31) | (v1 >> 33)) & mask) * p1 & mask
                v2 = (v2 + b * p2) & mask
                v2 = (((v2 << 31) | (v2 >> 33)) & mask) * p1 & mask
                v3 = (v3 + c * p2) & mask
                v3 = (((v3 << 31) | (v3 >> 33)) & mask) * p1 & mask
                v4 = (v4 + d * p2) & mask
                v4 = (((v4 << 31) | (v4 >> 33)) & mask) * p1 & mask
            self.v1, self.v2, self.v3, self.v4 = v1, v2, v3, v4
            offset = limit
        if offset < len(chunk):
            self.buffer.extend(chunk[offset:])

    def _consume_block(self, block: bytes | bytearray | memoryview) -> None:
        self.v1 = _round(self.v1, self._read64(block, 0))
        self.v2 = _round(self.v2, self._read64(block, 8))
        self.v3 = _round(self.v3, self._read64(block, 16))
        self.v4 = _round(self.v4, self._read64(block, 24))

    def digest_int(self) -> int:
        if self.total_len >= 32:
            value = (_rotl(self.v1, 1) + _rotl(self.v2, 7)
                     + _rotl(self.v3, 12) + _rotl(self.v4, 18)) & _U64
            for lane in (self.v1, self.v2, self.v3, self.v4):
                mixed = _round(0, lane)
                value ^= mixed
                value = (value * _P1 + _P4) & _U64
        else:
            value = (self.seed + _P5) & _U64
        value = (value + self.total_len) & _U64
        data = self.buffer
        offset = 0
        while offset + 8 <= len(data):
            value ^= _round(0, self._read64(data, offset))
            value = (_rotl(value, 27) * _P1 + _P4) & _U64
            offset += 8
        if offset + 4 <= len(data):
            value ^= (self._read32(data, offset) * _P1) & _U64
            value = (_rotl(value, 23) * _P2 + _P3) & _U64
            offset += 4
        while offset < len(data):
            value ^= (data[offset] * _P5) & _U64
            value = (_rotl(value, 11) * _P1) & _U64
            offset += 1
        value ^= value >> 33
        value = (value * _P2) & _U64
        value ^= value >> 29
        value = (value * _P3) & _U64
        value ^= value >> 32
        return value & _U64

    def wabbajack_base64(self) -> str:
        # Wabbajack.Hashing.xxHash64.Hash.ToBase64() serializes the UInt64 as
        # eight little-endian bytes and Base64-encodes those bytes.
        return base64.b64encode(self.digest_int().to_bytes(8, "little")).decode("ascii")


def xxhash64_base64(data: bytes) -> str:
    hasher = XXHash64()
    hasher.update(data)
    return hasher.wabbajack_base64()


def xxhash64_file_base64(path: str | os.PathLike[str], *, chunk_size: int = 4 * 1024 * 1024) -> str:
    """Stream a file through Wabbajack-compatible xxHash64 (seed 0, Base64).

    The archive is never loaded into memory in full; only one bounded chunk is
    held at a time. This is the same hash representation Wabbajack uses for
    archive identities.
    """
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    hasher = XXHash64(0)
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            hasher.update(chunk)
    return hasher.wabbajack_base64()


def _encode_url_for_request(raw_url: str) -> str:
    """Percent-encode URL path/query characters that urllib rejects.

    Wabbajack download URLs can contain the original modlist filename in the
    path.  Filenames commonly contain spaces, apostrophes and non-ASCII
    characters; those are valid filename characters but must be escaped in an
    HTTP request target.  Existing percent escapes and URL delimiters are
    preserved so signed/query URLs continue to work.
    """
    value = str(raw_url or "").strip()
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise ValueError("URL contains a control character")
    parts = urlsplit(value)
    path = quote(parts.path, safe="/%:@!$&()*+,;=-._~")
    query = quote(parts.query, safe="%/?=:&;+,$@!()*-._~")
    fragment = quote(parts.fragment, safe="%/?=:&;+,$@!()*-._~")
    return urlunsplit((parts.scheme, parts.netloc, path, query, fragment))


def _fetch_bytes(url: str, *, timeout: float = 25.0, max_bytes: int = _MAX_JSON_BYTES) -> bytes:
    parsed = urlparse(str(url))
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"Only HTTPS gallery URLs are accepted: {url}")
    request_url = _encode_url_for_request(url)
    request = Request(request_url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json,*/*"})
    with urlopen(request, timeout=timeout) as response:
        final_url = urlparse(response.geturl())
        if final_url.scheme != "https":
            raise ValueError(f"Remote resource redirected away from HTTPS: {response.geturl()}")
        length = response.headers.get("Content-Length")
        if length and int(length) > max_bytes:
            raise ValueError(f"Remote resource exceeds the {max_bytes} byte limit")
        chunks: list[bytes] = []
        total = 0
        while True:
            block = response.read(1024 * 1024)
            if not block:
                break
            total += len(block)
            if total > max_bytes:
                raise ValueError(f"Remote resource exceeds the {max_bytes} byte limit")
            chunks.append(block)
    return b"".join(chunks)


def _strip_json_trailing_commas(text: str) -> str:
    """Remove trailing commas before JSON object/array terminators.

    The upstream Wabbajack catalogue occasionally contains JavaScript-style
    trailing commas even though the files are served as JSON.  This small
    lexical pass only removes commas outside quoted strings and leaves every
    other JSON validation rule to ``json.loads``.
    """
    output: list[str] = []
    in_string = False
    escaped = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            output.append(char)
            index += 1
            continue
        if char == ",":
            lookahead = index + 1
            while lookahead < length and text[lookahead].isspace():
                lookahead += 1
            if lookahead < length and text[lookahead] in "}]":
                index += 1
                continue
        output.append(char)
        index += 1
    return "".join(output)


def _loads_upstream_json(payload: bytes | str) -> Any:
    """Parse strict JSON first, then tolerate only trailing commas."""
    text = payload.decode("utf-8-sig") if isinstance(payload, bytes) else str(payload).lstrip("\ufeff")
    try:
        return json.loads(text)
    except json.JSONDecodeError as strict_error:
        repaired = _strip_json_trailing_commas(text)
        if repaired == text:
            raise
        try:
            return json.loads(repaired)
        except json.JSONDecodeError:
            # Do not silently relax comments, invalid strings, or other syntax.
            raise strict_error from None


def _fetch_json(url: str, *, timeout: float = 25.0) -> Any:
    payload = _fetch_bytes(url, timeout=timeout)
    return _loads_upstream_json(payload)


def _entry_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("modlists", "lists", "items"):
            if isinstance(payload.get(key), list):
                return [item for item in payload[key] if isinstance(item, dict)]
        # Some smaller repositories publish a machineURL->metadata mapping.
        result = []
        for key, value in payload.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("machineURL", key)
                result.append(item)
        return result
    return []


def _catalog_entries(payload: Any) -> list[dict[str, Any]]:
    """Normalize the list-like shapes used by auxiliary public catalogues."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in (
        "modlists", "modLists", "lists", "items", "entries", "reports",
        "results", "disabled", "unlisted", "utility", "ci", "modListSummary",
    ):
        nested = payload.get(key)
        if isinstance(nested, list):
            return [item for item in nested if isinstance(item, dict)]
        if isinstance(nested, dict):
            return _catalog_entries(nested)
    result: list[dict[str, Any]] = []
    for key, value in payload.items():
        if isinstance(value, dict):
            item = dict(value)
            item.setdefault("machineURL", key)
            result.append(item)
    return result


def _catalog_string_list(payload: Any, keys: tuple[str, ...] = ()) -> list[str]:
    if isinstance(payload, list):
        values = payload
    elif isinstance(payload, dict):
        values = _mapping_value(payload, keys) if keys else None
        if values is None:
            values = list(payload.keys())
    else:
        values = []
    return list(dict.fromkeys(
        str(value).strip() for value in values
        if isinstance(value, (str, int)) and str(value).strip()
    )) if isinstance(values, (list, tuple, set)) else []


def _machine_url(item: dict[str, Any]) -> str:
    links = item.get("links") if isinstance(item.get("links"), dict) else {}
    return str(links.get("machineURL") or item.get("machineURL") or item.get("machineUrl") or "").strip()


def _normalize_identity(value: Any) -> str:
    # Keep repository separators to avoid collisions such as ``foo/bar`` vs
    # ``foobar``. Only normalize slash direction, repeated separators and case.
    text = str(value or "").strip().replace("\\", "/").casefold()
    text = re.sub(r"/ +", "/", text)
    text = re.sub(r"/{2,}", "/", text)
    return text.strip(" /")


def _item_identity_keys(item: dict[str, Any]) -> tuple[str, ...]:
    links = item.get("links") if isinstance(item.get("links"), dict) else {}
    machine = str(links.get("machineURL") or item.get("machineURL") or item.get("machineUrl") or "").strip()
    namespaced = str(item.get("namespacedName") or "").strip()
    repository = str(item.get("repositoryName") or "").strip()
    ordered: list[str] = []
    if namespaced:
        ordered.append(namespaced)
    if machine and repository:
        ordered.append(machine if "/" in machine else f"{repository}/{machine}")
    if machine:
        ordered.append(machine)
    return tuple(dict.fromkeys(key for value in ordered if (key := _normalize_identity(value))))


def _flatten_index_terms(value: Any, *, limit: int = 400) -> list[str]:
    """Extract bounded text from unknown-but-public search-index shapes."""
    found: list[str] = []
    seen: set[str] = set()

    def visit(node: Any, depth: int) -> None:
        if depth > 7 or len(found) >= limit:
            return
        if isinstance(node, str):
            value = " ".join(node.split())
            if value and value.casefold() not in seen:
                seen.add(value.casefold())
                found.append(value[:500])
        elif isinstance(node, dict):
            for key, child in node.items():
                if isinstance(key, str) and key.casefold() not in {"id", "machineurl", "url", "href"}:
                    visit(key, depth + 1)
                visit(child, depth + 1)
                if len(found) >= limit:
                    break
        elif isinstance(node, (list, tuple, set)):
            for child in node:
                visit(child, depth + 1)
                if len(found) >= limit:
                    break

    visit(value, 0)
    return found


def _build_search_index_map(payload: Any) -> dict[str, list[str]]:
    """Accept both per-list documents and inverted token->list indexes.

    The report index is optional and its representation has changed over time.
    This adapter intentionally extracts terms only when a list identity can be
    associated unambiguously; the gallery's metadata search remains available
    when the upstream index is missing or has an unfamiliar layout.
    """
    result: dict[str, list[str]] = {}

    def add(identity: Any, value: Any) -> None:
        key = _normalize_identity(identity)
        if not key:
            return
        terms = _flatten_index_terms(value)
        if terms:
            current = result.setdefault(key, [])
            seen = {term.casefold() for term in current}
            current.extend(term for term in terms if term.casefold() not in seen)

    if isinstance(payload, list):
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            identity = (entry.get("machineURL") or entry.get("machineUrl") or entry.get("namespacedName")
                        or entry.get("id") or entry.get("key"))
            if identity:
                add(identity, entry)
    elif isinstance(payload, dict):
        for identity, value in payload.items():
            if isinstance(value, dict):
                direct_identity = (value.get("machineURL") or value.get("machineUrl")
                                   or value.get("namespacedName") or value.get("id"))
                if direct_identity:
                    add(direct_identity, value)
                else:
                    add(identity, value)
            elif isinstance(value, (list, tuple)):
                # Inverted indexes often store token -> [machineURL, ...].
                # Store terms under each listed list identity.
                for candidate in value:
                    if isinstance(candidate, str) and ("/" in candidate or candidate.casefold().startswith("wj-")):
                        add(candidate, identity)
                    elif isinstance(candidate, dict):
                        direct_identity = (candidate.get("machineURL") or candidate.get("machineUrl")
                                           or candidate.get("namespacedName") or candidate.get("id"))
                        if direct_identity:
                            add(direct_identity, {"term": identity, **candidate})
    return result


def _lookup_by_identity(index: dict[str, dict[str, Any]], item: dict[str, Any]) -> dict[str, Any] | None:
    # Prefer namespaced identity; the unqualified machineURL is only a fallback.
    for key in _item_identity_keys(item):
        value = index.get(key)
        if value is not None:
            return value
    return None


def _overlay_index(entries: Any) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    if not isinstance(entries, list):
        return result
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        for key in _item_identity_keys(entry):
            result.setdefault(key, entry)
    return result


def _canonicalize_tags(tags: Any, mappings: dict[str, str], allowed: set[str]) -> list[str]:
    canonical: list[str] = []
    seen: set[str] = set()
    for raw in tags if isinstance(tags, list) else []:
        value = str(raw or "").strip()
        if not value:
            continue
        mapped = mappings.get(value.casefold(), value)
        # Keep unknown/legacy tags searchable. `allowed` is retained separately
        # for the filter list and is not used to erase data from old repositories.
        final = str(mapped or value).strip()
        key = final.casefold()
        if key and key not in seen:
            seen.add(key)
            canonical.append(final)
    return canonical


def _normalize_gallery_item(item: dict[str, Any], repository: str, repository_url: str,
                            featured_names: set[str] | None = None) -> dict[str, Any] | None:
    links = item.get("links") if isinstance(item.get("links"), dict) else {}
    download_metadata = item.get("download_metadata") or item.get("downloadMetadata") or {}
    if not isinstance(download_metadata, dict):
        download_metadata = {}
    download_url = str(links.get("download") or item.get("download") or "").strip()
    machine_url = _machine_url(item)
    if not machine_url or urlparse(download_url).scheme != "https":
        return None
    title = str(item.get("title") or item.get("name") or machine_url).strip()
    namespaced_name = machine_url if "/" in machine_url else f"{repository}/{machine_url}"
    featured_set = featured_names or set()
    official = bool(item.get("official")) or repository.casefold() == "wj-featured" or (
        namespaced_name.casefold() in featured_set
    )
    record = dict(item)
    record.update({
        "title": title,
        "author": str(item.get("author") or "Unknown"),
        "game": str(item.get("game") or "unknown"),
        "version": str(item.get("version") or ""),
        "repositoryName": repository,
        "repositoryUrl": repository_url,
        "machineURL": machine_url,
        "namespacedName": namespaced_name,
        "links": dict(links),
        "download_metadata": download_metadata,
        "official": official,
        "tags": list(item.get("tags") or []) if isinstance(item.get("tags"), list) else [],
        "nsfw": bool(item.get("nsfw", False)),
        "utility": bool(item.get("utility_list") or item.get("utilityList")),
        "forceDown": bool(item.get("force_down") or item.get("forceDown")),
    })
    return record


def _auxiliary_gallery_item(item: dict[str, Any], kind: str) -> dict[str, Any] | None:
    links = item.get("links") if isinstance(item.get("links"), dict) else {}
    machine_url = _machine_url(item)
    if not machine_url:
        return None
    download_url = str(links.get("download") or item.get("download") or "").strip()
    if urlparse(download_url).scheme != "https":
        # Retain catalogue-only records for search/status visibility; they are
        # never marked importable without a verified HTTPS download endpoint.
        download_url = ""
    machine_leaf = machine_url.rsplit("/", 1)[-1]
    repository = str(item.get("repositoryName") or "").strip()
    if "/" in machine_url:
        namespace = machine_url
        if not repository:
            repository = machine_url.split("/", 1)[0]
    else:
        prefix = {"disabled": "wj-disabled", "unlisted": "wj-unlisted",
                  "utility": "wj-utility", "ci": "wj-ci"}.get(kind, "wj-catalog")
        namespace = f"{prefix}/{machine_url}"
    copied_links = dict(links)
    if download_url:
        copied_links["download"] = download_url
    record = dict(item)
    record.update({
        "title": str(item.get("title") or item.get("name") or machine_leaf),
        "author": str(item.get("author") or "Unknown"),
        "game": str(item.get("game") or "unknown"),
        "version": str(item.get("version") or ""),
        "repositoryName": repository or kind.title(),
        "machineURL": machine_url,
        "namespacedName": namespace,
        "links": copied_links,
        "download_metadata": item.get("download_metadata") if isinstance(item.get("download_metadata"), dict) else {},
        "tags": list(item.get("tags") or []) if isinstance(item.get("tags"), list) else [],
        "official": bool(item.get("official")),
        "nsfw": bool(item.get("nsfw", False)),
        "utility": kind == "utility" or bool(item.get("utility_list")),
        "forceDown": kind == "disabled" or bool(item.get("force_down")),
        "catalogStatus": kind,
        "catalogOnly": not bool(download_url),
    })
    return record


def _public_report_url(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme or parsed.netloc:
        return raw if parsed.scheme == "https" and parsed.netloc else ""
    relative = raw.replace("\\", "/")
    while relative.startswith("./"):
        relative = relative[2:]
    if relative.startswith("/") or not relative.startswith("reports/") or ".." in relative.split("/"):
        return ""
    return "https://raw.githubusercontent.com/wabbajack-tools/mod-lists/master/" + relative


def _enrich_gallery_record(item: dict[str, Any], *, status_index: dict[str, dict[str, Any]],
                           disabled_index: dict[str, dict[str, Any]],
                           unlisted_index: dict[str, dict[str, Any]],
                           utility_index: dict[str, dict[str, Any]],
                           search_index: dict[str, list[str]],
                           tag_mappings: dict[str, str], allowed_tags: set[str]) -> dict[str, Any]:
    status = _lookup_by_identity(status_index, item)
    disabled = _lookup_by_identity(disabled_index, item)
    unlisted = _lookup_by_identity(unlisted_index, item)
    utility = _lookup_by_identity(utility_index, item)
    item["tagsCanonical"] = _canonicalize_tags(item.get("tags"), tag_mappings, allowed_tags)
    item["searchIndexTerms"] = []
    for key in _item_identity_keys(item):
        item["searchIndexTerms"].extend(search_index.get(key, []))
    item["searchIndexTerms"] = list(dict.fromkeys(item["searchIndexTerms"]))
    if status:
        item["statusSummary"] = status
        item["statusReportUrl"] = _public_report_url(status.get("report"))
        item["statusJsonUrl"] = _public_report_url(status.get("link"))
        item["statusSmallImage"] = str(status.get("small_image") or "")
        item["statusLargeImage"] = str(status.get("large_image") or "")
        item["statusCounts"] = {
            key: _safe_nonnegative_int(status.get(key))
            for key in ("passed", "failed", "updating", "mirrored")
        }
        item["statusCounts"]["hasFailures"] = bool(status.get("has_failures") or item["statusCounts"]["failed"] > 0)
        item["statusCounts"]["missing"] = bool(status.get("modlist_missing"))
    else:
        item["statusSummary"] = {}
        item["statusReportUrl"] = ""
        item["statusJsonUrl"] = ""
        item["statusSmallImage"] = ""
        item["statusLargeImage"] = ""
        item["statusCounts"] = {"passed": 0, "failed": 0, "updating": 0, "mirrored": 0,
                                "hasFailures": False, "missing": False}
    if disabled:
        item["catalogStatus"] = "disabled"
        item["catalogOnly"] = False
        item["forceDown"] = True
    elif unlisted:
        item["catalogStatus"] = "unlisted"
    elif str(item.get("catalogStatus") or "").casefold() == "ci":
        item["catalogStatus"] = "ci"
    elif utility or item.get("utility"):
        item["catalogStatus"] = "utility"
    elif str(item.get("catalogStatus") or "").casefold() not in {"ci", "disabled", "unlisted", "utility"}:
        item["catalogStatus"] = "available"
    counts = item["statusCounts"]
    if item.get("forceDown"):
        health = "Pulled down"
    elif counts["missing"]:
        health = "Missing report"
    elif counts["hasFailures"]:
        health = "Issues"
    elif counts["updating"] > 0:
        health = "Updating"
    elif counts["passed"] > 0:
        health = "Verified"
    elif counts["mirrored"] > 0:
        health = "Mirrored"
    else:
        health = "No report"
    item["healthStatus"] = health
    item["statusLabel"] = {
        "disabled": "Disabled", "unlisted": "Unlisted", "utility": "Utility", "ci": "CI/test",
    }.get(str(item.get("catalogStatus")), health)
    expected_hash, _expected_size = _download_hash_metadata(item)
    item["canInstall"] = bool(
        str((item.get("links") or {}).get("download") or "").startswith("https://")
        and bool(expected_hash) and not item.get("forceDown") and not counts["missing"]
        and item.get("catalogStatus") not in {"disabled", "ci"}
    )
    return item


def _safe_nonnegative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _read_optional_catalog_json(url: str, label: str, *, timeout: float,
                                errors: list[str], logger: logging.Logger | None) -> Any:
    try:
        return _fetch_json(url, timeout=timeout)
    except Exception as exc:
        message = f"{label}: {exc}"
        errors.append(message)
        if logger:
            logger.warning("Wabbajack optional catalogue source unavailable: %s", message)
        return None


def _make_overlay_index(payload: Any) -> dict[str, dict[str, Any]]:
    # Prefer namespaced identity. Keep an unqualified machineURL only when it
    # is unique in this catalogue; otherwise it could attach another repo's
    # status report to the wrong modlist.
    result: dict[str, dict[str, Any]] = {}
    unqualified: dict[str, list[dict[str, Any]]] = {}
    for entry in _catalog_entries(payload):
        keys = _item_identity_keys(entry)
        for key in keys[:-1]:
            result.setdefault(key, entry)
        if keys:
            unqualified.setdefault(keys[-1], []).append(entry)
    for key, entries in unqualified.items():
        if len(entries) == 1:
            result.setdefault(key, entries[0])
    return result


def load_gallery(cache_path: str | Path | None = None, *, force_refresh: bool = False,
                 progress: Callable[[int, int, str], None] | None = None,
                 logger: logging.Logger | None = None,
                 timeout: float = 18.0, max_workers: int = 12) -> dict[str, Any]:
    """Load repository metadata plus Wabbajack's public search and status data.

    Optional catalogues are deliberately non-fatal: a temporary upstream 404
    must not blank the gallery. The last successful enriched cache is used when
    the repository index itself cannot be fetched.
    """
    cache = Path(cache_path).expanduser() if cache_path else None
    stale_cache: dict[str, Any] | None = None
    if cache and cache.is_file():
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
            if (isinstance(cached.get("lists"), list)
                    and cached.get("cacheSchema") == _GALLERY_CACHE_SCHEMA_VERSION):
                stale_cache = cached
                age = time.time() - float(cached.get("savedAt", 0))
                if age < 4 * 60 * 60 and not force_refresh:
                    return {
                        "lists": cached["lists"], "fromCache": True,
                        "repositoryCount": cached.get("repositoryCount", 0),
                        "allowedTags": cached.get("allowedTags", []),
                        "tagMappings": cached.get("tagMappings", {}),
                        "catalogCounts": cached.get("catalogCounts", {}),
                        "errors": cached.get("errors", []),
                    }
        except (OSError, ValueError, json.JSONDecodeError, TypeError):
            pass

    repositories = _fetch_json(REPOSITORIES_URL, timeout=timeout)
    if not isinstance(repositories, dict):
        raise ValueError("Wabbajack repositories.json has an unexpected format")
    urls = [(str(name), str(url)) for name, url in repositories.items()
            if isinstance(name, str) and isinstance(url, str) and urlparse(url).scheme == "https"]
    records: list[dict[str, Any]] = []
    errors: list[str] = []
    done = 0
    featured_payload = _read_optional_catalog_json(FEATURED_LISTS_URL, "featured_lists.json",
                                                    timeout=timeout, errors=errors, logger=logger)
    featured_names = {str(value).strip().casefold() for value in featured_payload
                      if isinstance(value, str)} if isinstance(featured_payload, list) else set()

    def load_one(name: str, url: str) -> tuple[str, str, list[dict[str, Any]], str | None]:
        try:
            payload = _fetch_json(url, timeout=timeout)
            raw_items = _entry_list(payload)
            normalized = [value for value in (
                _normalize_gallery_item(item, name, url, featured_names) for item in raw_items
            ) if value is not None]
            return name, url, normalized, None
        except Exception as exc:
            return name, url, [], str(exc)

    with ThreadPoolExecutor(max_workers=max(1, min(int(max_workers), 24))) as executor:
        futures = [executor.submit(load_one, name, url) for name, url in urls]
        for future in as_completed(futures):
            name, _url, items, error = future.result()
            done += 1
            records.extend(items)
            if error:
                errors.append(f"{name}: {error}")
            if progress:
                progress(done, len(urls), name)

    allowed_payload = _read_optional_catalog_json(ALLOWED_TAGS_URL, "allowed_tags.json",
                                                  timeout=timeout, errors=errors, logger=logger)
    mappings_payload = _read_optional_catalog_json(TAG_MAPPINGS_URL, "tag_mappings.json",
                                                   timeout=timeout, errors=errors, logger=logger)
    disabled_payload = _read_optional_catalog_json(DISABLED_LISTS_URL, "disabled_mod_lists.json",
                                                   timeout=timeout, errors=errors, logger=logger)
    unlisted_payload = _read_optional_catalog_json(UNLISTED_LISTS_URL, "unlisted_modlists.json",
                                                   timeout=timeout, errors=errors, logger=logger)
    utility_payload = _read_optional_catalog_json(UTILITY_LISTS_URL, "utility_modlists.json",
                                                  timeout=timeout, errors=errors, logger=logger)
    ci_payload = _read_optional_catalog_json(CI_LISTS_URL, "ci_lists.json",
                                             timeout=timeout, errors=errors, logger=logger)
    summary_payload = _read_optional_catalog_json(MODLIST_SUMMARY_URL, "reports/modListSummary.json",
                                                  timeout=timeout, errors=errors, logger=logger)
    search_payload = _read_optional_catalog_json(SEARCH_INDEX_URL, "reports/searchIndex.json",
                                                 timeout=timeout, errors=errors, logger=logger)

    allowed_tags = _catalog_string_list(allowed_payload, ("allowed_tags", "allowedTags", "tags"))
    mapping_root = mappings_payload.get("mappings", mappings_payload.get("tagMappings", mappings_payload)) if isinstance(mappings_payload, dict) else {}
    tag_mappings = {str(key).casefold(): str(value)
                    for key, value in mapping_root.items()
                    if isinstance(key, str) and isinstance(value, str)} if isinstance(mapping_root, dict) else {}
    status_index = _make_overlay_index(summary_payload)
    disabled_index = _make_overlay_index(disabled_payload)
    unlisted_index = _make_overlay_index(unlisted_payload)
    utility_index = _make_overlay_index(utility_payload)
    search_index = _build_search_index_map(search_payload)
    known = {_normalize_identity(key) for item in records for key in _item_identity_keys(item)}

    # Preserve the upstream status catalogues as discoverable rows too. A
    # disabled or unlisted entry that has fallen out of repositories.json is
    # still useful in search, but its catalog status is made explicit and it is
    # never silently treated as a normal featured/available list.
    for kind, payload in (("disabled", disabled_payload), ("unlisted", unlisted_payload),
                          ("utility", utility_payload), ("ci", ci_payload)):
        for raw in _catalog_entries(payload):
            if not isinstance(raw, dict):
                continue
            aux = _auxiliary_gallery_item(raw, kind)
            if aux is None:
                continue
            keys = _item_identity_keys(aux)
            # _item_identity_keys intentionally returns an ordered tuple so
            # namespace-first matching remains deterministic.  Compare its
            # members against the set of already indexed identities instead
            # of applying set operators to a tuple.
            if any(key in known for key in keys):
                continue
            records.append(aux)
            known.update(keys)

    enriched = [_enrich_gallery_record(
        item, status_index=status_index, disabled_index=disabled_index,
        unlisted_index=unlisted_index, utility_index=utility_index,
        search_index=search_index, tag_mappings=tag_mappings,
        allowed_tags=set(allowed_tags),
    ) for item in records]
    result = sorted(enriched, key=lambda item: (
        str(item.get("title") or "").casefold(), str(item.get("repositoryName") or "").casefold(),
    ))
    if not result and errors:
        if stale_cache is not None:
            if logger:
                logger.warning("Wabbajack refresh failed; using stale cached gallery data")
            stale_cache["fromCache"] = True
            stale_cache["staleCache"] = True
            stale_cache["errors"] = errors
            return stale_cache
        raise RuntimeError("Could not load any Wabbajack repositories: " + "; ".join(errors[:5]))
    catalog_counts: dict[str, int] = {}
    for item in result:
        status = str(item.get("catalogStatus") or "available")
        catalog_counts[status] = catalog_counts.get(status, 0) + 1
    output = {
        "lists": result, "fromCache": False, "repositoryCount": len(urls),
        "allowedTags": allowed_tags, "tagMappings": tag_mappings,
        "catalogCounts": catalog_counts, "errors": errors,
    }
    if cache:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            temp = cache.with_suffix(cache.suffix + ".tmp")
            temp.write_text(json.dumps({"cacheSchema": _GALLERY_CACHE_SCHEMA_VERSION, "savedAt": time.time(), **output}, ensure_ascii=False), encoding="utf-8")
            os.replace(temp, cache)
        except OSError as exc:
            if logger:
                logger.warning("Could not save Wabbajack gallery cache: %s", exc)
    if logger:
        logger.info("Wabbajack gallery loaded: lists=%d repositories=%d failed_repositories=%d statuses=%s",
                    len(result), len(urls), len(errors), catalog_counts)
        for error in errors[:20]:
            logger.warning("Wabbajack catalogue source unavailable: %s", error)
    return output



def load_gallery_cache(cache_path: str | Path | None) -> dict[str, Any]:
    """Read the last saved gallery snapshot without making any network request.

    This is used when the Wabbajack tab is opened: cached entries can be shown
    immediately, but the upstream catalogues are queried only after the user
    presses one of the explicit refresh buttons.
    """
    empty = {
        "lists": [], "fromCache": True, "cacheMissing": True,
        "repositoryCount": 0, "allowedTags": [], "tagMappings": {},
        "catalogCounts": {}, "errors": [],
    }
    if not cache_path:
        return empty
    cache = Path(cache_path).expanduser()
    if not cache.is_file():
        return empty
    try:
        cached = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return empty
    if not isinstance(cached, dict) or not isinstance(cached.get("lists"), list):
        return empty
    if cached.get("cacheSchema") != _GALLERY_CACHE_SCHEMA_VERSION:
        return empty
    lists = [item for item in cached["lists"] if isinstance(item, dict)]
    try:
        saved_at = float(cached.get("savedAt", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        saved_at = 0.0
    age = max(0.0, time.time() - saved_at)
    return {
        "lists": lists, "fromCache": True, "cacheMissing": False,
        "staleCache": age >= 4 * 60 * 60,
        "repositoryCount": cached.get("repositoryCount", 0),
        "allowedTags": cached.get("allowedTags", []),
        "tagMappings": cached.get("tagMappings", {}),
        "catalogCounts": cached.get("catalogCounts", {}),
        "errors": cached.get("errors", []),
    }


def _same_gallery_item(left: dict[str, Any], right: dict[str, Any]) -> bool:
    left_keys = set(_item_identity_keys(left))
    right_keys = set(_item_identity_keys(right))
    # Prefer the repository-qualified key; the unqualified machineURL is only
    # a fallback for older records which did not retain a namespace.
    left_namespaced = _normalize_identity(left.get("namespacedName"))
    right_namespaced = _normalize_identity(right.get("namespacedName"))
    if left_namespaced and right_namespaced:
        return left_namespaced == right_namespaced
    return bool(left_keys & right_keys)


def _write_gallery_cache_item(cache_path: str | Path | None, item: dict[str, Any]) -> None:
    if not cache_path:
        return
    cache = Path(cache_path).expanduser()
    if not cache.is_file():
        return
    try:
        payload = json.loads(cache.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("lists"), list):
            return
        lists = payload["lists"]
        replaced = False
        for index, current in enumerate(lists):
            if isinstance(current, dict) and _same_gallery_item(current, item):
                lists[index] = item
                replaced = True
                break
        if not replaced:
            lists.append(item)
        # Do not advance savedAt: a one-pack refresh must not make all other
        # cached repository data appear freshly checked.
        temporary = cache.with_suffix(cache.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, cache)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        # The refreshed record is still returned to the UI; cache write failure
        # must not discard a successful upstream refresh.
        return


def refresh_gallery_item(item: dict[str, Any], *, cache_path: str | Path | None = None,
                         tag_mappings: dict[str, str] | None = None,
                         allowed_tags: Iterable[str] = (),
                         timeout: float = 25.0,
                         logger: logging.Logger | None = None) -> dict[str, Any]:
    """Refresh one selected modlist using only its own repository JSON URL.

    Wabbajack repositories publish a repository-level JSON document, so the
    selected pack's containing repository file is fetched, not repositories.json
    or the global status/search catalogues. Only the matching selected record is
    replaced in the local UI/cache.
    """
    if str(item.get("sourceType") or "").casefold() == "local":
        raise ValueError("A local .wabbajack file has no online repository entry to refresh")
    repository_url = str(item.get("repositoryUrl") or "").strip()
    repository_name = str(item.get("repositoryName") or "").strip()
    machine_url = _normalize_identity(_machine_url(item))
    if not machine_url or urlparse(repository_url).scheme != "https" or not urlparse(repository_url).netloc:
        raise ValueError("The selected modlist does not contain a valid HTTPS repository URL")

    if logger:
        logger.info("Refreshing one Wabbajack modlist from repository %s: %s",
                    repository_name or "(unknown)", item.get("title") or machine_url)
    payload = _fetch_json(repository_url, timeout=timeout)
    candidates: list[dict[str, Any]] = []
    featured = {str(item.get("namespacedName") or "").casefold()} if item.get("official") else set()
    for raw in _entry_list(payload):
        normalized = _normalize_gallery_item(raw, repository_name, repository_url, featured)
        if normalized and _normalize_identity(normalized.get("machineURL")) == machine_url:
            candidates.append(normalized)
    if not candidates:
        raise ValueError(
            f"The selected modlist '{item.get('title') or machine_url}' was not found in repository '{repository_name}'. "
            "The catalogue entry may have been removed or renamed."
        )
    if len(candidates) > 1:
        raise ValueError(
            f"Repository '{repository_name}' contains more than one entry with machineURL '{machine_url}'. "
            "The selected modlist cannot be refreshed unambiguously."
        )

    refreshed = candidates[0]
    mappings = {str(key).casefold(): str(value)
                for key, value in (tag_mappings or {}).items()}
    allowed = {str(value).casefold() for value in allowed_tags if str(value).strip()}
    refreshed["tagsCanonical"] = _canonicalize_tags(refreshed.get("tags"), mappings, allowed)

    # A single-repository refresh deliberately does not fetch global status,
    # featured, disabled, unlisted or search catalogues. Preserve their last
    # known overlays for this record rather than replacing them with defaults.
    preserve = (
        "official", "statusSummary", "statusReportUrl", "statusJsonUrl",
        "statusSmallImage", "statusLargeImage", "statusCounts", "healthStatus",
        "statusLabel", "catalogStatus", "searchIndexTerms",
    )
    for key in preserve:
        if key in item:
            refreshed[key] = item[key]
    if item.get("forceDown"):
        refreshed["forceDown"] = True
    if item.get("utility"):
        refreshed["utility"] = True
    counts = refreshed.get("statusCounts") if isinstance(refreshed.get("statusCounts"), dict) else {}
    expected_hash, _expected_size = _download_hash_metadata(refreshed)
    refreshed["canInstall"] = bool(
        str((refreshed.get("links") or {}).get("download") or "").startswith("https://")
        and expected_hash and not refreshed.get("forceDown")
        and not counts.get("missing")
        and refreshed.get("catalogStatus") not in {"disabled", "ci"}
    )
    _write_gallery_cache_item(cache_path, refreshed)
    if logger:
        logger.info("Refreshed Wabbajack modlist metadata: %s (repository=%s)",
                    refreshed.get("title") or machine_url, repository_name)
    return refreshed

def filter_gallery(lists: Iterable[dict[str, Any]], query: str = "", game: str = "",
                   status: str = "", tag: str = "") -> list[dict[str, Any]]:
    """Filter lists by all searchable metadata, game, availability and tags."""
    tokens = [value for value in " ".join(str(query or "").casefold().split()).split(" ") if value]
    selected_game = str(game or "").casefold().strip()
    selected_status = str(status or "").casefold().strip()
    selected_tag = str(tag or "").casefold().strip()
    result = []
    for item in lists:
        if selected_game and str(item.get("game") or "").casefold() != selected_game:
            continue
        catalog_status = str(item.get("catalogStatus") or "available").casefold()
        health_status = str(item.get("healthStatus") or "").casefold()
        if selected_status in {"featured", "official"} and not item.get("official"):
            continue
        if selected_status in {"unofficial"} and item.get("official"):
            continue
        if selected_status in {"issues", "problems"} and health_status != "issues":
            continue
        if selected_status == "updating" and health_status != "updating":
            continue
        if selected_status in {"verified", "passed"} and health_status != "verified":
            continue
        if selected_status == "mirrored" and health_status != "mirrored":
            continue
        if selected_status in {"missing", "missing report"} and health_status != "missing report":
            continue
        if selected_status in {"no report", "unreported"} and health_status != "no report":
            continue
        if selected_status in {"disabled", "pulled down"} and (catalog_status != "disabled" and health_status != "pulled down"):
            continue
        if selected_status in {"ci", "test"} and catalog_status != "ci":
            continue
        if selected_status == "unlisted" and catalog_status != "unlisted":
            continue
        if selected_status == "utility" and catalog_status != "utility":
            continue
        if selected_status == "available" and (not item.get("canInstall") or catalog_status in {"disabled", "unlisted"}):
            continue
        if selected_status == "nsfw" and not item.get("nsfw"):
            continue
        tags = item.get("tagsCanonical") if isinstance(item.get("tagsCanonical"), list) else item.get("tags", [])
        if selected_tag and selected_tag not in {str(value).casefold() for value in tags}:
            continue
        searchable = [
            str(item.get("title") or ""), str(item.get("author") or ""),
            str(item.get("description") or ""), str(item.get("game") or ""),
            str(item.get("version") or ""), str(item.get("repositoryName") or ""),
            str(item.get("namespacedName") or ""), str(item.get("statusLabel") or ""),
            str(item.get("healthStatus") or ""), str(item.get("website") or ""),
            str(item.get("readme") or ""), str(item.get("discord") or ""),
        ]
        searchable.extend(str(value) for value in item.get("maintainers", []) if value)
        links = item.get("links") if isinstance(item.get("links"), dict) else {}
        searchable.extend(str(value) for value in links.values() if value)
        searchable.extend(str(value) for value in item.get("tags", []) if value)
        searchable.extend(str(value) for value in tags if value)
        searchable.extend(str(value) for value in item.get("searchIndexTerms", []) if value)
        summary = item.get("statusSummary") if isinstance(item.get("statusSummary"), dict) else {}
        searchable.extend(str(summary.get(key, "")) for key in (
            "name", "passed", "failed", "updating", "mirrored", "report", "link",
        ))
        haystack = " ".join(searchable).casefold()
        if any(token not in haystack for token in tokens):
            continue
        result.append(item)
    return result



def _download_hash_metadata(item: dict[str, Any]) -> tuple[str, int | None]:
    metadata = item.get("download_metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    values = {str(key).casefold(): value for key, value in metadata.items()}
    expected_hash = str(values.get("hash") or "").strip()
    try:
        expected_size = int(values.get("size")) if values.get("size") is not None else None
    except (TypeError, ValueError):
        expected_size = None
    return expected_hash, expected_size


class _DownloadVerificationError(ValueError):
    """A response was received, but it was not the verified original list."""


def _response_diagnostic(content_type: str, final_url: str, sample: bytes) -> str:
    parsed = urlparse(final_url)
    safe_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}" if parsed.scheme and parsed.netloc else "unknown URL"
    details = [f"Content-Type={content_type or 'unknown'}", f"response URL={safe_url}"]
    if sample:
        text = sample[:512].decode("utf-8", errors="replace")
        text = " ".join(text.replace("\x00", " ").split())
        if text:
            details.append(f"response preview={text[:240]!r}")
    return "; ".join(details)


def _download_error_is_retryable(exc: Exception) -> bool:
    if isinstance(exc, _DownloadVerificationError):
        return True
    if isinstance(exc, HTTPError):
        return int(exc.code) in {408, 425, 429, 500, 502, 503, 504}
    if isinstance(exc, URLError):
        return True
    return isinstance(exc, (TimeoutError, ConnectionError, OSError))


def _wait_download_retry(cancel_event: threading.Event | None, seconds: float) -> None:
    if cancel_event is not None:
        if cancel_event.wait(seconds):
            raise InterruptedError("Wabbajack download cancelled")
    else:
        time.sleep(seconds)


def _download_original_list_direct(item: dict[str, Any], output_path: str | Path,
                           progress: Callable[[int, int, str], None] | None = None,
                           cancel_event: threading.Event | None = None,
                           logger: logging.Logger | None = None,
                           *, retry_attempts: int = 5) -> dict[str, Any]:
    """Download and verify the original .wabbajack file, retrying CDN failures.

    Wabbajack's CDN may occasionally answer with a short transient error page or
    an incomplete object instead of the archive.  Such responses are never
    accepted: the download is retried and the expected xxHash64/size must match
    before the destination is atomically replaced.
    """
    links = item.get("links") if isinstance(item.get("links"), dict) else {}
    url = str(links.get("download") or "").strip()
    if urlparse(url).scheme != "https":
        raise ValueError("The selected Wabbajack list does not have a safe HTTPS download URL")
    expected_hash, expected_size = _download_hash_metadata(item)
    if not expected_hash:
        raise ValueError("Wabbajack gallery metadata does not contain a download hash; original file cannot be verified")
    destination = Path(output_path).expanduser().resolve()
    if destination.suffix.casefold() != ".wabbajack":
        destination = destination.with_suffix(".wabbajack")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".part")
    request_url = _encode_url_for_request(url)
    request = Request(request_url, headers={
        "User-Agent": _USER_AGENT,
        "Accept": "application/octet-stream,application/zip,application/x-zip-compressed,*/*",
        "Accept-Encoding": "identity",
        "Cache-Control": "no-cache",
    })
    attempts = max(1, min(int(retry_attempts), 8))
    retry_delays = (1.0, 3.0, 7.0, 15.0, 30.0, 30.0, 30.0)
    last_error: Exception | None = None
    total = 0
    actual_hash = ""

    for attempt in range(1, attempts + 1):
        hasher = XXHash64(0)
        total = 0
        sample = bytearray()
        content_type = ""
        final_url = request_url
        try:
            with urlopen(request, timeout=90) as response:
                final_url = response.geturl()
                final_parsed = urlparse(final_url)
                if final_parsed.scheme != "https":
                    raise ValueError(f"Wabbajack download redirected away from HTTPS: {final_parsed.scheme or 'unknown'}")
                content_type = str(response.headers.get("Content-Type") or "")
                with temporary.open("wb") as output:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise InterruptedError("Wabbajack download cancelled")
                        block = response.read(1024 * 1024)
                        if not block:
                            break
                        output.write(block)
                        hasher.update(block)
                        total += len(block)
                        if len(sample) < 1024:
                            sample.extend(block[:1024 - len(sample)])
                        if progress:
                            progress(total, expected_size or 0, destination.name)
            if expected_size is not None and total != expected_size:
                diagnostic = _response_diagnostic(content_type, final_url, bytes(sample))
                raise _DownloadVerificationError(
                    f"Downloaded size mismatch: expected {expected_size} bytes, got {total}. {diagnostic}"
                )
            actual_hash = hasher.wabbajack_base64()
            if actual_hash != expected_hash:
                diagnostic = _response_diagnostic(content_type, final_url, bytes(sample))
                raise _DownloadVerificationError(
                    f"Wabbajack xxHash64 mismatch: expected {expected_hash}, got {actual_hash}. {diagnostic}"
                )
            os.replace(temporary, destination)
            break
        except Exception as exc:
            last_error = exc
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            if isinstance(exc, InterruptedError):
                raise
            if attempt >= attempts or not _download_error_is_retryable(exc):
                if attempt > 1:
                    raise ValueError(f"Wabbajack original-file download failed after {attempt} attempts: {exc}") from exc
                raise
            delay = retry_delays[min(attempt - 1, len(retry_delays) - 1)]
            if logger:
                logger.warning(
                    "Wabbajack CDN download attempt %d/%d failed; retrying in %.0f seconds: %s",
                    attempt, attempts, delay, exc,
                )
            _wait_download_retry(cancel_event, delay)
    else:  # defensive; the loop either succeeds or raises
        raise ValueError(f"Wabbajack original-file download failed: {last_error}") from last_error

    sha256 = _sha256_file(destination)
    if logger:
        logger.info("Original Wabbajack file verified: %s size=%d xxHash64=%s sha256=%s",
                    destination.name, total, actual_hash, sha256)
    return {"path": str(destination), "sizeBytes": total, "wabbajackHash": actual_hash, "sha256": sha256}



# Keep these remaps in sync with Wabbajack.Downloaders.WabbajackCDN.WabbajackCDNDownloader.
_WJ_CDN_DOMAIN_REMAPS = {
    "wabbajack.b-cdn.net": "authored-files.wabbajack.org",
    "wabbajack-mirror.b-cdn.net": "mirror.wabbajack.org",
    "wabbajack-patches.b-cdn.net": "patches.wabbajack.org",
    "wabbajacktest.b-cdn.net": "test-files.wabbajack.org",
}
_WJ_CDN_HOSTS = {
    "authored-files.wabbajack.org", "mirror.wabbajack.org",
    "patches.wabbajack.org", "test-files.wabbajack.org",
    *_WJ_CDN_DOMAIN_REMAPS.keys(),
}
_WJ_CDN_DEFINITION_LIMIT = 32 * 1024 * 1024
_WJ_CDN_PART_WORKERS = 4


def _is_wabbajack_cdn_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return parsed.scheme.casefold() == "https" and (parsed.hostname or "").casefold() in _WJ_CDN_HOSTS
    except ValueError:
        return False


def _wabbajack_cdn_request(url: str, suffix: str) -> Request:
    """Build a CDN request using Wabbajack's supported Bunny-host remapping."""
    parsed = urlsplit(_encode_url_for_request(url))
    host = (parsed.hostname or "").casefold()
    if parsed.scheme.casefold() != "https" or host not in _WJ_CDN_HOSTS:
        raise ValueError(f"Unsupported Wabbajack CDN host: {host or 'unknown'}")
    mapped_host = _WJ_CDN_DOMAIN_REMAPS.get(host, host)
    netloc = mapped_host
    if parsed.port:
        netloc = f"{mapped_host}:{parsed.port}"
    base_path = parsed.path.rstrip("/")
    suffix_path = "/" + suffix.lstrip("/")
    path = quote(base_path + suffix_path, safe="/%:@!$&()*+,;=-._~")
    request_url = urlunsplit(("https", netloc, path, parsed.query, ""))
    return Request(request_url, headers={
        "User-Agent": _USER_AGENT,
        "Accept": "application/octet-stream,application/json,*/*",
        "Accept-Encoding": "identity",
        "Cache-Control": "no-cache",
        "Host": mapped_host,
    })


def _read_http_response(request: Request, *, timeout: float = 90.0,
                        max_bytes: int | None = None,
                        cancel_event: threading.Event | None = None) -> tuple[bytes, str, str]:
    with urlopen(request, timeout=timeout) as response:
        final_url = response.geturl()
        final = urlsplit(final_url)
        if final.scheme.casefold() != "https":
            raise ValueError(f"Wabbajack CDN redirected away from HTTPS: {final_url}")
        content_type = str(response.headers.get("Content-Type") or "")
        chunks: list[bytes] = []
        total = 0
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Wabbajack download cancelled")
            block = response.read(1024 * 1024)
            if not block:
                break
            total += len(block)
            if max_bytes is not None and total > max_bytes:
                raise ValueError(f"Wabbajack CDN response exceeds the {max_bytes} byte limit")
            chunks.append(block)
        return b"".join(chunks), content_type, final_url


def _read_wabbajack_cdn_definition(base_url: str, *, cancel_event: threading.Event | None,
                                    logger: logging.Logger | None, attempts: int) -> dict[str, Any]:
    request = _wabbajack_cdn_request(base_url, "definition.json.gz")
    delays = (1.0, 2.0, 4.0, 8.0, 16.0)
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Wabbajack download cancelled")
        try:
            raw, content_type, final_url = _read_http_response(
                request, timeout=90.0, max_bytes=_WJ_CDN_DEFINITION_LIMIT,
                cancel_event=cancel_event,
            )
            if not raw:
                raise _DownloadVerificationError("Wabbajack CDN returned an empty definition")
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as compressed:
                    decoded = compressed.read(_MAX_EMBEDDED_MODLIST_BYTES + 1)
            except (OSError, EOFError) as exc:
                diagnostic = _response_diagnostic(content_type, final_url, raw[:1024])
                raise _DownloadVerificationError(
                    f"Wabbajack CDN definition is not a valid gzip stream. {diagnostic}"
                ) from exc
            if len(decoded) > _MAX_EMBEDDED_MODLIST_BYTES:
                raise ValueError("Wabbajack CDN definition JSON exceeds the size limit")
            try:
                definition = json.loads(decoded.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                diagnostic = _response_diagnostic(content_type, final_url, raw[:1024])
                raise _DownloadVerificationError(
                    f"Wabbajack CDN definition JSON is invalid. {diagnostic}"
                ) from exc
            if not isinstance(definition, dict):
                raise _DownloadVerificationError("Wabbajack CDN definition root is not an object")
            return definition
        except HTTPError as exc:
            last_error = exc
            # Wabbajack treats a missing definition as permanent; busy CDN and other failures are retried.
            if exc.code == 404:
                raise ValueError(f"Wabbajack CDN definition not found (HTTP 404): {base_url}") from exc
        except InterruptedError:
            raise
        except Exception as exc:
            last_error = exc
        if attempt >= attempts:
            break
        delay = delays[min(attempt - 1, len(delays) - 1)]
        if logger:
            logger.warning(
                "Wabbajack CDN definition request failed; attempt %d/%d, retrying in %.0f seconds: %s",
                attempt, attempts, delay, last_error,
            )
        _wait_download_retry(cancel_event, delay)
    raise ValueError(f"Could not download Wabbajack CDN definition after {attempts} attempts: {last_error}") from last_error


def _definition_field(value: dict[str, Any], name: str, default: Any = None) -> Any:
    wanted = name.casefold()
    for key, item in value.items():
        if str(key).casefold() == wanted:
            return item
    return default


def _parse_wabbajack_cdn_definition(definition: dict[str, Any],
                                    expected_hash: str, expected_size: int | None
                                    ) -> tuple[int, str, list[dict[str, int | str]]]:
    try:
        size = int(_definition_field(definition, "Size"))
    except (TypeError, ValueError):
        raise ValueError("Wabbajack CDN definition has no valid Size")
    file_hash = str(_definition_field(definition, "Hash", "") or "").strip()
    raw_parts = _definition_field(definition, "Parts", [])
    if size < 0 or not file_hash or not isinstance(raw_parts, list) or not raw_parts:
        raise ValueError("Wabbajack CDN definition is missing Size, Hash or Parts")
    if expected_size is not None and size != expected_size:
        raise _DownloadVerificationError(
            f"Wabbajack CDN definition size mismatch: gallery expects {expected_size} bytes, definition says {size}"
        )
    if file_hash != expected_hash:
        raise _DownloadVerificationError(
            f"Wabbajack CDN definition hash mismatch: gallery expects {expected_hash}, definition says {file_hash}"
        )
    parts: list[dict[str, int | str]] = []
    seen_indices: set[int] = set()
    for raw in raw_parts:
        if not isinstance(raw, dict):
            raise ValueError("Wabbajack CDN definition contains an invalid part record")
        try:
            index = int(_definition_field(raw, "Index"))
            offset = int(_definition_field(raw, "Offset"))
            part_size = int(_definition_field(raw, "Size"))
        except (TypeError, ValueError):
            raise ValueError("Wabbajack CDN part is missing Index, Offset or Size")
        part_hash = str(_definition_field(raw, "Hash", "") or "").strip()
        if index < 0 or offset < 0 or part_size <= 0 or not part_hash or index in seen_indices:
            raise ValueError("Wabbajack CDN definition contains an invalid or duplicate part")
        if offset + part_size > size:
            raise ValueError(f"Wabbajack CDN part {index} extends beyond the declared file size")
        seen_indices.add(index)
        parts.append({"index": index, "offset": offset, "size": part_size, "hash": part_hash})
    ranges = sorted((int(p["offset"]), int(p["offset"]) + int(p["size"])) for p in parts)
    cursor = 0
    for start, end in ranges:
        if start != cursor:
            raise ValueError("Wabbajack CDN part offsets contain a gap or overlap")
        cursor = end
    if cursor != size:
        raise ValueError("Wabbajack CDN parts do not cover the complete declared file")
    return size, file_hash, parts


def _download_wabbajack_cdn_part(base_url: str, part: dict[str, int | str], *,
                                  cancel_event: threading.Event | None,
                                  logger: logging.Logger | None, attempts: int) -> bytes:
    index = int(part["index"])
    expected_size = int(part["size"])
    expected_hash = str(part["hash"])
    request = _wabbajack_cdn_request(base_url, f"parts/{index}")
    delays = (1.0, 2.0, 4.0, 8.0, 16.0)
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Wabbajack download cancelled")
        try:
            data, content_type, final_url = _read_http_response(
                request, timeout=90.0, max_bytes=expected_size,
                cancel_event=cancel_event,
            )
            if len(data) != expected_size:
                diagnostic = _response_diagnostic(content_type, final_url, data[:1024])
                raise _DownloadVerificationError(
                    f"Wabbajack CDN part {index} size mismatch: expected {expected_size} bytes, got {len(data)}. {diagnostic}"
                )
            actual_hash = xxhash64_base64(data)
            if actual_hash != expected_hash:
                raise _DownloadVerificationError(
                    f"Invalid Wabbajack CDN part hash {index}: expected {expected_hash}, got {actual_hash}"
                )
            return data
        except InterruptedError:
            raise
        except Exception as exc:
            last_error = exc
        if attempt >= attempts:
            break
        delay = delays[min(attempt - 1, len(delays) - 1)]
        if logger:
            logger.warning(
                "Wabbajack CDN part %d failed; attempt %d/%d, retrying in %.0f seconds: %s",
                index, attempt, attempts, delay, last_error,
            )
        _wait_download_retry(cancel_event, delay)
    raise ValueError(f"Wabbajack CDN part {index} failed after {attempts} attempts: {last_error}") from last_error


def _download_original_list_from_wabbajack_cdn(item: dict[str, Any], output_path: str | Path,
                                                 progress: Callable[[int, int, str], None] | None,
                                                 cancel_event: threading.Event | None,
                                                 logger: logging.Logger | None,
                                                 retry_attempts: int) -> dict[str, Any]:
    links = item.get("links") if isinstance(item.get("links"), dict) else {}
    base_url = str(links.get("download") or "").strip().rstrip("/")
    expected_hash, expected_size = _download_hash_metadata(item)
    if not expected_hash:
        raise ValueError("Wabbajack gallery metadata does not contain a download hash; original file cannot be verified")
    destination = Path(output_path).expanduser().resolve()
    if destination.suffix.casefold() != ".wabbajack":
        destination = destination.with_suffix(".wabbajack")
    return _download_cdn_file(
        base_url, expected_hash, expected_size, destination, progress, cancel_event, logger, retry_attempts)


def _download_cdn_file(base_url: str, expected_hash: str, expected_size: int | None, destination: Path,
                       progress: Callable[[int, int, str], None] | None,
                       cancel_event: threading.Event | None,
                       logger: logging.Logger | None, retry_attempts: int) -> dict[str, Any]:
    """Download any file from Wabbajack's file server and verify it."""
    base_url = base_url.strip().rstrip("/")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".part")
    try:
        temporary.unlink(missing_ok=True)
    except OSError as exc:
        raise OSError(f"Could not clear previous incomplete Wabbajack download: {temporary}") from exc
    attempts = max(1, min(int(retry_attempts), 8))
    definition = _read_wabbajack_cdn_definition(
        base_url, cancel_event=cancel_event, logger=logger, attempts=attempts,
    )
    total_size, definition_hash, parts = _parse_wabbajack_cdn_definition(
        definition, expected_hash, expected_size,
    )
    downloaded = 0
    try:
        with temporary.open("w+b") as output:
            output.truncate(total_size)
            with ThreadPoolExecutor(max_workers=min(_WJ_CDN_PART_WORKERS, len(parts))) as pool:
                futures = {
                    pool.submit(
                        _download_wabbajack_cdn_part, base_url, part,
                        cancel_event=cancel_event, logger=logger, attempts=attempts,
                    ): part for part in parts
                }
                for future in as_completed(futures):
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("Wabbajack download cancelled")
                    part = futures[future]
                    data = future.result()
                    output.seek(int(part["offset"]))
                    output.write(data)
                    output.flush()
                    downloaded += len(data)
                    if progress:
                        progress(downloaded, total_size, destination.name)
        final_hasher = XXHash64(0)
        with temporary.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                final_hasher.update(block)
        actual_hash = final_hasher.wabbajack_base64()
        if actual_hash != expected_hash or actual_hash != definition_hash:
            raise _DownloadVerificationError(
                f"Wabbajack reconstructed file hash mismatch: gallery={expected_hash}, "
                f"definition={definition_hash}, actual={actual_hash}"
            )
        if temporary.stat().st_size != total_size:
            raise _DownloadVerificationError(
                f"Wabbajack reconstructed file size mismatch: expected {total_size}, got {temporary.stat().st_size}"
            )
        os.replace(temporary, destination)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    sha256 = _sha256_file(destination)
    if logger:
        logger.info(
            "Original Wabbajack CDN file assembled and verified: %s size=%d parts=%d xxHash64=%s sha256=%s",
            destination.name, total_size, len(parts), actual_hash, sha256,
        )
    return {
        "path": str(destination), "sizeBytes": total_size,
        "wabbajackHash": actual_hash, "sha256": sha256, "cdnParts": len(parts),
    }


def download_original_list(item: dict[str, Any], output_path: str | Path,
                           progress: Callable[[int, int, str], None] | None = None,
                           cancel_event: threading.Event | None = None,
                           logger: logging.Logger | None = None,
                           *, retry_attempts: int = 6) -> dict[str, Any]:
    """Download the original list using Wabbajack's native CDN protocol.

    Wabbajack CDN URLs are identifiers, not direct file URLs. The CDN serves a
    gzip-compressed definition followed by individually hashed numbered parts.
    Other HTTPS links retain the generic verified direct-download fallback.
    """
    links = item.get("links") if isinstance(item.get("links"), dict) else {}
    url = str(links.get("download") or "").strip()
    if _is_wabbajack_cdn_url(url):
        return _download_original_list_from_wabbajack_cdn(
            item, output_path, progress, cancel_event, logger, retry_attempts,
        )
    return _download_original_list_direct(
        item, output_path, progress, cancel_event, logger, retry_attempts=retry_attempts,
    )

def verify_original_list(item: dict[str, Any], path: str | Path) -> dict[str, Any]:
    """Verify a previously cached .wabbajack file before reusing it."""
    source = Path(path).expanduser().resolve()
    expected_hash, expected_size = _download_hash_metadata(item)
    if not source.is_file() or source.suffix.casefold() != ".wabbajack":
        raise FileNotFoundError(f"Wabbajack list file does not exist: {source}")
    if not expected_hash:
        raise ValueError("Wabbajack gallery metadata does not contain a download hash")
    actual_size = source.stat().st_size
    if expected_size is not None and actual_size != expected_size:
        raise ValueError(f"Cached Wabbajack file size mismatch: expected {expected_size} bytes, got {actual_size}")
    hasher = XXHash64(0)
    import hashlib
    sha256 = hashlib.sha256()
    with source.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
            sha256.update(block)
    actual_hash = hasher.wabbajack_base64()
    if actual_hash != expected_hash:
        raise ValueError(f"Cached Wabbajack file hash mismatch: expected {expected_hash}, got {actual_hash}")
    return {"path": str(source), "sizeBytes": actual_size,
            "wabbajackHash": actual_hash, "sha256": sha256.hexdigest()}


def _sha256_file(path: Path) -> str:
    import hashlib
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()



def _mapping_value(mapping: Any, keys: tuple[str, ...]) -> Any:
    if not isinstance(mapping, dict):
        return None
    wanted = {key.casefold() for key in keys}
    for key, value in mapping.items():
        if str(key).casefold() in wanted and value not in (None, ""):
            return value
    return None


def _metadata_scalar(value: Any) -> str:
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return str(value).strip()
    if isinstance(value, dict):
        nested = _mapping_value(value, (
            "domain", "gameDomain", "game", "name", "id", "value", "shortName", "slug",
        ))
        if nested is not None and nested is not value:
            return _metadata_scalar(nested)
    return ""


def _extract_modlist_fields(payload: Any) -> dict[str, str]:
    if isinstance(payload, list):
        payload = next((entry for entry in payload if isinstance(entry, dict)), {})
    if not isinstance(payload, dict):
        return {}
    fields: dict[str, str] = {}
    aliases = {
        "title": ("title", "name", "modListName", "modlistName", "listName"),
        "author": ("author", "modListAuthor", "creator"),
        "description": ("description", "modListDescription", "summary"),
        "version": ("version", "modListVersion", "listVersion"),
        "game": ("game", "gameName", "gameDomain", "gameType", "domain"),
        "readme": ("readme", "readmeUrl", "website", "websiteUrl"),
        "profileName": ("profile", "profileName", "mainProfile", "defaultProfile", "mo2ProfileName"),
    }
    for output, names in aliases.items():
        value = _mapping_value(payload, names)
        text = _metadata_scalar(value)
        if text:
            fields[output] = text
    links = _mapping_value(payload, ("links", "externalLinks"))
    links = links if isinstance(links, dict) else {}
    if "readme" not in fields:
        fields["readme"] = _metadata_scalar(_mapping_value(links, ("readme", "website", "websiteUrl")))
    # Wabbajack revisions have used both simple scalar game identifiers and
    # nested game descriptors. If the root property is absent, inspect only
    # shallow metadata objects, not the potentially enormous directive graph.
    if not fields.get("game"):
        for key, value in payload.items():
            if str(key).casefold() in {"metadata", "modlistmetadata", "general", "settings"} and isinstance(value, dict):
                candidate = _metadata_scalar(_mapping_value(value, aliases["game"]))
                if candidate:
                    fields["game"] = candidate
                    break
    return fields


def _select_wabbajack_modlist_member(infos: Iterable[zipfile.ZipInfo]) -> zipfile.ZipInfo:
    """Select one unambiguous ModList member from a Wabbajack ZIP directory."""
    candidates = [
        info for info in infos
        if not info.is_dir() and Path(info.filename).name.casefold() in {"modlist", "modlist.json"}
    ]
    if not candidates:
        raise ValueError("The selected .wabbajack archive does not contain its required 'modlist' JSON member.")

    # Preserve the established preference order, but never let ZipFile.getinfo
    # silently choose the last one when the archive contains duplicate names.
    exact_modlist = [info for info in candidates if info.filename == "modlist"]
    if exact_modlist:
        preferred = exact_modlist
    else:
        exact_json = [info for info in candidates if info.filename == "modlist.json"]
        preferred = exact_json if exact_json else candidates
    if len(preferred) != 1:
        names = sorted(info.filename for info in preferred)
        raise ValueError(
            "The selected .wabbajack archive contains ambiguous duplicate ModList members: "
            + ", ".join(names[:5])
        )
    return preferred[0]


def read_wabbajack_modlist_document(path: str | Path) -> dict[str, Any]:
    """Read the embedded ModList JSON without extracting or installing the archive.

    Wabbajack installers are ZIP containers.  The original ``modlist`` member
    contains the complete install description (archives, download states and
    install directives); the other ZIP members may contain images or inline
    payloads and are deliberately not extracted here. Duplicate ModList
    members are rejected instead of accepting ZipFile's implicit last-entry
    behavior.
    """
    source = Path(path).expanduser().resolve()
    if not source.is_file() or source.suffix.casefold() != ".wabbajack":
        raise FileNotFoundError(f"Select an existing .wabbajack file: {source}")
    try:
        with zipfile.ZipFile(source, "r") as archive:
            info = _select_wabbajack_modlist_member(archive.infolist())
            if info.file_size < 2 or info.file_size > _MAX_EMBEDDED_MODLIST_BYTES:
                raise ValueError(
                    f"The embedded Wabbajack modlist metadata has an unexpected size ({info.file_size} bytes)."
                )
            with archive.open(info, "r") as stream:
                payload = stream.read(_MAX_EMBEDDED_MODLIST_BYTES + 1)
            if len(payload) > _MAX_EMBEDDED_MODLIST_BYTES:
                raise ValueError("The embedded Wabbajack modlist JSON exceeds the safe metadata size limit.")
            document = json.loads(payload.decode("utf-8-sig"))
    except zipfile.BadZipFile as exc:
        raise ValueError("The selected .wabbajack file is not a readable ZIP archive.") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Could not parse the embedded Wabbajack modlist JSON: {exc}") from exc
    except ValueError:
        raise
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Could not read the embedded Wabbajack modlist metadata: {exc}") from exc
    except Exception as exc:
        raise ValueError(
            f"Could not read the embedded Wabbajack modlist metadata ({type(exc).__name__})."
        ) from exc
    if not isinstance(document, dict):
        raise ValueError("The embedded Wabbajack modlist root must be a JSON object.")
    if not isinstance(document.get("Archives", []), list):
        raise ValueError("The embedded Wabbajack ModList has an invalid Archives array.")
    if not isinstance(document.get("Directives", []), list):
        raise ValueError("The embedded Wabbajack ModList has an invalid Directives array.")
    document["_mvtbEmbeddedMember"] = info.filename
    return document


def inspect_local_wabbajack_file(path: str | Path) -> dict[str, Any]:
    """Validate a local .wabbajack ZIP and read its embedded `modlist` JSON.

    No archive extraction is performed. Only the small metadata member and an
    optional adjacent `.meta.json` file are read, so huge installer payloads
    remain untouched.
    """
    source = Path(path).expanduser().resolve()
    if not source.is_file() or source.suffix.casefold() != ".wabbajack":
        raise FileNotFoundError(f"Select an existing .wabbajack file: {source}")
    archive_fields: dict[str, str] = {}
    embedded_member = ""
    try:
        with zipfile.ZipFile(source, "r") as archive:
            info = _select_wabbajack_modlist_member(archive.infolist())
            if info.file_size < 2 or info.file_size > _MAX_EMBEDDED_MODLIST_BYTES:
                raise ValueError(
                    f"The embedded Wabbajack modlist metadata has an unexpected size ({info.file_size} bytes)."
                )
            with archive.open(info, "r") as stream:
                payload = stream.read(_MAX_EMBEDDED_MODLIST_BYTES + 1)
            if len(payload) > _MAX_EMBEDDED_MODLIST_BYTES:
                raise ValueError("The embedded Wabbajack modlist JSON exceeds the safe metadata size limit.")
            decoded = json.loads(payload.decode("utf-8-sig"))
            archive_fields = _extract_modlist_fields(decoded)
            embedded_member = info.filename
    except zipfile.BadZipFile as exc:
        raise ValueError("The selected .wabbajack file is not a readable ZIP archive.") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Could not parse the embedded Wabbajack modlist JSON: {exc}") from exc
    except ValueError:
        raise
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Could not read the embedded Wabbajack modlist metadata: {exc}") from exc
    except Exception as exc:
        raise ValueError(
            f"Could not read the embedded Wabbajack modlist metadata ({type(exc).__name__})."
        ) from exc

    sidecar_payload: Any = None
    sidecar_path = next((candidate for candidate in (
        Path(str(source) + ".meta.json"), source.with_suffix(".meta.json"),
    ) if candidate.is_file()), None)
    if sidecar_path:
        try:
            if sidecar_path.stat().st_size <= 8 * 1024 * 1024:
                sidecar_payload = json.loads(sidecar_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
            sidecar_payload = None
    sidecar_fields = _extract_modlist_fields(sidecar_payload)
    # Metadata next to an installer is authored specifically for the gallery;
    # it takes precedence where the embedded binary's fields differ.
    fields = {**archive_fields, **{key: value for key, value in sidecar_fields.items() if value}}
    title = fields.get("title") or source.stem
    return {
        "path": str(source), "title": title,
        "author": fields.get("author", "Unknown"),
        "description": fields.get("description", ""),
        "version": fields.get("version", ""),
        "game": fields.get("game", ""),
        "readme": fields.get("readme", ""),
        "profileName": fields.get("profileName", ""),
        "embeddedMember": embedded_member,
        "sidecarPath": str(sidecar_path) if sidecar_path else "",
        "fileSize": source.stat().st_size,
        "metadataFound": bool(fields),
    }


def _profile_modlist_stats(profile_dir: Path) -> dict[str, Any]:
    active = disabled = 0
    try:
        lines = (profile_dir / "modlist.txt").read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        value = line.strip()
        if len(value) < 2 or value[0] not in {"+", "-"}:
            continue
        name = value[1:].strip()
        if not name or name.casefold().endswith("_separator") or name.casefold().endswith("_separator."):
            continue
        if value[0] == "+":
            active += 1
        else:
            disabled += 1
    plugins = 0
    try:
        plugin_lines = (profile_dir / "plugins.txt").read_text(encoding="utf-8-sig", errors="replace").splitlines()
        plugins = sum(1 for line in plugin_lines if line.strip() and not line.lstrip().startswith("#"))
    except OSError:
        pass
    return {"activeMods": active, "disabledMods": disabled, "pluginEntries": plugins}


def _other_profile_names(profile_dir: Path) -> set[str]:
    path = profile_dir / "otherprofiles.txt"
    if not path.is_file():
        return set()
    try:
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return set()
    return {
        value.strip().strip('"').casefold()
        for line in lines
        for value in [line.strip()]
        if value and not value.startswith(("#", ";"))
    }


def discover_mo2_profile_candidates(install_root: str | Path,
                                    preferred_profile_name: str | None = None) -> list[dict[str, Any]]:
    """Inspect every usable Wabbajack-created MO2 profile without choosing one."""
    root = Path(install_root).expanduser().resolve()
    profiles_dir = root / "profiles"
    if not profiles_dir.is_dir():
        raise RuntimeError(f"Wabbajack completed but did not create an MO2 profiles folder: {root}")
    candidates: list[dict[str, Any]] = []
    for folder in sorted(profiles_dir.iterdir(), key=lambda path: path.name.casefold()):
        if not folder.is_dir() or not (folder / "modlist.txt").is_file():
            continue
        stats = _profile_modlist_stats(folder)
        candidates.append({"name": folder.name, "dir": str(folder), **stats})
    if not candidates:
        raise RuntimeError(f"Wabbajack completed but no usable MO2 profile/modlist.txt was found: {profiles_dir}")

    candidate_names = {str(item["name"]).casefold() for item in candidates}
    root_references = _other_profile_names(profiles_dir) & candidate_names
    for item in candidates:
        references = _other_profile_names(Path(str(item["dir"]))) & candidate_names
        # MO2 variants place this list either inside the designated primary
        # profile or directly in profiles/. In the latter layout, a single
        # unlisted profile is the only safe primary hint.
        root_primary = bool(root_references) and str(item["name"]).casefold() not in root_references
        item["otherProfiles"] = sorted(references)
        item["primaryProfileHint"] = bool(references) or root_primary
        item["selectionReason"] = (
            "This profile's otherprofiles.txt names another created profile." if references
            else "This profile is not listed as an additional profile in profiles/otherprofiles.txt." if root_primary
            else ""
        )
    preferred = str(preferred_profile_name or "").strip().casefold()
    if preferred:
        for item in candidates:
            if str(item["name"]).casefold() == preferred:
                item["preferredNameMatch"] = True
                item["selectionReason"] = "Exact profile name from Wabbajack metadata."
            else:
                item["preferredNameMatch"] = False
    else:
        for item in candidates:
            item["preferredNameMatch"] = False

    candidates.sort(key=lambda item: (
        not bool(item.get("preferredNameMatch")),
        not bool(item.get("primaryProfileHint")),
        -int(item.get("activeMods", 0)),
        -int(item.get("pluginEntries", 0)),
        str(item.get("name") or "").casefold(),
    ))
    if candidates:
        candidates[0]["recommended"] = True
        for item in candidates[1:]:
            item["recommended"] = False
    return candidates


def select_unambiguous_mo2_profile(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return a profile only when metadata proves the choice is unambiguous."""
    if len(candidates) == 1:
        return candidates[0]
    explicit = [item for item in candidates if item.get("preferredNameMatch")]
    if len(explicit) == 1:
        return explicit[0]
    primary = [item for item in candidates if item.get("primaryProfileHint")]
    if len(primary) == 1:
        return primary[0]
    return None

def safe_filename(value: Any, suffix: str = ".wabbajack") -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(value or "Wabbajack list")).strip(" ._")
    if not text:
        text = "Wabbajack list"
    return text[:120] + suffix


def original_list_filename(item: dict[str, Any]) -> str:
    """Use repository namespace as part of the cache name to avoid title collisions."""
    title = str(item.get("title") or "Wabbajack list").strip()
    namespace = str(item.get("namespacedName") or "").strip()
    if not namespace:
        repository = str(item.get("repositoryName") or "").strip()
        machine = _machine_url(item)
        namespace = f"{repository}_{machine}" if repository or machine else ""
    label = f"{title} - {namespace}" if namespace else title
    return safe_filename(label)


_WABBAJACK_CLI_NAMES = (
    "wabbajack-cli.exe", "wabbajack-cli", "wabbajack-cli.dll",
    "Wabbajack.CLI.exe", "Wabbajack.CLI.dll",
)
_BATCH_CLI_TARGET = re.compile(
    r'"([^"\r\n]*wabbajack[-.]cli\.(?:exe|dll))"|([^\s"]*wabbajack[-.]cli\.(?:exe|dll))',
    re.IGNORECASE,
)


def _wabbajack_batch_targets(batch_file: Path) -> list[Path]:
    """Return the CLI programs that Wabbajack's own wabbajack-cli.bat names.

    The file is only read. Starting it would pass every argument through a
    command shell, and cancelling would stop the shell but not the installer.
    """
    try:
        raw = batch_file.read_bytes()[:65536]
    except OSError:
        return []
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode(locale.getpreferredencoding(False), errors="replace")
    targets: list[Path] = []
    for match in _BATCH_CLI_TARGET.finditer(text):
        value = match.group(1) or match.group(2)
        value = re.sub(r"%~dp0[\\/]?", lambda _match: f"{batch_file.parent}{os.sep}", value, flags=re.IGNORECASE)
        targets.append(batch_file.parent / value)
    return targets


def _wabbajack_folder_candidates(root: Path) -> list[Path]:
    """Return possible CLI programs of one Wabbajack folder, best match first.

    The Wabbajack launcher keeps ``Wabbajack.exe`` and ``wabbajack-cli.bat`` in
    its main folder and the program itself in ``<version>/cli``. The extracted
    release ZIP has the ``cli`` folder directly.
    """
    folders = [root, root / "cli", root / "app" / "cli"]
    versions: list[tuple[tuple[int, ...], Path]] = []
    try:
        for child in root.iterdir():
            if re.fullmatch(r"\d+(?:\.\d+)+", child.name) and child.is_dir():
                versions.append((tuple(int(part) for part in child.name.split(".")), child))
    except OSError:
        pass
    for _version, folder in sorted(versions, reverse=True):
        folders.extend((folder / "cli", folder))
    candidates = [folder / name for folder in folders for name in _WABBAJACK_CLI_NAMES]
    candidates.extend(_wabbajack_batch_targets(root / "wabbajack-cli.bat"))
    return candidates


def resolve_wabbajack_cli(value: str | Path | None = None) -> tuple[list[str], Path]:
    """Find the official CLI program for a selected Wabbajack file or folder.

    Accepts ``Wabbajack.exe``, ``wabbajack-cli.bat``, the CLI program itself or
    the Wabbajack folder. The GUI and the batch file are never started.
    """
    raw = str(value or "").strip().strip('"')
    candidates: list[Path] = []

    def add_file(path: Path) -> None:
        if path.suffix.casefold() in {".bat", ".cmd"}:
            candidates.extend(_wabbajack_batch_targets(path))
            candidates.extend(_wabbajack_folder_candidates(path.parent))
        elif path.name.casefold() == "wabbajack.exe":
            candidates.extend(_wabbajack_folder_candidates(path.parent))
        else:
            candidates.append(path)

    if raw:
        selected = Path(raw).expanduser()
        if selected.is_dir():
            candidates.extend(_wabbajack_folder_candidates(selected))
        elif selected.is_file():
            add_file(selected)
    for name in ("wabbajack-cli.exe", "wabbajack-cli", "Wabbajack.CLI.exe"):
        found = shutil.which(name)
        if found:
            add_file(Path(found))
    for candidate in candidates:
        if not candidate.is_file():
            continue
        if candidate.suffix.casefold() == ".dll":
            dotnet = shutil.which("dotnet")
            if not dotnet:
                continue
            return [dotnet, str(candidate.resolve())], candidate.resolve().parent
        return [str(candidate.resolve())], candidate.resolve().parent
    raise FileNotFoundError(
        "Official Wabbajack CLI not found. Install Wabbajack for it. "
        "If this message stays, start Wabbajack once so that it downloads its program files."
    )


def _registered_wabbajack_files() -> list[Path]:
    """Return the programs that Windows opens .wabbajack files with.

    Wabbajack registers itself for this file type when it starts.
    """
    try:
        import winreg
    except ImportError:
        return []
    found = []
    for name in ("Wabbajack.ModList", "Wabbajack"):
        try:
            command = winreg.QueryValue(winreg.HKEY_CLASSES_ROOT, name + r"\shell\open\command")
        except OSError:
            continue
        match = re.search(r'"([^"]+\.exe)"|^(.+?\.exe)', str(command), re.IGNORECASE)
        if match:
            found.append(Path(os.path.expandvars(match.group(1) or match.group(2))))
    return found


def find_wabbajack() -> Path | None:
    """Find an installed Wabbajack.exe whose CLI is present; nothing is started."""
    folders = []
    for program in _registered_wabbajack_files():
        if re.fullmatch(r"\d+(?:\.\d+)+", program.parent.name):
            # The launcher folder stays valid when Wabbajack updates itself.
            folders.append(program.parent.parent)
        folders.append(program.parent)
    folders.append(Path(os.environ.get("SystemDrive", "C:") + os.sep) / "Wabbajack")
    for folder in folders:
        try:
            program = folder / "Wabbajack.exe"
            if program.is_file() and any(item.is_file() for item in _wabbajack_folder_candidates(folder)):
                return program
        except OSError:
            continue
    return None


def run_official_installer(cli_path: str | Path, wabbajack_file: str | Path,
                           install_root: str | Path, downloads_root: str | Path,
                           progress: Callable[[str], None] | None = None,
                           cancel_event: threading.Event | None = None,
                           preferred_profile_name: str | None = None) -> dict[str, Any]:
    """Run Wabbajack's own CLI installer into an isolated portable MO2 root."""
    command_prefix, working_dir = resolve_wabbajack_cli(cli_path)
    source = Path(wabbajack_file).expanduser().resolve()
    install = Path(install_root).expanduser().resolve()
    downloads = Path(downloads_root).expanduser().resolve()
    if not source.is_file() or source.suffix.casefold() != ".wabbajack":
        raise FileNotFoundError(f"A valid .wabbajack file is required: {source}")
    if install.exists() and any(install.iterdir()):
        raise FileExistsError(f"Temporary Wabbajack installation folder is not empty: {install}")
    install.mkdir(parents=True, exist_ok=True)
    downloads.mkdir(parents=True, exist_ok=True)
    command = command_prefix + [
        "install", "--wabbajack", str(source), "--output", str(install), "--downloads", str(downloads),
    ]
    if progress:
        progress("Starting official Wabbajack CLI installer")
    process = subprocess.Popen(
        command, cwd=str(working_dir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    output_lines: list[str] = []
    output_queue: queue.Queue[str | None] = queue.Queue()
    assert process.stdout is not None

    def _read_output() -> None:
        try:
            for line in process.stdout:
                output_queue.put(line.rstrip("\r\n"))
        finally:
            output_queue.put(None)

    reader = threading.Thread(target=_read_output, name="WabbajackCliOutput", daemon=True)
    reader.start()
    stream_finished = False
    try:
        while not stream_finished or process.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                raise InterruptedError("Wabbajack installation cancelled; temporary files were retained for diagnosis")
            try:
                line = output_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if line is None:
                stream_finished = True
                continue
            if line:
                output_lines.append(line)
                # Large lists name several hundred files, each on several lines.
                if len(output_lines) > 50000:
                    output_lines = output_lines[-50000:]
                if progress:
                    progress(line)
        return_code = process.wait()
        reader.join(timeout=2)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    if return_code != 0:
        from .wabbajack_downloads import ManualDownloadsRequired, manual_download_links
        links = manual_download_links(output_lines)
        if links is not None:
            try:
                install.rmdir()  # only removes the folder if nothing was installed
            except OSError:
                pass
            raise ManualDownloadsRequired(
                f"Wabbajack needs files that must be downloaded by hand into {downloads}.", links,
            )
        tail = "\n".join(output_lines[-30:])
        raise RuntimeError(
            f"Official Wabbajack installer returned exit code {return_code}. "
            "The list may require manual downloads or an unresolved external step. "
            f"Temporary installation was retained at {install}.\n{tail}"
        )
    return installation_result(install, downloads, preferred_profile_name, progress, command_prefix)


def installation_result(
    install: Path, downloads: Path, preferred_profile_name: str | None = None,
    progress: Callable[[str], None] | None = None, command_prefix: list[str] | None = None,
) -> dict[str, Any]:
    """Describe a finished Wabbajack installation and its profiles."""
    candidates = discover_mo2_profile_candidates(install, preferred_profile_name)
    selected_profile = select_unambiguous_mo2_profile(candidates)
    if selected_profile:
        if progress:
            progress(f"Wabbajack installation complete; selected unambiguous MO2 profile: {selected_profile['name']}")
    else:
        if progress:
            progress(f"Wabbajack installation complete; {len(candidates)} MO2 profiles require user selection")
    return {
        "installRoot": str(install), "downloadsRoot": str(downloads),
        "profileName": selected_profile.get("name") if selected_profile else None,
        "profileDir": selected_profile.get("dir") if selected_profile else None,
        "modCountHint": selected_profile.get("activeMods", 0) if selected_profile else None,
        "profileCandidates": candidates,
        "profileSelectionRequired": selected_profile is None,
        "recommendedProfile": next((item.get("name") for item in candidates if item.get("recommended")), None),
        "cli": command_prefix or [],
    }
