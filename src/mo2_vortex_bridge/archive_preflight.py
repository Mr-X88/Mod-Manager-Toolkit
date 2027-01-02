"""Shared three-category Archive file Installer preflight model.

The model is deliberately independent of Tk so Profile Transfer and Collections
can render the same summary.
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Iterable

from .source_metadata import is_nexus_url


def installs_from_archive(installer: Any, mod_ref: Any, record: Any = None) -> bool:
    """Tell whether this mod is installed from its archive.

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


def _mod_page_url(item: dict[str, Any], game_domain: Any, nexus_mod_id: Any) -> str | None:
    """Return the page of a mod: the website entered for it, or its Nexus page.

    A mod whose source is set to a website can also have a Nexus ID. The
    website is then the page the user chose for it.
    """
    from .export_sanitization import _portable_url

    source_url = item.get("sourceUrl")
    website = _portable_url(source_url) if isinstance(source_url, str) else None
    if website and str(item.get("sourceKind") or "").strip().casefold() == "website":
        return website
    return _safe_nexus_url(game_domain, nexus_mod_id) or website


def _download_name(value: Any) -> str | None:
    from .download_watch import archive_name

    return archive_name(value)


def watched_items(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the mods whose download can be recognized by its file name."""
    rows = [*plan["categories"]["downloadRequired"], *plan["blockedManual"]]
    return [item for item in rows if item.get("watchDownload")]


def take_downloaded_archive(plan: dict[str, Any], found: dict[str, Any]) -> dict[str, Any] | None:
    """Move a mod whose archive was found to the archives that will be installed."""
    categories, counts = plan["categories"], plan["counts"]
    for key, rows in (("downloadRequired", categories["downloadRequired"]), ("blockedManual", plan["blockedManual"])):
        for item in rows:
            if item.get("watchDownload") and item.get("modRef") == found["modRef"]:
                rows.remove(item)
                item.update(archivePath=found["path"], downloadRequired=False, watchDownload=False,
                            downloadFound=True, sizeDiffers=bool(found.get("sizeDiffers")))
                categories["archiveAvailable"].append(item)
                counts[key] -= 1
                counts["archiveAvailable"] += 1
                counts["installJobs"] = counts["archiveAvailable"] + counts["downloadRequired"]
                plan.setdefault("downloadedArchives", {})[found["modRef"]] = found["path"]
                return item
    return None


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
        mod_page_url = _mod_page_url(item, item.get("gameDomain") or game_domain, nexus_mod_id)
        # MMT can recognize the finished download of these mods by the file name.
        watched = queue_job is not None and local_path is None and _download_name(archive_name) is not None
        from_website = watched and bool(mod_page_url) and not is_nexus_url(mod_page_url)
        common = {
            "modRef": mod_ref or None,
            "name": name,
            "version": version or None,
            "archiveFileName": archive_name or (local_path.name if local_path else None),
            "modPageUrl": mod_page_url,
            "reason": str(item.get("reason") or "") or None,
            "queueJobId": str((queue_job or {}).get("jobId") or "") or None,
        }
        if watched:
            common.update(watchDownload=True, expectedFileSize=(queue_job or {}).get("expectedFileSize"))
        if queue_job is not None and local_path is not None:
            categories["archiveAvailable"].append({**common, "archivePath": str(local_path), "downloadRequired": False})
        elif queue_job is not None and ((nexus_mod_id and nexus_file_id) or from_website):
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
