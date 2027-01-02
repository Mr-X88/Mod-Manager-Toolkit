"""Canonical source-kind helpers shared by the MO2 and Vortex adapters."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from urllib.parse import urlsplit


_UNKNOWN_SOURCES = {"", "unknown", "other", "none", "null", "undefined"}
_WEBSITE_SOURCES = {"website", "web", "external", "url"}
_NEXUS_SOURCES = {"nexus", "nexusmods", "nexus mods"}


def has_positive_nexus_id(value: object) -> bool:
    """Return True only for a positive numeric Nexus ID (0/-1 are sentinels)."""
    if value is None or isinstance(value, bool):
        return False
    try:
        return int(str(value).strip()) > 0
    except (TypeError, ValueError):
        return False


def is_nexus_url(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        host = (urlsplit(value.strip()).hostname or "").casefold()
    except ValueError:
        return False
    return host == "nexusmods.com" or host.endswith(".nexusmods.com")


def chosen_website(attributes: dict) -> str | None:
    """Return the website the user entered for a Vortex mod.

    Such a mod can also have Nexus IDs, and Vortex then keeps the Nexus page in
    ``homepage``. The website is still the source the user chose.
    """
    if str(attributes.get("source") or "").strip().casefold() not in _WEBSITE_SOURCES:
        return None
    for field in ("url", "website", "sourceUrl", "homepage"):
        value = attributes.get(field)
        if isinstance(value, str) and value.strip().startswith(("http://", "https://")) and not is_nexus_url(value):
            return value.strip()
    return None


def normalize_source_kind(
    value: object,
    url: object = None,
    nexus_mod_id: object = None,
    *,
    custom_url: bool = False,
) -> str:
    """Normalize Vortex Source and MO2 repository/custom-URL metadata.

    MO2's repository field may still contain the literal ``Nexus`` for a
    non-Nexus mod. Its active custom website is represented by
    ``url=<address>`` plus ``hasCustomURL=true`` and commonly ``modid=-1``.
    Therefore a non-Nexus custom URL takes precedence over the repository
    label and stale ``unknown``/``other`` Vortex companion metadata.
    """
    raw = str(value or "").strip().casefold()
    website = isinstance(url, str) and url.strip().startswith(("http://", "https://")) and not is_nexus_url(url)
    has_nexus_id = has_positive_nexus_id(nexus_mod_id)

    if custom_url and isinstance(url, str) and url.strip():
        return "website"
    if raw in _WEBSITE_SOURCES:
        return "website"
    if raw in _NEXUS_SOURCES:
        if website and not has_nexus_id:
            return "website"
        return "nexus"
    if website and not has_nexus_id:
        return "website"
    if isinstance(url, str) and url.strip() and is_nexus_url(url):
        return "nexus"
    if has_nexus_id:
        return "nexus"
    if raw in _UNKNOWN_SOURCES:
        return "unknown" if raw != "other" else "other"
    return raw
