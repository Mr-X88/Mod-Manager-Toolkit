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
    "dependencies", "profile_membership", "mod_status", "mod_rules", "requires_separators",
    "clean_all_separators", "plugin_order", "loot_userlist", "save_games", "game_settings",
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


def _strip_dependency_metadata(node: Any, *, max_nodes: int = 10000, max_depth: int = 16) -> None:
    """Remove dependency-only fields without touching separate Vortex mod rules or LOOT data."""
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


def _native_requires_only(rules: Any) -> list[dict[str, Any]]:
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


def _native_requires_summaries_only(summaries: Any) -> list[dict[str, Any]]:
    """Keep all native relationship summaries while excluding order rules.

    Kept under its legacy name because callers and extension manifests already
    depend on the helper; recommendations, provisions and incompatibilities
    are native relationships too, even though only hard requires affect the
    initial MO2 priority graph.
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
            for key in ("fileName", "fileMD5", "fileSize"):
                attrs.pop(key, None)
        vortex.pop("archiveId", None)
        if "archiveId" in mod:
            mod["archiveId"] = None
        for download in downloads_list:
            download.clear()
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
        vortex.pop("installerChoices", None)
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
            mod["modRules"] = _native_requires_only(mod.get("modRules"))
        if "modRules" in vortex:
            vortex["modRules"] = _native_requires_only(vortex.get("modRules"))
        if "vortexRuleDependencies" in vortex:
            vortex["vortexRuleDependencies"] = _native_requires_summaries_only(
                vortex.get("vortexRuleDependencies")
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
    "identifiers": True,
    "version": True,
    "categories": True,
    "mod_type": True,
    "source": True,
    "dependencies": True,
    "fomod": True,
    "fomod_archive_check": False,
    "profile_membership": True,
    # New user-facing control. `profile_status` below remains a synchronized
    # compatibility alias for older bundles and integrations.
    "mod_status": True,
    "profile_status": True,
    "mod_rules": True,
    # Native Vortex requires/recommends are intentionally opt-in and separate
    # from the before/after load-order rules controlled by mod_rules.
    "requires_recommends": False,
    "requires_separators": False,
    # Opt-in: native MO2 separator folders are moved to a recoverable backup
    # and their profile rows are removed by the end-of-transfer cleaner.
    "clean_all_separators": False,
    "plugin_order": True,
    "loot_userlist": True,
    "save_games": True,
    "game_settings": True,
    "mod_files": False,
}


def _selection_bool(value: Any, default: bool) -> bool:
    """Parse checkbox values from both native booleans and legacy text bundles.

    In particular, ``bool("off")`` is True in Python. Treating persisted
    checkbox labels as ordinary truthy strings caused disabled options such as
    MO2 separator creation to be enabled accidentally.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().casefold()
    if text in {"1", "true", "yes", "on", "enabled", "checked"}:
        return True
    if text in {"0", "false", "no", "off", "disabled", "unchecked", ""}:
        return False
    return default


def normalize_selection(selection: dict[str, bool] | None) -> dict[str, bool]:
    """Return the current selection shape, migrating legacy profile_status.

    ``mod_status`` is the explicit, bidirectional control for copying enabled /
    disabled state. Older bundles used ``profile_status`` for the same purpose;
    accept that key when the new key is absent and keep both aliases synchronized
    when writing a manifest so older readers remain compatible. String-valued
    checkbox states (``"off"``, ``"false"`` etc.) are parsed explicitly.
    """
    chosen = dict(DEFAULT_SELECTION)
    if selection:
        for key in chosen:
            if key in selection:
                chosen[key] = _selection_bool(selection[key], chosen[key])
        if "mod_status" in selection:
            chosen["mod_status"] = _selection_bool(selection["mod_status"], chosen["mod_status"])
        elif "profile_status" in selection:
            chosen["mod_status"] = _selection_bool(selection["profile_status"], chosen["mod_status"])
    chosen["profile_status"] = chosen["mod_status"]
    # These options are mutually exclusive. Also protect imports from stale or
    # hand-edited bundles that set both controls at once.
    if chosen["requires_separators"]:
        chosen["clean_all_separators"] = False
    return chosen


