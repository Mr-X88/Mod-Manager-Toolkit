"""Report the native Vortex support boundary for MMT profile-scoped rules.

MMT deliberately persists these relationships in profile-owned feature data.
Vortex's stock deployment sorter does not currently consume that feature, so
storage must never be reported as native enforcement.
"""
from __future__ import annotations

from typing import Any

PROFILE_RELATIONSHIP_FEATURE_PATH = "features.mmtProfileRelationships"
VORTEX_PROFILE_RULES_UPSTREAM_ISSUE = "https://github.com/Nexus-Mods/Vortex/issues/25208"


def _non_negative_count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def build_profile_rule_enforcement_status(
    order_rule_count: Any,
    relationship_count: Any = 0,
) -> dict[str, Any]:
    """Describe persistence and native enforcement without implying they match.

    This is intentionally a reporting helper only. It does not write rules to
    Vortex's global ``persistent.mods[].rules`` and does not attempt to patch
    or monkey-patch the private native sorter.
    """
    order_count = _non_negative_count(order_rule_count)
    total_count = max(order_count, _non_negative_count(relationship_count))
    if order_count > 0:
        status = "stored_only_stock_sorter_unsupported"
        warning = (
            f"{order_count} profile-scoped Before/After deployment rule(s) were stored under "
            f"{PROFILE_RELATIONSHIP_FEATURE_PATH}, but this Vortex build's stock mod-file sorter "
            "does not read that MMT profile feature. These rules are preserved for MMT export and "
            "future integration, but are NOT enforced by native Vortex deployment. Other profile "
            "relationship metadata is also retained without global rule writes. No global "
            "persistent.mods[].rules entries were created or changed for these MMT relationships. "
            f"Native support is tracked at {VORTEX_PROFILE_RULES_UPSTREAM_ISSUE}."
        )
    elif total_count > 0:
        status = "metadata_only_stock_sorter_unsupported"
        warning = (
            f"{total_count} profile-scoped relationship metadata record(s) were stored under "
            f"{PROFILE_RELATIONSHIP_FEATURE_PATH}. Vortex's stock deployment sorter does not "
            "consume this MMT feature; the data is preserved for MMT round-trips but is not "
            "enforced by native deployment. No global persistent.mods[].rules entries were "
            f"created or changed. Native support is tracked at {VORTEX_PROFILE_RULES_UPSTREAM_ISSUE}."
        )
    else:
        status = "no_profile_relationships"
        warning = ""

    return {
        "profileScopedOrderRulesStored": order_count,
        "profileScopedRelationshipCount": total_count,
        "nativeProfileSorterSupported": False,
        "nativeProfileSorterEnforced": False,
        "profileOrderEnforcementStatus": status,
        "profileRelationshipFeaturePath": PROFILE_RELATIONSHIP_FEATURE_PATH,
        "profileOrderEnforcementWarning": warning,
        "profileOrderEnforcementUpstreamIssue": VORTEX_PROFILE_RULES_UPSTREAM_ISSUE,
    }
