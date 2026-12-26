"""Shared three-category Archive file Installer preflight model.

The model is deliberately independent of Tk so Profile Transfer and Collections
can render the same summary without changing manager-specific install adapters.
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Iterable


def installs_from_archive(installer: Any, mod_ref: Any, record: Any = None) -> bool:
    """Tell whether the manager's own installer handles this mod.

    ``installer`` is on or off for all mods, or a set with the refs of the
    mods. With a set, the other mods and root mods come from their mod files.
    """
    if not isinstance(installer, (set, frozenset)):
        return bool(installer)
    from .root_injector import is_root_mod

    return str(mod_ref) in installer and not (isinstance(record, dict) and is_root_mod(record))


def _positive_id(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _safe_nexus_url(game_domain: Any, mod_id: Any) -> str | None:
    from .game_identity import normalize_game_domain

    domain = str(normalize_game_domain(game_domain) or "").strip().casefold()  # Vortex: skyrimse
    parsed_mod_id = _positive_id(mod_id)
    if not parsed_mod_id or not re.fullmatch(r"[a-z0-9_-]{1,80}", domain):
        return None
    return f"https://www.nexusmods.com/{domain}/mods/{parsed_mod_id}"


def build_archive_preflight_plan(
    items: Iterable[dict[str, Any]],
    *,
    target_manager: str,
    game_domain: str | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    """Classify every selected source profile member into one of three queues.

    Items not safely assignable to a category are retained in ``blockedManual``.
    Counts always reconcile to ``selectedTotal``; ambiguous local archives are
    never treated as downloadable archives or successful installations.
    """
    categories = {
        "alreadyInstalled": [],
        "archiveAvailable": [],
        "downloadRequired": [],
    }
    blocked: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        mod_ref = str(item.get("modRef") or item.get("id") or "").strip()
        name = str(item.get("name") or item.get("modName") or mod_ref or "Unknown mod").strip()
        version = str(item.get("version") or "").strip()
        archive_name = str(item.get("archiveFileName") or item.get("sourceArchiveFileName") or "").strip()
        queue_job = item.get("queueJob") if isinstance(item.get("queueJob"), dict) else None
        local_path_value = (queue_job or {}).get("archivePath") or item.get("archivePath")
        local_path: Path | None = None
        if local_path_value:
            try:
                candidate = Path(str(local_path_value)).expanduser()
                if not candidate.is_symlink() and candidate.is_file():
                    local_path = candidate.resolve(strict=True)
            except (OSError, RuntimeError, ValueError):
                local_path = None
        nexus_mod_id = _positive_id((queue_job or {}).get("nexusModId") or item.get("nexusModId"))
        nexus_file_id = _positive_id((queue_job or {}).get("nexusFileId") or item.get("nexusFileId"))
        mod_page_url = _safe_nexus_url(game_domain, nexus_mod_id)
        common = {
            "modRef": mod_ref or None,
            "name": name,
            "version": version or None,
            "archiveFileName": archive_name or (local_path.name if local_path else None),
            "modPageUrl": mod_page_url,
            "reason": str(item.get("reason") or "") or None,
            "queueJobId": str((queue_job or {}).get("jobId") or "") or None,
        }
        if queue_job is not None and local_path is not None:
            categories["archiveAvailable"].append({**common, "archivePath": str(local_path), "downloadRequired": False})
        elif queue_job is not None and nexus_mod_id and nexus_file_id:
            categories["downloadRequired"].append({
                **common, "nexusModId": nexus_mod_id, "nexusFileId": nexus_file_id,
                "downloadRequired": True,
            })
        elif item.get("targetInstalled") is True:
            categories["alreadyInstalled"].append(common)
        else:
            reason = common["reason"] or (
                "ambiguous_or_unresolved_archive" if item.get("ambiguous")
                else "no_supported_download_identity"
            )
            blocked.append({**common, "reason": reason})

    counts = {key: len(value) for key, value in categories.items()}
    selected_total = sum(counts.values()) + len(blocked)
    return {
        "enabled": bool(enabled),
        "targetManager": str(target_manager or "").strip(),
        "categories": categories,
        "blockedManual": blocked,
        "counts": {
            **counts,
            "blockedManual": len(blocked),
            "selectedTotal": selected_total,
            "installJobs": counts["archiveAvailable"] + counts["downloadRequired"],
        },
    }
