"""Safe reader/writer for the portable .mvtb ZIP container."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from . import FORMAT_ID, SCHEMA_VERSION
from .validation import validate_manifest
from .interchange_schema import build_interchange_schema_v2, project_interchange_schema_v2

MAX_MEMBER_SIZE = 512 * 1024 * 1024
MAX_TOTAL_SIZE = 2 * 1024 * 1024 * 1024
MAX_JSON_CONTAINER_SIZE = 3 * MAX_TOTAL_SIZE
_TEXT_CONTAINER_FORMAT = "mvtb-json"
_TEXT_CONTAINER_VERSION = 1


def is_mvtb_json_container(bundle_path: str | Path) -> bool:
    """Return whether a file begins with the supported readable MVTB JSON envelope.

    This is a lightweight format discriminator for the GUI. Full schema and
    SHA-256 verification still happens in :func:`read_bundle_contents` before
    import. It deliberately works with ``.json`` exports as well as ``.mvtb``.
    """
    path = Path(bundle_path)
    try:
        with path.open("rb") as stream:
            prefix = stream.read(4096)
    except OSError:
        return False
    if not prefix.lstrip().startswith(b"{"):
        return False
    try:
        header = prefix.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        return False
    return bool(re.search(
        r'"containerFormat"\s*:\s*"' + re.escape(_TEXT_CONTAINER_FORMAT) + r'"',
        header,
    ))


class BundleError(RuntimeError):
    pass


def _safe_member_name(name: str) -> str:
    normalized = name.replace("\\", "/")
    raw_parts = normalized.split("/")
    path = PurePosixPath(normalized)
    if (path.is_absolute() or normalized.startswith("/")
            or re.match(r"^[A-Za-z]:", normalized)
            or any(part in {"", ".", ".."} for part in raw_parts)):
        raise BundleError(f"Unsafe bundle member path: {name!r}")
    if len(path.parts) == 0:
        raise BundleError("Empty bundle member path")
    return str(path)


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode("utf-8")


def _is_utf8_text(data: bytes) -> bool:
    """Return true for valid UTF-8 payloads that can be stored legibly in JSON."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return "\x00" not in text


