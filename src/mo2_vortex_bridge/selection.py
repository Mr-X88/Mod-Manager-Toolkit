"""Apply the user's data-selection choices to a Vortex file export."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from copy import deepcopy
from typing import Any
import logging


# Single source of truth for the selectable profile-data categories exposed by
# Profile Transfer, Collections and the standalone Profile Data tools.
SELECTION_METADATA_KEYS = (
    "mod_name", "archive", "identifiers", "version",
    "categories", "mod_type", "source", "fomod",
)
SELECTION_PROFILE_KEYS = (
    # Opt-in: include source-profile entries that are explicitly deactivated.
    # Keep this ahead of Dependencies in both Profile Transfer and Collections.
    "transfer_deactivated_mods", "dependencies", "profile_membership", "mod_status", "mod_rules", "requires_separators",
    "clean_all_separators", "plugin_order", "save_games", "game_settings",
)
SELECTION_UI_GROUPS = (
    ("metadata", SELECTION_METADATA_KEYS),
    ("profile_rules", SELECTION_PROFILE_KEYS),
)

# Vortex/Nexus dependency payload fields. Keep this list in one place so the
# dependency-selection switch removes the same data from Vortex state exports,
# neutral manifests, and preserved round-trip metadata.
# Native Vortex relationship rules are distinct from explicit load-order rules
# (before/after). Keep all of them during a round-trip even when the user
# excludes manual ordering rules: requires, recommends, provides and
# incompatible describe relationships, not MO2 priority.
VORTEX_NATIVE_RELATION_TYPES = frozenset({
    "requires", "required",
    "recommends", "recommend", "recommended",
    "provides",
    "incompatible", "conflict", "conflicts",
})
VORTEX_NATIVE_RELATION_SUMMARY_TYPES = {
    "requires": "required", "required": "required",
    "recommends": "recommended", "recommend": "recommended",
    "recommended": "recommended",
    "provides": "provides",
    "incompatible": "incompatible", "conflict": "incompatible",
    "conflicts": "incompatible",
}


def vortex_native_relation_summary_type(rule_type: Any) -> str | None:
    """Normalize a Vortex relationship type without changing its semantics."""
    kind = str(rule_type or "").strip().casefold()
    return VORTEX_NATIVE_RELATION_SUMMARY_TYPES.get(kind)


DEPENDENCY_METADATA_FIELDS = frozenset({
    "dependencies", "requirements", "moddependencies", "modrequirements",
    "requiredmods", "required", "recommendedmods", "recommended",
    "suggestedmods", "suggesteddependencies", "optionalmods",
    "optionaldependencies", "optional", "incompatiblemods", "conflictingmods",
    "incompatible", "conflicts", "filedependencies", "filerequirements",
    "filedependencyrequirements", "nexusfilerequirements", "nexusmodpagerequirements", "versiondependencies",
    "dlcdependencies", "dependencydefinitions", "dlcdependencydefinitions",
    "mvtbvortexdependencymetadata", "mvtbnexusfilerequirements", "mvtbnexusmodpagerequirements",
    "vortexdependencymetadata", "dependencymetadata",
})


ARCHIVE_SIZE_METADATA_FIELDS = frozenset({"filesize", "archivesizebytes", "sizebytes"})

def _strip_archive_size_metadata(node: Any, *, max_nodes: int = 10000, max_depth: int = 16) -> None:
    """Remove archive byte-size values from nested Vortex source metadata.

    ``calculate_archive_file_size`` is an explicit opt-in for carrying the
    physical archive size. Vortex can repeat that value in raw attributes and
    nested download metadata as well as in the portable ``archive.sizeBytes``
    field, so every representation must be filtered together.
    """
    stack: list[tuple[Any, int]] = [(node, 0)]
    visited: set[int] = set()
    count = 0
    while stack and count < max_nodes:
        current, depth = stack.pop()
        count += 1
        if depth > max_depth or not isinstance(current, (dict, list)):
            continue
        marker = id(current)
        if marker in visited:
            continue
        visited.add(marker)
        if isinstance(current, dict):
            for key in list(current.keys()):
                if isinstance(key, str) and key.casefold() in ARCHIVE_SIZE_METADATA_FIELDS:
                    current.pop(key, None)
                else:
                    child = current.get(key)
                    if isinstance(child, (dict, list)):
                        stack.append((child, depth + 1))
        else:
            for child in current:
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))


def _strip_dependency_metadata(node: Any, *, max_nodes: int = 10000, max_depth: int = 16) -> None:
    """Remove dependency-only fields without touching separate Vortex mod rules."""
    stack: list[tuple[Any, int]] = [(node, 0)]
    visited: set[int] = set()
    count = 0
    while stack and count < max_nodes:
        current, depth = stack.pop()
        count += 1
        if depth > max_depth or not isinstance(current, (dict, list)):
            continue
        marker = id(current)
        if marker in visited:
            continue
        visited.add(marker)
        if isinstance(current, dict):
            for key in list(current.keys()):
                if isinstance(key, str) and key.casefold() in DEPENDENCY_METADATA_FIELDS:
                    current.pop(key, None)
                else:
                    child = current.get(key)
                    if isinstance(child, (dict, list)):
                        stack.append((child, depth + 1))
        else:
            for child in current:
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))



def _is_native_requires_rule(rule: Any) -> bool:
    """Return True for Vortex-native requirements used by the MO2 base sort."""
    if not isinstance(rule, dict):
        return False
    payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
    kind = str(payload.get("type") or rule.get("type") or "").strip().casefold()
    return kind in {"requires", "required"}


def _native_relationship_rules_only(rules: Any) -> list[dict[str, Any]]:
    """Keep every native non-order Vortex relationship rule.

    The historical helper name is retained for compatibility. It must not be
    narrowed to hard requires: doing so loses recommends/provides/incompatible
    relationships on a Vortex -> MO2 -> Vortex round-trip.
    """
    if not isinstance(rules, list):
        return []
    kept: list[dict[str, Any]] = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
        kind = str(payload.get("type") or rule.get("type") or "").strip().casefold()
        if kind in VORTEX_NATIVE_RELATION_TYPES:
            kept.append(rule)
    return kept


def _filter_requires_recommends_rules(rules: Any, *, include: bool) -> list[dict[str, Any]]:
    """Apply the dedicated Requires/Recommends option without losing other native rules."""
    if not isinstance(rules, list):
        return []
    result: list[dict[str, Any]] = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
        kind = str(payload.get("type") or rule.get("type") or "").strip().casefold()
        if not include and kind in {"requires", "required", "recommends", "recommend", "recommended"}:
            continue
        result.append(rule)
    return result


def filter_vortex_mod_rules(rules: Any, selection: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Filter native per-mod rules using the independent ordering and relationship switches.

    ``mod_rules`` controls explicit before/after/file-order rules while retaining
    native relationship rules. ``requires_recommends`` independently controls
    the two optional relationship families. Unknown future rule types remain
    untouched when ordering is enabled.
    """
    chosen = normalize_selection(selection)
    if not isinstance(rules, list):
        return []
    result = (
        _native_relationship_rules_only(rules)
        if not chosen["mod_rules"] else [item for item in rules if isinstance(item, dict)]
    )
    return _filter_requires_recommends_rules(
        result, include=chosen["requires_recommends"],
    )


