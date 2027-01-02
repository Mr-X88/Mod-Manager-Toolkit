"""Shared formatting helpers for source-manager profile summaries."""
from __future__ import annotations

from typing import Any, Callable


def count_mo2_profile_mods(listed: dict[str, bool], installed: list[str]) -> dict[str, int]:
    """Count the mods of an MO2 profile in the same groups as a Vortex profile.

    ``listed`` has the state of every mod in modlist.txt. An installed mod that
    the list does not name has no state yet; MO2 adds it when it opens the
    profile. MO2 has no Collections.
    """
    states = {name.casefold(): enabled for name, enabled in listed.items()}
    folders = {name.casefold() for name in installed}
    enabled = sum(1 for name in folders if states.get(name) is True)
    disabled = sum(1 for name in folders if states.get(name) is False)
    return {
        "enabledModCount": enabled,
        "collectionModCount": 0,
        "disabledModCount": disabled,
        "unknownModCount": len(folders) - enabled - disabled,
        "uninstalledModCount": len(set(states) - folders),
        "totalModCount": len(folders),
    }


def mo2_profile_labels(profiles: list[dict[str, Any]], translate: Callable[..., str]) -> dict[str, str]:
    """Return the text of every MO2 profile in a source list with its name."""
    return {f"{item['name']} — {format_source_profile_counts(item, translate)}": str(item["name"])
            for item in profiles if item.get("name")}


def format_source_profile_counts(profile: dict[str, Any], translate: Callable[..., str]) -> str:
    """Format the status buckets shared by Profile Transfer and Collections."""
    values = {
        "enabled": profile.get("enabledModCount", profile.get("activeModCount", 0)),
        "collections": profile.get("collectionModCount", 0),
        "disabled": profile.get("disabledModCount", 0),
        "unknown": profile.get("unknownModCount", 0),
        "total": profile.get("totalModCount", 0),
    }
    parts = [translate("source_profile_mod_counts").format(**values)]
    uninstalled = int(profile.get("uninstalledModCount", 0) or 0)
    if uninstalled > 0:
        parts.append(translate("source_uninstalled_count").format(count=uninstalled))
    return " · ".join(parts)
