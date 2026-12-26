"""Shared formatting helpers for source-manager profile summaries."""
from __future__ import annotations

from typing import Any, Callable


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