def _native_relationship_summaries_only(summaries: Any) -> list[dict[str, Any]]:
    """Keep all native relationship summaries while excluding order rules.

    Recommendations, provisions and incompatibilities are native Vortex
    relationships too, even though only hard requires affect the initial MO2
    priority graph.
    """
    if not isinstance(summaries, list):
        return []
    return [
        item for item in summaries
        if isinstance(item, dict)
        and vortex_native_relation_summary_type(
            item.get("type") or item.get("dependencyType")
        ) is not None
    ]


def _filter_requires_recommends_summaries(summaries: Any, *, include: bool) -> list[dict[str, Any]]:
    """Apply the dedicated Requires/Recommends option to compact rule summaries."""
    kept = _native_relationship_summaries_only(summaries)
    if include:
        return kept
    return [
        item for item in kept
        if vortex_native_relation_summary_type(
            item.get("type") or item.get("dependencyType")
        ) not in {"required", "recommended"}
    ]



def _profile_member_enabled_state(entry: dict[str, Any]) -> bool | None:
    enabled = entry.get("enabled")
    if isinstance(enabled, bool):
        return enabled
    # apply_manifest_selection preserves the original state here when the
    # user intentionally omits activation-status transfer. This still lets
    # the membership opt-in distinguish deactivated source mods from unknown.
    source_enabled = entry.get("sourceEnabled")
    return source_enabled if isinstance(source_enabled, bool) else None


def is_deactivated_profile_member(entry: Any) -> bool:
    """Return whether an entry is an explicitly deactivated source-profile member.

    Vortex Collection recommendations are represented as disabled/optional
    members, but they are not deactivated source-profile mods. Synthetic
    ``requires`` rows can, however, carry a real source-profile activation
    state and must remain eligible for the opt-in.
    """
    if not isinstance(entry, dict) or _profile_member_enabled_state(entry) is not False:
        return False
    rule_type = str(entry.get("collectionRuleType") or "").strip().casefold()
    if rule_type in {"recommends", "recommend", "recommended"}:
        return False
    if bool(entry.get("collectionRuleIgnored")):
        return False
    return True

def include_profile_member(
    entry: Any, *, transfer_deactivated: bool = False,
    trusted_active_only: bool = False,
) -> bool:
    """Apply profile-member activation semantics without confusing Collection optionals.

    Enabled entries are always selected. Disabled Collection recommendations
    and ignored rules remain as Collection membership metadata; explicitly
    deactivated source-profile members require the opt-in. Unknown activation
    is accepted only for manifests that explicitly declare active-only data.
    """
    if not isinstance(entry, dict):
        return False
    enabled = _profile_member_enabled_state(entry)
    if enabled is True:
        return True
    if enabled is False:
        if is_deactivated_profile_member(entry):
            return bool(transfer_deactivated)
        return True
    return bool(trusted_active_only and enabled is None)

