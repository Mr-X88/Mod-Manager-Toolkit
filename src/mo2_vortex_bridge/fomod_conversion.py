"""Loss-minimizing conversion helpers for Vortex and MO2 FOMOD metadata.

Vortex's persisted installerChoices intentionally omit the FOMOD group type and
may contain groups with an empty choices array.  This module combines that
saved choice payload with the exact archive ModuleConfig.xml before producing
an MO2 FOMOD Plus-compatible payload.  It fails closed on missing, duplicate,
ambiguous, or invalid group/option mappings.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import logging
from pathlib import Path
import stat
import zipfile
import xml.etree.ElementTree as ET
from typing import Any


def vortex_choices_fingerprint(value: Any) -> str:
    """Return a stable SHA-256 fingerprint for a Vortex installerChoices payload."""
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _casefold_name(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _xml_local_name(tag: Any) -> str:
    return str(tag or "").rsplit("}", 1)[-1].casefold()


def _direct_child(parent: ET.Element, name: str) -> ET.Element | None:
    wanted = str(name).casefold()
    return next((child for child in list(parent) if _xml_local_name(child.tag) == wanted), None)


def _next_group_key(counts: dict[tuple[str, str], int], step_key: str, group_name: Any) -> tuple[str, str, int]:
    """Identify a group by page heading, group heading and its running number."""
    heading = (step_key, _casefold_name(group_name))
    counts[heading] = counts.get(heading, 0) + 1
    return (*heading, counts[heading])


def _is_optional_name(value: Any) -> bool:
    """FOMOD authors may leave step and group headings empty; Vortex saves ""."""
    return value is None or isinstance(value, str)


def _validate_vortex_choice_payload(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict) or str(value.get("type") or "").casefold() != "fomod":
        return None
    options = value.get("options")
    if not isinstance(options, list) or not options:
        return None
    normalized_steps: list[dict[str, Any]] = []
    for step in options:
        if not isinstance(step, dict) or not _is_optional_name(step.get("name")):
            return None
        groups = step.get("groups")
        if not isinstance(groups, list):
            return None
        normalized_groups: list[dict[str, Any]] = []
        for group in groups:
            if not isinstance(group, dict) or not _is_optional_name(group.get("name")):
                return None
            choices = group.get("choices")
            if not isinstance(choices, list):
                return None
            normalized_choices: list[dict[str, Any]] = []
            for choice in choices:
                if (not isinstance(choice, dict) or not str(choice.get("name") or "").strip()
                        or isinstance(choice.get("idx"), bool) or not isinstance(choice.get("idx"), int)):
                    return None
                normalized_choices.append(deepcopy(choice))
            normalized_groups.append({"name": str(group.get("name") or "").strip(), "choices": normalized_choices})
        normalized_steps.append({"name": str(step.get("name") or "").strip(), "groups": normalized_groups})
    return {"options": normalized_steps}


def _read_module_config_xml(archive_path: Path) -> bytes:
    # Prefer the toolkit's archive abstraction when present so 7z/RAR formats
    # supported by the installed manager adapters are handled as well as ZIP.
    for module_name in (".vortex_archive_installer", ".fomod_reconstruction"):
        try:
            module = __import__(f"mo2_vortex_bridge{module_name}", fromlist=["*"])
        except ImportError:
            continue
        reader = (
            getattr(module, "_read_fomod_module_config", None)
            or getattr(module, "read_fomod_module_config_from_archive", None)
        )
        if callable(reader):
            try:
                try:
                    result = reader(archive_path)
                except TypeError:
                    result = reader(archive_path, logging.getLogger("mvtb.fomod-conversion"))
            except (OSError, RuntimeError, ValueError, TypeError):
                continue
            if isinstance(result, str):
                result = result.encode("utf-8")
            if isinstance(result, bytes) and result:
                return result
    with zipfile.ZipFile(archive_path, "r") as archive:
        matches = []
        for info in archive.infolist():
            parts = [part.casefold() for part in info.filename.replace("\\", "/").split("/") if part]
            if any(parts[index:index + 2] == ["fomod", "moduleconfig.xml"] for index in range(max(0, len(parts) - 1))):
                matches.append(info)
        if len(matches) != 1:
            raise ValueError("archive must contain exactly one fomod/ModuleConfig.xml")
        info = matches[0]
        mode = (info.external_attr >> 16) & 0xFFFF
        if stat.S_ISLNK(mode):
            raise ValueError("ModuleConfig.xml entry is a symbolic link")
        if info.file_size < 1 or info.file_size > 16 * 1024 * 1024:
            raise ValueError("ModuleConfig.xml size is outside the safe parsing limit")
        data = archive.read(info)
        if len(data) != info.file_size:
            raise ValueError("ModuleConfig.xml read size does not match the archive index")
        return data


def convert_vortex_choices_to_mo2_fomod_plus(
    raw_vortex_choices: Any,
    archive_path: str | Path,
    logger: logging.Logger | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Return a validated FOMOD Plus ``steps`` payload and conversion report.

    Saved Vortex group/option names are resolved against the exact archive's
    ModuleConfig.xml. Empty choices are valid when the XML group cardinality
    permits them. Every archive group must be represented by the persisted
    Vortex payload; groups omitted by Vortex are not guessed to be hidden.
    """
    from .fomod_reconstruction import (
        _apply_selected_plugin_flags, groups_in_fomod_plus_order, read_fomod_module_config_identity,
        shared_archive_reader, step_was_hidden)

    validated = _validate_vortex_choice_payload(raw_vortex_choices)
    if validated is None:
        return None, {"status": "skipped", "reason": "vortex_installer_choices_invalid"}

    archive = Path(archive_path).expanduser()
    if archive.is_symlink():
        return None, {"status": "skipped", "reason": "archive_is_symlink"}
    try:
        archive = archive.resolve(strict=True)
        if not archive.is_file():
            return None, {"status": "skipped", "reason": "archive_not_regular_file"}
        identity = read_fomod_module_config_identity(archive, logger)
        if identity.get("moduleConfigIdentityState") != "verified":
            return None, {
                "status": "skipped",
                "reason": str(identity.get("moduleConfigIdentityState") or "module_config_identity_unverified"),
                **{key: value for key, value in identity.items() if key.startswith("moduleConfig")},
            }
        xml_bytes = (shared_archive_reader(archive).read_member(str(identity["moduleConfigPath"]))
                     if identity.get("moduleConfigPath") else _read_module_config_xml(archive))
        if b"<!DOCTYPE" in xml_bytes.upper() or b"<!ENTITY" in xml_bytes.upper():
            return None, {"status": "skipped", "reason": "module_config_contains_forbidden_xml_declaration"}
        from .fomod_xml import parse_fomod_xml_bytes
        root = parse_fomod_xml_bytes(xml_bytes, logger=logger, context=f"{archive.name} ModuleConfig.xml")
    except (OSError, ValueError, RuntimeError, ET.ParseError) as exc:
        reason = str(exc) or type(exc).__name__
        if logger:
            logger.warning("Could not convert Vortex FOMOD choices for %s: %s", archive.name, reason)
        return None, {"status": "skipped", "reason": reason}

    install_steps = _direct_child(root, "installsteps")
    if install_steps is None:
        return None, {"status": "skipped", "reason": "module_config_has_no_install_steps"}

    # Pages may share one heading (Bijin NPCs has eight called "REST"). They are
    # told apart by their groups and, if those are equal as well, by their
    # order. The saved options must exist on the page found that way.
    saved: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    saved_counts: dict[tuple[str, str], int] = {}
    saved_steps: set[str] = set()
    for step in validated["options"]:
        step_key = _casefold_name(step["name"])
        saved_steps.add(step_key)
        for group in step["groups"]:
            saved[_next_group_key(saved_counts, step_key, group["name"])] = deepcopy(group.get("choices") or [])

    plus_steps: list[dict[str, Any]] = []
    matched_groups: set[tuple[str, str, int]] = set()
    archive_counts: dict[tuple[str, str], int] = {}
    archive_group_count = 0
    flags: dict[str, str] = {}
    for step in (node for node in list(install_steps) if _xml_local_name(node.tag) == "installstep"):
        step_name = str(step.attrib.get("name") or "").strip()
        step_key = _casefold_name(step_name)
        if step_key not in saved_steps:
            # A step with no optionalFileGroups still matters for FOMOD
            # execution flags. It is not safe to silently claim full mapping.
            groups_node = _direct_child(step, "optionalfilegroups")
            if groups_node is not None and any(_xml_local_name(g.tag) == "group" for g in list(groups_node)):
                return None, {"status": "skipped", "reason": "archive_step_missing_from_vortex_choices"}
            # Keep the position: FOMOD Plus counts this step as well.
            plus_steps.append({"name": step_name, "groups": []})
            continue
        groups_node = _direct_child(step, "optionalfilegroups")
        result_groups: list[dict[str, Any]] = []
        page = [(group, _next_group_key(archive_counts, step_key, group.attrib.get("name")))
                for group in groups_in_fomod_plus_order(groups_node)]
        hidden = step_was_hidden(step, flags, answered=any(saved.get(key) for _group, key in page))
        if groups_node is not None:
            for group, key in page:
                archive_group_count += 1
                group_name = str(group.attrib.get("name") or "").strip()
                if key not in saved:
                    return None, {"status": "skipped", "reason": "archive_group_missing_from_vortex_choices"}
                choices = [] if hidden else saved[key]
                plugins_node = _direct_child(group, "plugins")
                plugin_nodes = ([] if plugins_node is None else [
                    node for node in list(plugins_node) if _xml_local_name(node.tag) == "plugin"
                ])
                plugin_names: dict[str, list[str]] = {}
                for plugin in plugin_nodes:
                    name = str(plugin.attrib.get("name") or "").strip()
                    if name:
                        plugin_names.setdefault(_casefold_name(name), []).append(name)

                selected: list[str] = []
                for choice in choices:
                    choice_name = str(choice.get("name") or "").strip()
                    candidates = plugin_names.get(_casefold_name(choice_name), [])
                    if len(candidates) != 1:
                        return None, {"status": "skipped", "reason": "saved_option_name_not_unique_in_archive"}
                    if candidates[0] in selected:
                        return None, {"status": "skipped", "reason": "duplicate_saved_option"}
                    selected.append(candidates[0])

                group_type = str(group.attrib.get("type") or "").strip().casefold()
                if group_type == "selectexactlyone" and len(selected) != 1 and not hidden:
                    return None, {"status": "skipped", "reason": "empty_or_invalid_select_exactly_one_group"}
                if group_type == "selectatleastone" and len(selected) < 1 and not hidden:
                    return None, {"status": "skipped", "reason": "empty_select_at_least_one_group"}
                if group_type == "selectatmostone" and len(selected) > 1:
                    return None, {"status": "skipped", "reason": "select_at_most_one_group_has_multiple_selections"}
                if group_type == "selectall" and len(selected) != len(plugin_nodes) and not hidden:
                    return None, {"status": "skipped", "reason": "select_all_group_is_not_fully_selected"}
                if group_type not in {
                    "selectexactlyone", "selectatleastone", "selectatmostone", "selectany", "selectall",
                }:
                    return None, {"status": "skipped", "reason": "archive_group_type_unrecognized"}

                # Vortex normally persists only selected choices. Preserve
                # explicit deselections only when Vortex actually stored them.
                explicit_deselected: list[str] = []
                for raw_choice in choices:
                    if raw_choice.get("selected") is False:
                        explicit_deselected.append(str(raw_choice["name"]).strip())
                result_groups.append({
                    "name": group_name,
                    "plugins": selected,
                    "deselected": list(dict.fromkeys(explicit_deselected)),
                })
                matched_groups.add(key)
                _apply_selected_plugin_flags(plugin_nodes, [
                    name for name in selected if name not in explicit_deselected], flags, set())
        plus_steps.append({"name": step_name, "groups": result_groups})

    if not archive_group_count:
        return None, {"status": "skipped", "reason": "module_config_contains_no_optional_groups"}
    if matched_groups != set(saved):
        return None, {"status": "skipped", "reason": "saved_groups_not_all_present_in_module_config"}
    if not plus_steps:
        return None, {"status": "skipped", "reason": "no_convertible_groups"}

    payload = {"steps": plus_steps}
    report = {
        "status": "converted",
        "format": "mo2-fomod-plus",
        "moduleConfigSha256": identity.get("moduleConfigSha256"),
        "moduleConfigPath": identity.get("moduleConfigPath"),
        "moduleConfigSizeBytes": identity.get("moduleConfigSizeBytes"),
        "archiveFileName": archive.name,
        "archiveSizeBytes": archive.stat().st_size,
        "stepCount": len(plus_steps),
        "groupCount": sum(len(step["groups"]) for step in plus_steps),
        "emptyGroupCount": sum(1 for step in plus_steps for group in step["groups"] if not group["plugins"]),
        "source": "vortex-installerChoices-plus-archive-ModuleConfig.xml",
        # Local freshness provenance: MO2 sidecar metadata may retain this to
        # reject stale conversions, but shareable Collection JSON strips it.
        "sourceInstallerChoicesSha256": vortex_choices_fingerprint(raw_vortex_choices),
    }
    return payload, report