def create_bundle(
    output_path: str | Path,
    manifest: dict[str, Any],
    extra_files: dict[str, bytes] | None = None,
    logger: logging.Logger | None = None,
    *, text_format: bool | None = None,
) -> Path:
    """Create an atomic MVTB container in the selected current container format."""
    # Schema 1 is not an accepted input or migration source. Canonicalize
    # source-manager collector data before validation; only the nested Schema 2
    # graph is persisted, never the temporary top-level adapter projections.
    if manifest.get("schemaVersion") != SCHEMA_VERSION:
        raise BundleError(
            f"schemaVersion must be {SCHEMA_VERSION!r}; Schema 1 packages are not supported"
        )
    manifest = build_interchange_schema_v2(manifest)
    manifest["schemaVersion"] = SCHEMA_VERSION
    validate_manifest(manifest)
    output = Path(output_path)
    suffix = output.suffix.casefold()
    if suffix not in {".mvtb", ".json"}:
        raise BundleError("Bundle file extension must be .mvtb or .json")
    if suffix == ".json":
        if text_format is False:
            raise BundleError("A .json profile-data export must use the readable MVTB JSON container.")
        text_format = True
    output.parent.mkdir(parents=True, exist_ok=True)

    members: dict[str, bytes] = {"manifest.json": _json_bytes(manifest)}
    for raw_name, data in (extra_files or {}).items():
        name = _safe_member_name(raw_name)
        if name in members or name == "integrity.json":
            raise BundleError(f"Reserved or duplicate bundle member: {name}")
        if not isinstance(data, bytes):
            raise BundleError(f"Extra file {name!r} must be bytes")
        members[name] = data

    integrity = {
        "algorithm": "sha256",
        "files": {
            name: hashlib.sha256(data).hexdigest()
            for name, data in sorted(members.items())
        },
    }
    members["integrity.json"] = _json_bytes(integrity)

    # When updating an existing package, preserve its container encoding. This
    # keeps post-export metadata edits from silently converting readable JSON
    # packages back into ZIP files.
    if text_format is None and output.is_file():
        try:
            with output.open("rb") as stream:
                text_format = stream.read(1) == b"{"
        except OSError:
            text_format = False
    if text_format is None:
        text_format = False

    fd, temporary_name = tempfile.mkstemp(prefix=f".{output.name}.", suffix=".tmp", dir=output.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        if text_format:
            envelope = {
                "containerFormat": _TEXT_CONTAINER_FORMAT,
                "containerVersion": _TEXT_CONTAINER_VERSION,
                "manifest": manifest,
                "files": {
                    name: ({"encoding": "utf-8", "data": data.decode("utf-8")}
                           if _is_utf8_text(data) else
                           {"encoding": "base64", "data": base64.b64encode(data).decode("ascii")})
                    for name, data in sorted(members.items())
                    if name not in {"manifest.json", "integrity.json"}
                },
                "integrity": {"algorithm": "sha256", "files": integrity["files"]},
            }
            temporary.write_bytes(_json_bytes(envelope))
        else:
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                for name, data in members.items():
                    archive.writestr(name, data)
                    if logger:
                        logger.debug("Bundle member written: %s (%d bytes)", name, len(data))
        temporary.replace(output)
    except Exception:
        temporary.unlink(missing_ok=True)
        if logger:
            logger.exception("Failed to create bundle: %s", output)
        raise
    if logger:
        logger.info("Bundle created: %s (%d members)", output, len(members))
    return output



def _validated_manager_view(manifest: Any) -> dict[str, Any]:
    """Validate persisted Schema 2 and expose temporary manager adapters.

    Schema 1 is rejected before any projection. A flat Schema 2 package from
    the earlier transitional layout is normalized into the canonical graph;
    it is not treated as Schema 1 compatibility.
    """
    if not isinstance(manifest, dict):
        validate_manifest(manifest)
    if manifest.get("schemaVersion") != SCHEMA_VERSION:
        validate_manifest(manifest)
    if isinstance(manifest.get("mods"), list) and isinstance(manifest.get("profiles"), list):
        manifest = build_interchange_schema_v2(manifest)
    validate_manifest(manifest)
    return project_interchange_schema_v2(manifest)


def read_bundle_contents(bundle_path: str | Path) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Read and verify a current-format MVTB package."""
    path = Path(bundle_path)
    if not path.is_file():
        raise BundleError(f"Bundle does not exist: {path}")
    if path.stat().st_size > MAX_JSON_CONTAINER_SIZE:
        raise BundleError("Bundle container exceeds the maximum encoded size limit")
    with path.open("rb") as stream:
        prefix = stream.read(4)
    if prefix[:1] == b"{":
        try:
            envelope = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(envelope, dict) or envelope.get("containerFormat") != _TEXT_CONTAINER_FORMAT:
                raise BundleError("JSON file is not a supported MVTB text container.")
            if envelope.get("containerVersion") != _TEXT_CONTAINER_VERSION:
                raise BundleError(f"Unsupported MVTB JSON container version: {envelope.get('containerVersion')!r}")
            manifest = envelope.get("manifest")
            encoded_files = envelope.get("files")
            integrity = envelope.get("integrity")
            if not isinstance(manifest, dict) or not isinstance(encoded_files, dict) or not isinstance(integrity, dict):
                raise BundleError("MVTB JSON container is missing manifest, files, or integrity data.")
            if integrity.get("algorithm") != "sha256" or not isinstance(integrity.get("files"), dict):
                raise BundleError("Unsupported or malformed MVTB JSON integrity table.")
            members: dict[str, bytes] = {"manifest.json": _json_bytes(manifest)}
            total = len(members["manifest.json"])
            for raw_name, encoded in encoded_files.items():
                name = _safe_member_name(str(raw_name))
                if name in members or name == "integrity.json":
                    raise BundleError(f"Duplicate or reserved MVTB JSON member: {name}")
                if isinstance(encoded, dict):
                    encoding = encoded.get("encoding")
                    payload = encoded.get("data")
                    if not isinstance(payload, str):
                        raise BundleError(f"MVTB JSON member payload is malformed: {name}")
                    if encoding == "utf-8":
                        data = payload.encode("utf-8")
                    elif encoding == "base64":
                        try:
                            data = base64.b64decode(payload, validate=True)
                        except (ValueError, base64.binascii.Error) as exc:
                            raise BundleError(f"Invalid Base64 data for MVTB member: {name}") from exc
                    else:
                        raise BundleError(f"Unsupported MVTB JSON member encoding for {name}: {encoding!r}")
                else:
                    raise BundleError(
                        f"MVTB JSON member must declare its encoding and data: {name}"
                    )
                if len(data) > MAX_MEMBER_SIZE:
                    raise BundleError(f"Bundle member exceeds size limit: {name}")
                total += len(data)
                if total > MAX_TOTAL_SIZE:
                    raise BundleError("Bundle exceeds total uncompressed size limit")
                members[name] = data
            expected_files = integrity["files"]
            for name, expected_hash in expected_files.items():
                safe_name = _safe_member_name(str(name))
                data = members.get(safe_name)
                if data is None:
                    raise BundleError(f"Integrity entry references missing file: {safe_name}")
                if hashlib.sha256(data).hexdigest().lower() != str(expected_hash).lower():
                    raise BundleError(f"SHA-256 mismatch: {safe_name}")
            if set(expected_files) != set(members):
                raise BundleError("MVTB JSON integrity table does not cover exactly all package members.")
            manager_view = _validated_manager_view(manifest)
            return manager_view, {name: data for name, data in members.items() if name != "manifest.json"}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BundleError(f"Bundle contains invalid JSON or encoding: {exc}") from exc
    try:
        with zipfile.ZipFile(path, "r") as archive:
            infos = archive.infolist()
            names: set[str] = set()
            total_size = 0
            for info in infos:
                safe_name = _safe_member_name(info.filename)
                if safe_name in names:
                    raise BundleError(f"Duplicate bundle member: {safe_name}")
                names.add(safe_name)
                if info.file_size < 0 or info.file_size > MAX_MEMBER_SIZE:
                    raise BundleError(f"Bundle member exceeds size limit: {safe_name}")
                total_size += info.file_size
                if total_size > MAX_TOTAL_SIZE:
                    raise BundleError("Bundle exceeds total uncompressed size limit")
            if "manifest.json" not in names or "integrity.json" not in names:
                raise BundleError("Bundle is missing manifest.json or integrity.json")
            manifest = json.loads(archive.read("manifest.json").decode("utf-8-sig"))
            integrity = json.loads(archive.read("integrity.json").decode("utf-8-sig"))
            if integrity.get("algorithm") != "sha256" or not isinstance(integrity.get("files"), dict):
                raise BundleError("Unsupported or malformed integrity.json")
            members = {name: archive.read(name) for name in names if name != "integrity.json"}
            if set(integrity["files"]) != set(members):
                raise BundleError("ZIP bundle integrity table does not cover exactly all package members.")
            for name, expected_hash in integrity["files"].items():
                safe_name = _safe_member_name(name)
                if safe_name not in members:
                    raise BundleError(f"Integrity entry references missing file: {safe_name}")
                if hashlib.sha256(members[safe_name]).hexdigest().lower() != str(expected_hash).lower():
                    raise BundleError(f"SHA-256 mismatch: {safe_name}")
            manager_view = _validated_manager_view(manifest)
            return manager_view, {name: data for name, data in members.items() if name != "manifest.json"}
    except zipfile.BadZipFile as exc:
        raise BundleError(f"Not a valid .mvtb bundle: {path}") from exc


def inspect_bundle(bundle_path: str | Path, logger: logging.Logger | None = None) -> dict[str, Any]:
    """Read and validate the manifest and integrity table without extracting files."""
    path = Path(bundle_path)
    manifest, extras = read_bundle_contents(path)
    members = ["manifest.json", *sorted(extras), "integrity.json"]
    with path.open("rb") as stream:
        is_text = stream.read(1) == b"{"
    result = {
        "path": str(path),
        "format": manifest["format"],
        "schemaVersion": manifest["schemaVersion"],
        "package": manifest["package"],
        "game": manifest["game"],
        "source": manifest["source"],
        "modCount": len(manifest["mods"]),
        "profileCount": len(manifest["profiles"]),
        "members": members,
        "integrity": "verified",
        "container": "json" if is_text else "zip",
    }
    if logger:
        logger.info("Bundle inspected successfully: %s (container=%s)", path, result["container"])
        logger.info("Manifest contains %d mods and %d profiles", result["modCount"], result["profileCount"])
    return result


def validate_bundle(bundle_path: str | Path, logger: logging.Logger | None = None) -> dict[str, Any]:
    return inspect_bundle(bundle_path, logger=logger)