def _filter_vortex_mod_metadata(mod: dict[str, Any], chosen: dict[str, bool]) -> None:
    """Apply the data-selection switches to Vortex-specific metadata payloads.

    Vortex exports and neutral manifests keep these values in slightly different
    containers. Filter both shapes so hidden metadata cannot leak back into a
    later round-trip after the user has unchecked its category.
    """
    extensions = mod.get("extensions") if isinstance(mod.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    attribute_keys = ["vortexAttributes", "modAttributes"]
    download_keys = ["vortexDownloadMetadata", "downloadMetadata"]

    attrs_list = [mod.get(key) for key in attribute_keys if isinstance(mod.get(key), dict)]
    if isinstance(vortex.get("modAttributes"), dict):
        attrs_list.append(vortex["modAttributes"])
    downloads_list = [mod.get(key) for key in download_keys if isinstance(mod.get(key), dict)]
    if isinstance(vortex.get("downloadMetadata"), dict):
        downloads_list.append(vortex["downloadMetadata"])

    def strip_download_path(download: dict[str, Any], *, identifiers: bool = False,
                            version: bool = False, categories: bool = False,
                            source: bool = False) -> None:
        info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
        meta = info.get("meta") if isinstance(info.get("meta"), dict) else {}
        details = meta.get("details") if isinstance(meta.get("details"), dict) else {}
        installed = download.get("installed") if isinstance(download.get("installed"), dict) else {}
        # Legacy profile/collection exports may still carry the local Vortex
        # key in downloads.files[*].installed.modId. It is never a Nexus ID.
        installed.pop("modId", None)
        installed.pop("mod_id", None)
        if identifiers:
            details.pop("modId", None); details.pop("fileId", None)
            # sourceURI embeds the Nexus game/mod/file identifiers (nxm://...).
            # Do not leave it behind when the user excludes identifiers.
            meta.pop("sourceURI", None)
            nexus = info.get("nexus") if isinstance(info.get("nexus"), dict) else {}
            ids = nexus.get("ids") if isinstance(nexus.get("ids"), dict) else {}
            ids.pop("modId", None); ids.pop("fileId", None)
            if isinstance(nexus.get("ids"), dict) and not nexus["ids"]:
                nexus.pop("ids", None)
            if isinstance(nexus, dict) and not nexus:
                info.pop("nexus", None)
        if version:
            meta.pop("fileVersion", None)
        if categories:
            details.pop("category", None)
        if source:
            details.pop("homepage", None)
            details.pop("url", None)
            meta.pop("sourceURI", None)
            meta.pop("source", None)
            info.pop("source", None)

    if not chosen.get("mod_name", True):
        for attrs in attrs_list:
            attrs.pop("modName", None); attrs.pop("customFileName", None); attrs.pop("name", None)
    if not (chosen.get("mod_name", True) or chosen.get("archive", True)):
        for attrs in attrs_list:
            attrs.pop("logicalFileName", None)
    if not chosen.get("archive", True):
        for attrs in attrs_list:
            for key in (
                "fileName", "fileMD5", "fileSize", "sizeBytes", "archiveSizeBytes",
                "archiveHash", "archiveHashAlgorithm",
            ):
                attrs.pop(key, None)
        vortex.pop("archiveId", None)
        vortex.pop("archiveHash", None)
        vortex.pop("archiveHashAlgorithm", None)
        mod.pop("archiveHash", None)
        mod.pop("archiveHashAlgorithm", None)
        mod.pop("archiveSizeBytes", None)
        if "archiveId" in mod:
            mod["archiveId"] = None
        for download in downloads_list:
            download.clear()
    else:
        if not chosen.get("calculate_archive_file_size", True):
            for attrs in attrs_list:
                _strip_archive_size_metadata(attrs)
            for download in downloads_list:
                _strip_archive_size_metadata(download)
    if not chosen.get("identifiers", True):
        for attrs in attrs_list:
            for key in ("modId", "fileId", "newestFileId"):
                attrs.pop(key, None)
        for download in downloads_list:
            strip_download_path(download, identifiers=True)
    if not chosen.get("version", True):
        for attrs in attrs_list:
            attrs.pop("version", None)
        for download in downloads_list:
            strip_download_path(download, version=True)
    if not chosen.get("source", True):
        for attrs in attrs_list:
            attrs.pop("source", None); attrs.pop("homepage", None); attrs.pop("url", None)
        for download in downloads_list:
            strip_download_path(download, source=True)
    if not chosen.get("categories", True):
        for attrs in attrs_list:
            attrs.pop("category", None)
        for download in downloads_list:
            strip_download_path(download, categories=True)
        vortex["sourceCategoryIds"] = []; vortex["unresolvedCategoryIds"] = []
        if "categoryIds" in mod:
            mod["categoryIds"] = []
        if "unresolvedCategoryIds" in mod:
            mod["unresolvedCategoryIds"] = []
    if not chosen.get("fomod", True):
        for attrs in attrs_list:
            attrs.pop("installerChoices", None)
            attrs.pop("mvtbFomodPlusData", None)
        vortex.pop("installerChoices", None)
        vortex.pop("mvtbFomodPlusData", None)
    if not chosen.get("dependencies", True):
        # Strip every captured dependency field from attribute/download metadata,
        # including fields nested in Vortex modInfo/meta/details containers.
        for attrs in attrs_list:
            _strip_dependency_metadata(attrs)
        for download in downloads_list:
            _strip_dependency_metadata(download)
        _strip_dependency_metadata(vortex)
        vortex.pop("dependenciesKnown", None)
        vortex.pop("dependenciesSourceField", None)
        vortex.pop("dependencyMetadata", None)
        vortex.pop("nexusFileRequirements", None)
        vortex.pop("nexusModPageRequirements", None)
        mod.pop("nexusFileRequirements", None)
        mod.pop("nexusModPageRequirements", None)
        mod.pop("vortexDependencyMetadata", None)
        mod.pop("pluginMasterDependencies", None)
        mod.pop("nexusFileRequirements", None)
    if not chosen.get("mod_status", True):
        if "profileModState" in mod:
            mod["profileModState"] = {}
        vortex["profileModState"] = {}
    if not chosen.get("mod_rules", True):
        # Native requires are always retained as the Vortex -> MO2 base-order
        # input. This switch excludes only the additional before/after rules.
        vortex["fileOverrides"] = []
        if "vortexFileOverrides" in mod:
            mod["vortexFileOverrides"] = []
        if "fileOverrides" in mod:
            mod["fileOverrides"] = []
        if "modRules" in mod:
            mod["modRules"] = filter_vortex_mod_rules(mod.get("modRules"), chosen)
        if "modRules" in vortex:
            vortex["modRules"] = filter_vortex_mod_rules(vortex.get("modRules"), chosen)
        if "vortexRuleDependencies" in vortex:
            vortex["vortexRuleDependencies"] = _native_relationship_summaries_only(
                vortex.get("vortexRuleDependencies")
            )
    # Native Vortex Requires/Recommends are controlled independently from
    # before/after/conflict rules. Apply the same gate to both manifest and
    # legacy export shapes so an unchecked option cannot leak through a round-trip.
    if not chosen.get("requires_recommends", False):
        if "modRules" in mod:
            mod["modRules"] = filter_vortex_mod_rules(mod.get("modRules"), chosen)
        if isinstance(vortex.get("modRules"), list):
            vortex["modRules"] = filter_vortex_mod_rules(vortex.get("modRules"), chosen)
        if isinstance(mod.get("vortexRuleDependencies"), list):
            mod["vortexRuleDependencies"] = _filter_requires_recommends_summaries(
                mod.get("vortexRuleDependencies"), include=False,
            )
        if isinstance(vortex.get("vortexRuleDependencies"), list):
            vortex["vortexRuleDependencies"] = _filter_requires_recommends_summaries(
                vortex.get("vortexRuleDependencies"), include=False,
            )

    if not chosen.get("mod_type", True):
        if "modTypeId" in mod:
            mod["modTypeId"] = None
        if "modTypeName" in mod:
            mod["modTypeName"] = None
        vortex.pop("modTypeId", None); vortex.pop("modTypeName", None)


DEFAULT_SELECTION: dict[str, bool] = {
    "mod_name": True,
    "archive": True,
    # Opt-in: calculate a new physical source archive hash with
    # Wabbajack-compatible xxHash64 when no suitable stored hash is available.
    # Existing source hashes remain included while the Archive parent is on.
    "calculate_archive_file_hash": False,
    # File size is read from filesystem metadata (no archive content scan),
    # so it is inexpensive and enabled by default for matching/export.
    "calculate_archive_file_size": True,
    "identifiers": True,
    "version": True,
    "categories": True,
    "mod_type": True,
    "source": True,
    "transfer_deactivated_mods": False,
    "dependencies": True,
    "fomod": True,
    "fomod_archive_check": False,
    # Convert Vortex saved installerChoices to a verified MO2 FOMOD Plus payload.
    "vortex_fomod_to_mo2_plus": True,
    # Reconstruct missing/invalid FOMOD selection data from the exact archive
    # ModuleConfig.xml and the installed mod directory.
    "reconstruct_fomod": True,
    "profile_membership": True,
    "mod_status": True,
    "mod_rules": True,
    # Native Vortex requires/recommends are intentionally opt-in and separate
    # from the before/after load-order rules controlled by mod_rules.
    "requires_recommends": False,
    "requires_separators": False,
    # Opt-in: native MO2 separator folders are moved to a recoverable backup
    # and their profile rows are removed by the end-of-transfer cleaner.
    "clean_all_separators": False,
    "plugin_order": True,
    "save_games": True,
    "game_settings": True,
    "mod_files": False,
}


def normalize_selection(selection: dict[str, bool] | None) -> dict[str, bool]:
    """Return the canonical selection shape using native JSON booleans only."""
    chosen = dict(DEFAULT_SELECTION)
    if isinstance(selection, dict):
        for key, default in DEFAULT_SELECTION.items():
            value = selection.get(key)
            if isinstance(value, bool):
                chosen[key] = value
            elif isinstance(value, str):
                normalized = value.strip().casefold()
                if normalized in {"1", "true", "yes", "on", "enabled"}:
                    chosen[key] = True
                elif normalized in {"0", "false", "no", "off", "disabled"}:
                    chosen[key] = False
    # These options are mutually exclusive. Also protect imports from
    # hand-edited current-format bundles that set both controls at once.
    if chosen["requires_separators"]:
        chosen["clean_all_separators"] = False
    return chosen


def mod_status_selected(selection: dict[str, Any] | None) -> bool:
    """Read the canonical activation-state switch from current bundle metadata."""
    if not isinstance(selection, dict):
        return True
    value = selection.get("mod_status", True)
    return value if isinstance(value, bool) else True


def source_manifest_is_trusted_active_only(
    manifest: dict[str, Any], profile: dict[str, Any] | None = None,
) -> bool:
    """Return True only when the package producer explicitly proves active-only membership.

    This allows ``enabled=None`` when the user deliberately excluded activation
    status after the source exporter had already filtered the active profile.
    Older/third-party bundles without that provenance must provide enabled=True.
    """
    extensions = manifest.get("extensions") if isinstance(manifest.get("extensions"), dict) else {}
    desktop_gui = extensions.get("desktopGui") if isinstance(extensions.get("desktopGui"), dict) else {}
    if desktop_gui.get("activeOnly") is True:
        return True
    selected_profile = profile if isinstance(profile, dict) else None
    if selected_profile is None:
        profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
        selected_profile = next((item for item in profiles if isinstance(item, dict)), None)
    profile_extensions = selected_profile.get("extensions") if isinstance(selected_profile, dict) and isinstance(selected_profile.get("extensions"), dict) else {}
    bridge = profile_extensions.get("transferBridge") if isinstance(profile_extensions.get("transferBridge"), dict) else {}
    return bridge.get("sourceProfileActiveOnly") is True

def _matching_identity_from_manifest_mod(mod: dict[str, Any]) -> dict[str, Any]:
    """Capture source identity for matching without making it transfer metadata."""
    archive = mod.get("archive") if isinstance(mod.get("archive"), dict) else {}
    identifiers = mod.get("identifiers") if isinstance(mod.get("identifiers"), dict) else {}
    extensions = mod.get("extensions") if isinstance(mod.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    archive_hash = archive.get("hash")
    identity = {
        "name": mod.get("name"),
        "version": mod.get("version"),
        "archive_filename": archive.get("fileName"),
        "archive_format": archive.get("format"),
        "archive_hash": archive_hash,
        "archive_file_size": archive.get("sizeBytes"),
        "nexus_mod_id": identifiers.get("nexusModId"),
        "file_id": identifiers.get("nexusFileId"),
    }
    return {key: value for key, value in identity.items() if value not in (None, "")}


def _matching_identity_from_vortex_export_mod(mod: dict[str, Any]) -> dict[str, Any]:
    """Capture source identity from the Vortex export shape before selection strips it."""
    identity = {
        "name": mod.get("name"),
        "version": mod.get("version"),
        "archive_filename": mod.get("archiveName"),
        "archive_format": mod.get("archiveFormat"),
        "archive_hash": mod.get("archiveHash"),
        "archive_file_size": mod.get("archiveSizeBytes"),
        "nexus_mod_id": mod.get("nexusModId"),
        "file_id": mod.get("nexusFileId"),
    }
    return {key: value for key, value in identity.items() if value not in (None, "")}


_MATCHING_FIELD_SELECTION = {
    "name": "mod_name",
    "version": "version",
    "archive_filename": "archive",
    "archive_format": "archive",
    "nexus_mod_id": "identifiers",
    "file_id": "identifiers",
}


def _filter_matching_identity(identity: dict[str, Any], chosen: dict[str, bool]) -> dict[str, Any]:
    """Keep only source identity fields whose own Mod metadata checkbox is enabled."""
    result: dict[str, Any] = {}
    for field, value in identity.items():
        if value in (None, ""):
            continue
        if field in {"archive_hash"}:
            enabled = chosen.get("archive", True)
        elif field == "archive_file_size":
            enabled = chosen.get("archive", True) and chosen.get("calculate_archive_file_size", True)
        else:
            category = _MATCHING_FIELD_SELECTION.get(field)
            enabled = bool(category and chosen.get(category, True))
        if enabled:
            result[field] = value
    return result


def _matching_selection_snapshot(chosen: dict[str, bool]) -> dict[str, bool]:
    """Per-record gate used by the shared matcher to suppress placeholder values."""
    return {
        "mod_name": bool(chosen.get("mod_name", True)),
        "version": bool(chosen.get("version", True)),
        "archive": bool(chosen.get("archive", True)),
        "calculate_archive_file_size": bool(
            chosen.get("archive", True) and chosen.get("calculate_archive_file_size", True)
        ),
        "identifiers": bool(chosen.get("identifiers", True)),
    }


def filter_vortex_metadata_payload(
    mod_attributes: dict[str, Any] | None,
    download_metadata: dict[str, Any] | None,
    selection: dict[str, bool] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return checkbox-filtered copies of preserved Vortex metadata dictionaries.

    This is also used at the final MO2 metadata writer so a legacy or manually
    supplied manifest cannot bypass the UI's data-selection controls.
    """
    wrapper = {"extensions": {"vortex": {
        "modAttributes": deepcopy(mod_attributes) if isinstance(mod_attributes, dict) else {},
        "downloadMetadata": deepcopy(download_metadata) if isinstance(download_metadata, dict) else {},
    }}}
    _filter_vortex_mod_metadata(wrapper, normalize_selection(selection))
    vortex = wrapper["extensions"]["vortex"]
    attrs = vortex.get("modAttributes") if isinstance(vortex.get("modAttributes"), dict) else {}
    download = vortex.get("downloadMetadata") if isinstance(vortex.get("downloadMetadata"), dict) else {}
    return attrs, download



def _filter_mmt_profile_relationship_feature(profile_features: Any, include: bool) -> dict[str, Any]:
    """Preserve MMT profile-scoped Vortex relationships only when rule transfer is selected."""
    features = deepcopy(profile_features) if isinstance(profile_features, dict) else {}
    if not include:
        features.pop("mmtProfileRelationships", None)
    return features

def apply_export_selection(
    export_data: dict[str, Any],
    selection: dict[str, bool] | None,
    logger: logging.Logger,
    *,
    preserve_matching_identity: bool = False,
) -> dict[str, Any]:
    """Return a filtered deep copy; the source snapshot and original export stay untouched.

    ``preserve_matching_identity`` is for Profile Transfer only. Its compact
    sidecar lets configured matching use source identity even when a metadata
    checkbox is off. The sidecar is never copied to destination metadata.
    """
    chosen = normalize_selection(selection)
    if not chosen["fomod"]:
        chosen["fomod_archive_check"] = False

    result = deepcopy(export_data)
    # Persist the selected option with the export snapshot so the neutral
    # manifest builder can distinguish explicitly deactivated rows that were
    # intentionally included from disabled rows that should be omitted.
    result["transferSelection"] = dict(chosen)
    mods = result.get("mods")
    if not isinstance(mods, list):
        raise ValueError("Export data does not contain a mods list")
    if not chosen["transfer_deactivated_mods"]:
        before_count = len(mods)
        mods = [
            mod for mod in mods
            if not is_deactivated_profile_member(mod)
        ]
        result["mods"] = mods
        if before_count != len(mods):
            logger.info(
                "Excluded explicitly deactivated Vortex profile members because Transfer Deactivated Mods is off: %d",
                before_count - len(mods),
            )

    for index, mod in enumerate(mods, start=1):
        if not isinstance(mod, dict):
            continue
        if preserve_matching_identity:
            mod["_mvtbMatchingIdentity"] = _filter_matching_identity(
                _matching_identity_from_vortex_export_mod(mod), chosen,
            )
            mod["_mvtbMatchingSelection"] = _matching_selection_snapshot(chosen)
        else:
            mod.pop("_mvtbMatchingIdentity", None)
            mod.pop("_mvtbMatchingSelection", None)
        if not chosen["mod_name"]:
            mod["name"] = f"Vortex Mod {index}"
        if not chosen["archive"]:
            mod["archiveName"] = None
            mod["archiveFormat"] = None
            mod.pop("archiveHash", None)
            mod.pop("archiveHashAlgorithm", None)
            mod.pop("archiveSha256", None)
            mod.pop("archiveSizeBytes", None)
        elif not chosen.get("calculate_archive_file_size", True):
            mod.pop("archiveSizeBytes", None)
        if not chosen["identifiers"]:
            mod["nexusModId"] = None
            mod["nexusFileId"] = None
        if not chosen["version"]:
            mod["version"] = None
        if not chosen["categories"]:
            mod["categoryId"] = None
            mod["categoryIds"] = []
            mod["categoryRecords"] = []
            mod["unresolvedCategoryIds"] = []
            mod["categoryName"] = None
        if not chosen["mod_type"]:
            mod["modTypeId"] = None
            mod["modTypeName"] = None
        if not chosen["source"]:
            mod["source"] = None
            mod["sourceUrl"] = None
        if not chosen["dependencies"]:
            mod["dependencies"] = []
            mod.pop("dependenciesKnown", None)
            mod.pop("dependenciesSourceField", None)
        if not chosen["fomod"]:
            mod["fomod"] = None
        if not chosen["mod_status"]:
            mod["enabled"] = None
            mod["profileRawState"] = None
        if not chosen["mod_rules"]:
            # Keep native requires for the hierarchical MO2 base sort; omit
            # explicit before/after and other Vortex mod-rule records.
            mod["modRules"] = _native_relationship_rules_only(mod.get("modRules"))
            mod["vortexFileOverrides"] = []
            if "vortexRuleDependencies" in mod:
                mod["vortexRuleDependencies"] = _native_relationship_summaries_only(
                    mod.get("vortexRuleDependencies")
                )
        _filter_vortex_mod_metadata(mod, chosen)

    source_profile = result.get("profile") if isinstance(result.get("profile"), dict) else None
    if source_profile is not None and isinstance(source_profile.get("features"), dict):
        source_profile["features"] = _filter_mmt_profile_relationship_feature(
            source_profile.get("features"), chosen["mod_rules"],
        )
    if not chosen["mod_rules"]:
        result["profileRules"] = []
    export_settings = result.get("settings") if isinstance(result.get("settings"), dict) else None
    if export_settings is not None:
        if not chosen["mod_rules"]:
            export_settings["conflictRules"] = []
            export_settings["loadOrderRules"] = []
        if not chosen["game_settings"]:
            export_settings["iniTweaks"] = []
        if not chosen["plugin_order"]:
            export_settings.pop("loadorderTxt", None)
    if not chosen["plugin_order"]:
        result["pluginOrder"] = []
    if not chosen["fomod"]:
        logger.info("FOMOD/installer selections intentionally omitted; archive verification was skipped")
    elif not chosen["fomod_archive_check"]:
        logger.info("FOMOD archive folder check is disabled; saved Vortex installerChoices are still read")

    result["transferSelection"] = dict(chosen)
    logger.info("Applied transfer data selection: %s", ", ".join(
        f"{key}={'on' if value else 'off'}" for key, value in chosen.items()
    ))
    if not chosen["dependencies"]:
        logger.info("Dependency records intentionally omitted by user selection")
    if not chosen["plugin_order"]:
        logger.info("Plugin order intentionally omitted by user selection")
    return result


def apply_manifest_selection(
    manifest: dict[str, Any],
    selection: dict[str, bool] | None,
    logger: logging.Logger,
    *,
    preserve_matching_identity: bool = False,
) -> dict[str, Any]:
    """Apply the shared UI selection to a manager-neutral bundle manifest.

    The returned manifest is a deep copy. ``enabled=None`` represents profile
    membership whose activation state was deliberately not transferred;
    importers should keep the entry but leave it disabled.
    """
    chosen = normalize_selection(selection)
    if not chosen["fomod"]:
        chosen["fomod_archive_check"] = False

    result = deepcopy(manifest)
    source_manager = str((result.get("source") or {}).get("manager") or "manager").upper()
    mods = result.get("mods") if isinstance(result.get("mods"), list) else []
    for index, mod in enumerate(mods, start=1):
        if not isinstance(mod, dict):
            continue
        extensions = mod.get("extensions") if isinstance(mod.get("extensions"), dict) else {}
        bridge = extensions.get("transferBridge") if isinstance(extensions.get("transferBridge"), dict) else {}
        extensions = deepcopy(extensions)
        bridge = deepcopy(bridge)
        if preserve_matching_identity:
            identity = bridge.get("matchingIdentity") if isinstance(bridge.get("matchingIdentity"), dict) else None
            if identity is None:
                identity = _matching_identity_from_manifest_mod(mod)
            bridge["matchingIdentity"] = _filter_matching_identity(identity, chosen)
            bridge["matchingSelection"] = _matching_selection_snapshot(chosen)
        else:
            # Never let an untrusted/stale private snapshot bypass the current
            # UI checkboxes in non-Profile-Transfer operations.
            bridge.pop("matchingIdentity", None)
            bridge.pop("matchingSelection", None)
        if bridge:
            extensions["transferBridge"] = bridge
        else:
            extensions.pop("transferBridge", None)
        if extensions:
            mod["extensions"] = extensions
        else:
            mod.pop("extensions", None)
        mod_id = str(mod.get("id") or index)
        if not chosen["mod_name"]:
            mod["name"] = f"{source_manager} Mod {mod_id}"
        if not chosen["archive"]:
            mod["archive"] = None
        else:
            archive_record = mod.get("archive") if isinstance(mod.get("archive"), dict) else None
            if archive_record is not None:
                if not chosen.get("calculate_archive_file_size", True):
                    archive_record.pop("sizeBytes", None)
        if not chosen["identifiers"]:
            mod["identifiers"] = {"nexusModId": None, "nexusFileId": None, "other": {}}
        if not chosen["version"]:
            mod["version"] = None
        if not chosen["categories"]:
            mod["categories"] = []
        if not chosen["mod_type"]:
            mod["modType"] = None
        if not chosen["source"]:
            mod["source"] = None
        if not chosen["dependencies"]:
            mod.pop("pluginMasterDependencies", None)
            mod.pop("nexusFileRequirements", None)
            mod.pop("nexusModPageRequirements", None)
            mod.pop("vortexDependencyMetadata", None)
            for key in list(mod.keys()):
                if isinstance(key, str) and key.casefold() in DEPENDENCY_METADATA_FIELDS:
                    mod.pop(key, None)
            mod["dependencies"] = []
            extensions = mod.get("extensions") if isinstance(mod.get("extensions"), dict) else {}
            for extension_name, extension in extensions.items():
                if isinstance(extension, dict):
                    extension.pop("dependenciesKnown", None)
                    extension.pop("dependenciesSourceField", None)
                    extension.pop("dependencyMetadata", None)
                    extension.pop("nexusFileRequirements", None)
                    extension.pop("nexusModPageRequirements", None)
                    _strip_dependency_metadata(extension)
        if not chosen["fomod"]:
            mod["fomod"] = None
        if not chosen["mod_rules"]:
            extensions = mod.get("extensions") if isinstance(mod.get("extensions"), dict) else {}
            for extension in extensions.values():
                if isinstance(extension, dict):
                    if "modRules" in extension:
                        extension["modRules"] = _native_relationship_rules_only(extension.get("modRules"))
                    if "vortexRuleDependencies" in extension:
                        extension["vortexRuleDependencies"] = _native_relationship_summaries_only(
                            extension.get("vortexRuleDependencies")
                        )
                    if "fileOverrides" in extension:
                        extension["fileOverrides"] = []
            mod["fileOverrides"] = []
        _filter_vortex_mod_metadata(mod, chosen)

    profiles = result.get("profiles") if isinstance(result.get("profiles"), list) else []
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        if not chosen["profile_membership"]:
            profile["mods"] = []
        else:
            entries = profile.get("mods") if isinstance(profile.get("mods"), list) else []
            if not chosen["transfer_deactivated_mods"]:
                # Explicitly deactivated profile members are not transferred
                # unless the opt-in is selected. Collection requires/recommends
                # are not source-profile activation states and remain available.
                before_count = len(entries)
                entries = [
                    entry for entry in entries
                    if not is_deactivated_profile_member(entry)
                ]
                profile["mods"] = entries
                removed = before_count - len(entries)
                if removed:
                    logger.info(
                        "Omitted explicitly deactivated source-profile members because Transfer Deactivated Mods is off: %d",
                        removed,
                    )
            if not chosen["mod_status"]:
                # Keep the selected profile membership, but do not carry its
                # activation state. Importers interpret None as a disabled target
                # entry rather than silently enabling every mod.
                for entry in entries:
                    if isinstance(entry, dict):
                        original_enabled = entry.get("enabled")
                        if isinstance(original_enabled, bool):
                            entry["sourceEnabled"] = original_enabled
                        entry["enabled"] = None
        profile_settings = profile.get("settings") if isinstance(profile.get("settings"), dict) else {}
        if not chosen["mod_rules"]:
            profile_settings["conflictRules"] = []
            profile_settings["loadOrderRules"] = []
        if not chosen["game_settings"]:
            profile_settings["iniTweaks"] = []
        if not chosen["plugin_order"]:
            profile["pluginOrder"] = []
            profile_settings.pop("loadorderTxt", None)
        profile_extensions = profile.get("extensions") if isinstance(profile.get("extensions"), dict) else {}
        vortex_profile_extension = profile_extensions.get("vortex") if isinstance(profile_extensions.get("vortex"), dict) else None
        if vortex_profile_extension is not None and isinstance(vortex_profile_extension.get("features"), dict):
            vortex_profile_extension["features"] = _filter_mmt_profile_relationship_feature(
                vortex_profile_extension.get("features"), chosen["mod_rules"],
            )
        bridge = profile_extensions.get("transferBridge") if isinstance(profile_extensions.get("transferBridge"), dict) else {}
        profile_data = bridge.get("profileData") if isinstance(bridge.get("profileData"), dict) else None
        if profile_data is not None:
            if not chosen["save_games"]:
                profile_data["localSaves"] = False
                profile_data["saveFiles"] = []
            if not chosen["game_settings"]:
                profile_data["localSettings"] = False
                profile_data["gameSettingsFiles"] = []
            if not chosen["plugin_order"]:
                profile_data["pluginOrderFiles"] = []
            if not chosen["profile_membership"]:
                profile_data["mo2PriorityFiles"] = []
                profile_data["mo2PrioritySnapshotId"] = None
        if not chosen["mod_rules"]:
            extensions = profile.get("extensions") if isinstance(profile.get("extensions"), dict) else {}
            vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else None
            if vortex is not None:
                vortex["rules"] = []

    extensions = result.get("extensions") if isinstance(result.get("extensions"), dict) else {}
    # Collection-level native modRules are a second storage location, separate
    # from each mod's extensions.vortex.modRules. Keep their filtering aligned
    # with the same Requires/Recommends checkbox. Collection membership rules
    # (extensions.vortexCollection.rules) are intentionally untouched: they
    # define which mods belong to the Collection, not native mod relationships.
    collection_extension = extensions.get("vortexCollection")
    if isinstance(collection_extension, dict):
        if isinstance(collection_extension.get("nativeModRules"), list):
            collection_extension["nativeModRules"] = filter_vortex_mod_rules(
                collection_extension.get("nativeModRules"), chosen,
            )
        native_collection = collection_extension.get("nativeCollection")
        if isinstance(native_collection, dict) and isinstance(native_collection.get("modRules"), list):
            native_collection["modRules"] = filter_vortex_mod_rules(
                native_collection.get("modRules"), chosen,
            )
    # Old packages may still contain this retired optional extension. It is
    # deliberately discarded without parsing or restoring its contents.
    extensions.pop("loot", None)
    extensions["transferSelection"] = dict(chosen)
    result["extensions"] = extensions

    logger.info("Applied transfer selection to bundle manifest: %s", ", ".join(
        f"{key}={'on' if value else 'off'}" for key, value in chosen.items()
    ))
    if not chosen["profile_membership"]:
        logger.info("Profile membership intentionally omitted; target profile will be created without source mod entries")
    if not chosen["transfer_deactivated_mods"]:
        logger.info("Explicitly deactivated source-profile members were excluded from the transfer")
    if not chosen["mod_status"]:
        logger.info("Mod activation status intentionally omitted; all selected profile members remain included and will be imported disabled")
    if not chosen["plugin_order"]:
        logger.info("Plugin order intentionally omitted by transfer selection")
    return result