def mod_status_selected(selection: dict[str, Any] | None) -> bool:
    """Read the activation-state switch from current or legacy bundle metadata."""
    if not isinstance(selection, dict):
        return True
    if "mod_status" in selection:
        return _selection_bool(selection.get("mod_status"), True)
    return _selection_bool(selection.get("profile_status", True), True)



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
    other = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
    extensions = mod.get("extensions") if isinstance(mod.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    provenance = vortex.get("provenance") if isinstance(vortex.get("provenance"), dict) else {}
    identity = {
        "name": mod.get("name"),
        "version": mod.get("version"),
        "archive_filename": archive.get("fileName"),
        "archive_format": archive.get("format"),
        "nexus_mod_id": identifiers.get("nexusModId"),
        "file_id": identifiers.get("nexusFileId"),
        "vortex_mod_id": (identifiers.get("vortexModKey") or other.get("vortexModKey")
                          or vortex.get("vortexModKey") or provenance.get("vortexModKey")),
    }
    return {key: value for key, value in identity.items() if value not in (None, "")}


def _matching_identity_from_vortex_export_mod(mod: dict[str, Any]) -> dict[str, Any]:
    """Capture source identity from the Vortex export shape before selection strips it."""
    identity = {
        "name": mod.get("name"),
        "version": mod.get("version"),
        "archive_filename": mod.get("archiveName"),
        "archive_format": mod.get("archiveFormat"),
        "nexus_mod_id": mod.get("nexusModId"),
        "file_id": mod.get("nexusFileId"),
        # Vortex's mod key is source-instance identity; the target importer
        # never installs it as the destination key.
        "vortex_mod_id": mod.get("id"),
    }
    return {key: value for key, value in identity.items() if value not in (None, "")}


_MATCHING_FIELD_SELECTION = {
    "name": "mod_name",
    "version": "version",
    "archive_filename": "archive",
    "archive_format": "archive",
    "nexus_mod_id": "identifiers",
    "file_id": "identifiers",
    "vortex_mod_id": "identifiers",
}


def _filter_matching_identity(identity: dict[str, Any], chosen: dict[str, bool]) -> dict[str, Any]:
    """Keep only source identity fields whose matching metadata checkbox is enabled."""
    return {
        field: value for field, value in identity.items()
        if field in _MATCHING_FIELD_SELECTION
        and chosen.get(_MATCHING_FIELD_SELECTION[field], True)
        and value not in (None, "")
    }


def _matching_selection_snapshot(chosen: dict[str, bool]) -> dict[str, bool]:
    """Per-record gate used by the shared matcher to suppress placeholder values."""
    return {
        "mod_name": bool(chosen.get("mod_name", True)),
        "version": bool(chosen.get("version", True)),
        "archive": bool(chosen.get("archive", True)),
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
    mods = result.get("mods")
    if not isinstance(mods, list):
        raise ValueError("Export data does not contain a mods list")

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
            mod["name"] = f"Vortex Mod {mod.get('id') or index}"
        if not chosen["archive"]:
            mod["archiveName"] = None
            mod["archiveFormat"] = None
            mod.pop("archiveSha256", None)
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
            mod["modRules"] = _native_requires_only(mod.get("modRules"))
            mod["vortexFileOverrides"] = []
            if "vortexRuleDependencies" in mod:
                mod["vortexRuleDependencies"] = _native_requires_summaries_only(
                    mod.get("vortexRuleDependencies")
                )
        _filter_vortex_mod_metadata(mod, chosen)

    if not chosen["mod_rules"]:
        result["profileRules"] = []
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
                # LOOT userlist/masterlist data is deliberately outside the
                # Vortex/Nexus dependency switch and must remain byte-for-byte
                # structurally unchanged in the manifest.
                if "loot" in str(extension_name).casefold():
                    continue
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
                        extension["modRules"] = _native_requires_only(extension.get("modRules"))
                    if "vortexRuleDependencies" in extension:
                        extension["vortexRuleDependencies"] = _native_requires_summaries_only(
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
        elif not chosen["mod_status"]:
            # Keep the selected profile membership, but do not carry its
            # activation state. Importers interpret None as a disabled target
            # entry rather than silently enabling every mod.
            entries = profile.get("mods") if isinstance(profile.get("mods"), list) else []
            for entry in entries:
                if isinstance(entry, dict):
                    entry["enabled"] = None
        if not chosen["plugin_order"]:
            profile["pluginOrder"] = []
            settings = profile.get("settings") if isinstance(profile.get("settings"), dict) else {}
            settings.pop("loadorderTxt", None)
        profile_extensions = profile.get("extensions") if isinstance(profile.get("extensions"), dict) else {}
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
    if not chosen["loot_userlist"]:
        extensions.pop("loot", None)
    extensions["transferSelection"] = dict(chosen)
    result["extensions"] = extensions

    logger.info("Applied transfer selection to bundle manifest: %s", ", ".join(
        f"{key}={'on' if value else 'off'}" for key, value in chosen.items()
    ))
    if not chosen["profile_membership"]:
        logger.info("Profile membership intentionally omitted; target profile will be created without source mod entries")
    if not chosen["mod_status"]:
        logger.info("Mod activation status intentionally omitted; all selected profile members remain included and will be imported disabled")
    if not chosen["plugin_order"]:
        logger.info("Plugin order intentionally omitted by transfer selection")
    return result
