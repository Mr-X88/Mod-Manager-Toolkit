"""Dependency-free structural and semantic validation for bundle manifests."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import re
from typing import Any

from . import FORMAT_ID, SCHEMA_VERSION
from .interchange_schema import validate_interchange_schema_v2


class ManifestValidationError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("Manifest validation failed:\n- " + "\n- ".join(errors))


def _is_nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_manifest(manifest: Any) -> dict[str, Any]:
    """Validate a canonical Schema 2 manifest and return it unchanged."""
    errors: list[str] = []
    if not isinstance(manifest, dict):
        raise ManifestValidationError(["root must be a JSON object"])

    if manifest.get("format") != FORMAT_ID:
        errors.append(f"format must be {FORMAT_ID!r}")
    schema_version = manifest.get("schemaVersion")
    if schema_version != SCHEMA_VERSION:
        errors.append(f"schemaVersion must be {SCHEMA_VERSION!r}; Schema 1 packages are not supported")
    schema = manifest.get("interchangeSchema")
    if not isinstance(schema, dict):
        errors.append("Schema 2 manifests must contain the canonical interchangeSchema graph")
        schema = {}
    projection_fields = (
        "mods", "archives", "installVariants", "installations", "profiles",
        "relationships", "plugins", "profileRules", "collections", "sourceMetadata",
    )
    duplicated = [field for field in projection_fields if field in manifest]
    if duplicated:
        errors.append(
            "Top-level manager projections are not permitted in a persisted Schema 2 manifest: "
            + ", ".join(duplicated)
        )

    package = manifest.get("package")
    if not isinstance(package, dict):
        errors.append("package must be an object")
    else:
        for key in ("id", "name", "createdAt"):
            if not _is_nonempty_string(package.get(key)):
                errors.append(f"package.{key} must be a non-empty string")

    game = manifest.get("game")
    if not isinstance(game, dict) or not _is_nonempty_string(game.get("domain")):
        errors.append("game.domain must be a non-empty string")

    source = manifest.get("source")
    allowed_sources = {
        "mo2", "vortex", "manual", "nexus_collection",
        "mo2_collection_installer", "wabbajack", "other"
    }
    if (not isinstance(source, dict)
            or not isinstance(source.get("manager"), str)
            or source.get("manager") not in allowed_sources):
        errors.append(f"source.manager must be one of: {', '.join(sorted(allowed_sources))}")

    mods = schema.get("mods")
    if not isinstance(mods, list):
        errors.append("interchangeSchema.mods must be an array")
        mods = []
    seen_mod_ids: set[str] = set()
    for index, mod in enumerate(mods):
        prefix = f"interchangeSchema.mods[{index}]"
        if not isinstance(mod, dict):
            errors.append(f"{prefix} must be an object")
            continue
        mod_id = mod.get("id")
        if not _is_nonempty_string(mod_id):
            errors.append(f"{prefix}.id must be a non-empty string")
        elif mod_id in seen_mod_ids:
            errors.append(f"{prefix}.id duplicates {mod_id!r}")
        else:
            seen_mod_ids.add(mod_id)
        if not _is_nonempty_string(mod.get("name")):
            errors.append(f"{prefix}.name must be a non-empty string")
        archive = mod.get("archive")
        if archive is not None:
            if not isinstance(archive, dict):
                errors.append(f"{prefix}.archive must be an object or null")
            elif archive.get("fileName") is not None and not _is_nonempty_string(archive["fileName"]):
                errors.append(f"{prefix}.archive.fileName must be a non-empty string when supplied")
            elif archive.get("sha256") is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", str(archive["sha256"])):
                errors.append(f"{prefix}.archive.sha256 must be a 64-character hexadecimal digest")
        dependencies = mod.get("dependencies", [])
        if not isinstance(dependencies, list):
            errors.append(f"{prefix}.dependencies must be an array")
        else:
            for dep_index, dep in enumerate(dependencies):
                if not isinstance(dep, dict) or not _is_nonempty_string(dep.get("modRef")):
                    errors.append(f"{prefix}.dependencies[{dep_index}].modRef must be a non-empty string")

    profiles = schema.get("profiles")
    if not isinstance(profiles, list):
        errors.append("interchangeSchema.profiles must be an array")
        profiles = []
    seen_profile_ids: set[str] = set()
    for index, profile in enumerate(profiles):
        prefix = f"interchangeSchema.profiles[{index}]"
        if not isinstance(profile, dict):
            errors.append(f"{prefix} must be an object")
            continue
        profile_id = profile.get("id")
        if not _is_nonempty_string(profile_id):
            errors.append(f"{prefix}.id must be a non-empty string")
        elif profile_id in seen_profile_ids:
            errors.append(f"{prefix}.id duplicates {profile_id!r}")
        else:
            seen_profile_ids.add(profile_id)
        if not _is_nonempty_string(profile.get("name")):
            errors.append(f"{prefix}.name must be a non-empty string")
        if (not isinstance(profile.get("manager"), str)
                or profile.get("manager") not in {"mo2", "vortex", "neutral"}):
            errors.append(f"{prefix}.manager must be 'mo2', 'vortex' or 'neutral'")
        if "mods" not in profile:
            errors.append(f"{prefix}.mods is required and must be an array")
            continue
        entries = profile.get("mods")
        if not isinstance(entries, list):
            errors.append(f"{prefix}.mods must be an array")
            continue
        for entry_index, entry in enumerate(entries):
            if not isinstance(entry, dict) or not _is_nonempty_string(entry.get("modRef")):
                errors.append(f"{prefix}.mods[{entry_index}].modRef must be a non-empty string")
            elif entry["modRef"] not in seen_mod_ids:
                errors.append(f"{prefix}.mods[{entry_index}] references unknown mod {entry['modRef']!r}")

    # Cross-reference validation is intentionally conservative: dependencies may
    # reference an external/unlisted prerequisite, which is recorded as a missing
    # dependency rather than making the package invalid.
    errors.extend(validate_interchange_schema_v2(manifest))
    if errors:
        raise ManifestValidationError(errors)
    return manifest
