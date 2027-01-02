"""Turn saved FOMOD selections into the form Vortex uses, checked against the archive."""
from __future__ import annotations

import logging
from pathlib import Path, PurePosixPath
import re
import subprocess
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

from .fomod_xml import parse_fomod_xml_bytes
from .worker_runtime import OperationCancelled

_MAX_FOMOD_MODULE_CONFIG_BYTES = 8 * 1024 * 1024
_ARCHIVE_READER_TIMEOUT_SECONDS = 30


def _is_module_config_member(name: str) -> bool:
    normalized = str(name or "").replace("\\", "/").strip()
    if not normalized or normalized.endswith("/"):
        return False
    parts = [part for part in normalized.strip("/").split("/") if part]
    if len(parts) < 2 or parts[-1].casefold() != "moduleconfig.xml" or parts[-2].casefold() != "fomod":
        return False
    path = PurePosixPath(normalized)
    return not path.is_absolute() and all(part not in {".", ".."} for part in parts)


def _read_fomod_module_config(archive_path: Path) -> bytes:
    """Read exactly one FOMOD ModuleConfig.xml without extracting archive paths."""
    from .fomod_reconstruction import read_shared_module_config
    try:
        return read_shared_module_config(archive_path)
    except OperationCancelled:
        raise
    except RuntimeError:
        pass  # the common reader could not decide; read the archive directly
    suffix = archive_path.suffix.casefold()
    if suffix in {".zip", ".zipx"} or zipfile.is_zipfile(archive_path):
        with zipfile.ZipFile(archive_path, "r") as archive:
            matches = [item for item in archive.infolist() if _is_module_config_member(item.filename) and not item.is_dir()]
            if len(matches) != 1:
                raise ValueError("archive_has_no_unique_fomod_module_config")
            info = matches[0]
            if info.flag_bits & 0x1:
                raise ValueError("fomod_module_config_is_encrypted")
            if info.file_size < 1 or info.file_size > _MAX_FOMOD_MODULE_CONFIG_BYTES:
                raise ValueError("fomod_module_config_size_is_invalid")
            data = archive.read(info)
            if len(data) > _MAX_FOMOD_MODULE_CONFIG_BYTES:
                raise ValueError("fomod_module_config_exceeds_size_limit")
            return data

    if suffix not in {".7z", ".rar"}:
        raise ValueError(f"unsupported_fomod_archive_format:{suffix or 'none'}")

    from .vortex_files import (
        _archive_entry_is_fomod_module_config, _external_archive_readers,
        _parse_seven_zip_listing, _run_archive_reader,
    )

    last_error = "archive_reader_unavailable"
    for reader_name, executable in _external_archive_readers(suffix):
        try:
            if reader_name == "7zip":
                listing = _run_archive_reader(
                    [executable, "l", "-slt", "-sccUTF-8", str(archive_path)], capture_output=True,
                    text=True, encoding="utf-8", errors="replace", timeout=_ARCHIVE_READER_TIMEOUT_SECONDS, check=False,
                )
                if listing.returncode != 0:
                    last_error = f"archive_reader_list_failed:{listing.returncode}"
                    continue
                matches = [entry.get("Path", "") for entry in _parse_seven_zip_listing(listing.stdout)
                           if _archive_entry_is_fomod_module_config(entry.get("Path", ""),
                               is_directory=entry.get("Folder", "-").strip() == "+")]
            elif reader_name == "bsdtar":
                listing = _run_archive_reader(
                    [executable, "-tf", str(archive_path)], capture_output=True, text=True,
                    errors="replace", timeout=_ARCHIVE_READER_TIMEOUT_SECONDS, check=False,
                )
                if listing.returncode != 0:
                    last_error = f"archive_reader_list_failed:{listing.returncode}"
                    continue
                matches = [line.strip() for line in listing.stdout.splitlines()
                           if _archive_entry_is_fomod_module_config(line.strip())]
            else:
                listing = _run_archive_reader(
                    [executable, "lb", "-idq", "-p-", str(archive_path)], capture_output=True,
                    text=True, errors="replace", timeout=_ARCHIVE_READER_TIMEOUT_SECONDS, check=False,
                )
                if listing.returncode != 0:
                    last_error = f"archive_reader_list_failed:{listing.returncode}"
                    continue
                matches = [line.strip() for line in listing.stdout.splitlines()
                           if _archive_entry_is_fomod_module_config(line.strip())]

            if len(matches) != 1 or not _is_module_config_member(matches[0]):
                last_error = "archive_has_no_unique_fomod_module_config"
                continue
            member = matches[0]
            if reader_name == "7zip":
                args = [executable, "e", "-so", "-y", str(archive_path), member]
            elif reader_name == "bsdtar":
                args = [executable, "-xOf", str(archive_path), member]
            else:
                args = [executable, "p", "-inul", "-p-", str(archive_path), member]
            extracted = _run_archive_reader(
                args, capture_output=True, timeout=_ARCHIVE_READER_TIMEOUT_SECONDS, check=False,
            )
            if extracted.returncode != 0:
                last_error = f"archive_reader_extract_failed:{extracted.returncode}"
                continue
            data = extracted.stdout or b""
            if not data or len(data) > _MAX_FOMOD_MODULE_CONFIG_BYTES:
                raise ValueError("fomod_module_config_size_is_invalid")
            return data
        except subprocess.TimeoutExpired as exc:
            last_error = "archive_reader_timed_out"
        except (OSError, subprocess.SubprocessError) as exc:
            last_error = f"archive_reader_failed:{type(exc).__name__}"
    raise ValueError(last_error)


def _xml_local_name(tag: Any) -> str:
    return str(tag or "").rsplit("}", 1)[-1].casefold()


def _direct_child(element: ET.Element, name: str) -> ET.Element | None:
    return next((child for child in list(element) if _xml_local_name(child.tag) == name.casefold()), None)


def _saved_key_of_unnamed(saved: set[str], archive_names: list[str], word: str) -> str:
    """Find the saved entry which belongs to an empty step or group heading.

    MO2 and reconstructed records call it "Step N"/"Group N", but count in
    different orders. So accept only the single leftover generated name.
    """
    if "" in saved or archive_names.count("") != 1:
        return ""
    generated = [name for name in saved
                 if name not in archive_names and re.fullmatch(rf"{word} \d+", name)]
    return generated[0] if len(generated) == 1 else ""


def _validate_vortex_fomod_choices(value: Any) -> dict[str, Any] | None:
    """Validate the public Vortex {type:'fomod', options:IChoices} structure."""
    if not isinstance(value, dict) or value.get("type") != "fomod":
        return None
    options = value.get("options")
    if not isinstance(options, list) or not options:
        return None
    normalized_steps: list[dict[str, Any]] = []
    for step in options:
        if not isinstance(step, dict) or not isinstance(step.get("name"), str):
            return None
        groups = step.get("groups")
        if not isinstance(groups, list):
            return None
        normalized_groups: list[dict[str, Any]] = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("name"), str):
                return None
            choices = group.get("choices")
            if not isinstance(choices, list):
                return None
            normalized_choices: list[dict[str, Any]] = []
            seen_indices: set[int] = set()
            for choice in choices:
                if not isinstance(choice, dict):
                    return None
                name = choice.get("name")
                index = choice.get("idx")
                if not isinstance(name, str) or not name.strip() or isinstance(index, bool) or not isinstance(index, int) or index < 0:
                    return None
                if index in seen_indices:
                    return None
                seen_indices.add(index)
                normalized_choices.append({"name": name.strip(), "idx": index})
            normalized_groups.append({"name": group["name"].strip(), "choices": normalized_choices})
        normalized_steps.append({"name": step["name"].strip(), "groups": normalized_groups})
    return {"type": "fomod", "options": normalized_steps}


def name_choices_like_vortex(root: ET.Element, choices: dict[str, Any]) -> dict[str, Any]:
    """Return choices with the names and the group order that Vortex saves.

    ``choices`` has the groups in XML order. Vortex finds a saved choice by its
    name, which includes blanks at the end, and lists the groups in the order of
    the installer (by name unless the archive says otherwise).
    """
    from .fomod_reconstruction import _child, _children

    options = []
    for step, saved_step in zip(_children(_child(root, "installSteps"), "installStep"), choices["options"]):
        node = _child(step, "optionalFileGroups")
        ordered = list(zip(_children(node, "group"), saved_step["groups"]))
        order = str("" if node is None else node.attrib.get("order") or "Ascending").casefold()
        if order in {"ascending", "descending"}:  # upper case comes first, as in Vortex
            ordered.sort(key=lambda row: row[0].attrib.get("name", ""), reverse=order == "descending")
        groups = []
        for group, item in ordered:
            plugins = _children(_child(group, "plugins"), "plugin")
            groups.append({"name": group.attrib.get("name", ""), "choices": [
                {"name": plugins[choice["idx"]].attrib.get("name", ""), "idx": choice["idx"]}
                for choice in item["choices"]]})
        options.append({"name": step.attrib.get("name", ""), "groups": groups})
    return {"type": "fomod", "options": options}


def build_vortex_native_fomod_choices(
    fomod_record: Any, archive_path: str | Path, logger: logging.Logger | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Map saved source FOMOD choices to Vortex native installer choices.

    Vortex-origin choices are revalidated by name against the queued archive.
    MO2-origin selections are resolved by exact step/group/plugin names against
    the queued archive's ModuleConfig.xml. Unknown/partial mappings fail closed
    and let Vortex display its normal interactive installer instead.
    """
    if not isinstance(fomod_record, dict):
        return None, "source_fomod_metadata_unavailable"
    if str(fomod_record.get("selectionState") or "").casefold() not in {"known", "complete"}:
        return None, "source_fomod_selection_not_complete"
    # Vortex's persisted indices are meaningful only for the exact archive
    # ModuleConfig.xml they were recorded against. Convert both Vortex and MO2
    # records through archive plugin names, then rederive indices from the
    # selected archive rather than trusting stale positions.
    raw_vortex = _validate_vortex_fomod_choices(fomod_record.get("rawVortexChoices"))
    selection_records: list[dict[str, Any]] = []
    if raw_vortex is not None:
        for step in raw_vortex["options"]:
            for group in step["groups"]:
                selection_records.append({
                    "stepName": step["name"],
                    "groupName": group["name"],
                    "selectedPlugins": [choice["name"] for choice in group["choices"]],
                })
    else:
        source_selections = fomod_record.get("selections")
        if not isinstance(source_selections, list) or not source_selections:
            return None, "source_fomod_selections_unavailable"
        selection_records = source_selections

    if any(not isinstance(item, dict) for item in selection_records):
        return None, "source_fomod_selection_record_invalid"
    from .fomod_matching import group_occurrences
    # Page heading, group heading, running number of equal headings
    selection_map: dict[tuple[str, str, int], list[str]] = {}
    for item, occurrence in zip(selection_records, group_occurrences(selection_records)):
        step_name = item.get("stepName")
        group_name = item.get("groupName")
        names = item.get("selectedPlugins")
        # An empty heading is valid; a missing one is not.
        if not isinstance(step_name, str) or not isinstance(group_name, str) or not isinstance(names, list):
            return None, "source_fomod_selection_record_incomplete"
        key = (step_name.strip().casefold(), group_name.strip().casefold(), occurrence)
        if key in selection_map:
            return None, "source_fomod_selection_records_ambiguous"
        if any(not isinstance(name, str) or not name.strip() for name in names):
            return None, "source_fomod_selected_plugin_name_invalid"
        selection_map[key] = [name.strip() for name in names]

    try:
        xml_bytes = _read_fomod_module_config(Path(archive_path).expanduser().resolve(strict=True))
        if re.search(rb"<!\s*(DOCTYPE|ENTITY)\b", xml_bytes, flags=re.IGNORECASE):
            return None, "fomod_module_config_contains_forbidden_xml_declaration"
        root = parse_fomod_xml_bytes(
            xml_bytes, logger=logging.getLogger(__name__),
            context=f"{Path(archive_path).name} ModuleConfig.xml",
        )
        install_steps = _direct_child(root, "installsteps")
        if install_steps is None:
            return None, "fomod_module_config_has_no_install_steps"
        from .fomod_reconstruction import _apply_selected_plugin_flags, step_was_hidden
        flags: dict[str, str] = {}
        result_steps: list[dict[str, Any]] = []
        matched_group_keys: set[tuple[str, str, int]] = set()
        archive_counts: dict[tuple[str, str], int] = {}
        archive_steps = [child for child in list(install_steps) if _xml_local_name(child.tag) == "installstep"]
        unnamed_step_key = _saved_key_of_unnamed(
            {step_key for step_key, _group_key, _number in selection_map},
            [str(child.attrib.get("name") or "").strip().casefold() for child in archive_steps], "step")
        for step in archive_steps:
            step_name = str(step.attrib.get("name") or "").strip()
            step_key = step_name.casefold() or unnamed_step_key
            group_list = _direct_child(step, "optionalfilegroups")
            result_groups: list[dict[str, Any]] = []
            if group_list is not None:
                archive_groups = [child for child in list(group_list) if _xml_local_name(child.tag) == "group"]
                unnamed_group_key = _saved_key_of_unnamed(
                    {group_key for saved_step, group_key, _number in selection_map if saved_step == step_key},
                    [str(child.attrib.get("name") or "").strip().casefold() for child in archive_groups], "group")
                page: list[tuple[ET.Element, str, tuple[str, str, int]]] = []
                for group in archive_groups:
                    group_name = str(group.attrib.get("name") or "").strip()
                    heading = (step_key, group_name.casefold() or unnamed_group_key)
                    archive_counts[heading] = archive_counts.get(heading, 0) + 1
                    page.append((group, group_name, (*heading, archive_counts[heading])))
                # Vortex saves a hidden page empty, FOMOD Plus with its default options.
                hidden = step_was_hidden(
                    step, flags, answered=any(selection_map.get(key) for _group, _name, key in page))
                for group, group_name, key in page:
                    if key not in selection_map or key in matched_group_keys:
                        return None, "source_fomod_does_not_cover_all_archive_groups"
                    selected_names = [] if hidden else selection_map[key]
                    plugins_node = _direct_child(group, "plugins")
                    plugin_nodes = ([] if plugins_node is None else [child for child in list(plugins_node) if _xml_local_name(child.tag) == "plugin"])
                    plugin_name_to_indices: dict[str, list[int]] = {}
                    for index, plugin in enumerate(plugin_nodes):
                        plugin_name = str(plugin.attrib.get("name") or "").strip()
                        if plugin_name:
                            plugin_name_to_indices.setdefault(plugin_name.casefold(), []).append(index)
                    chosen: list[dict[str, Any]] = []
                    chosen_indices: set[int] = set()
                    for selected_name in selected_names:
                        candidates = plugin_name_to_indices.get(selected_name.casefold(), [])
                        if len(candidates) != 1:
                            return None, "saved_fomod_plugin_cannot_be_resolved_uniquely"
                        index = candidates[0]
                        if index in chosen_indices:
                            return None, "saved_fomod_plugin_is_duplicated"
                        chosen_indices.add(index)
                        chosen.append({"name": selected_name, "idx": index})
                    group_type = str(group.attrib.get("type") or "").casefold()
                    if group_type == "selectexactlyone" and len(chosen) != 1 and not hidden:
                        return None, "saved_fomod_choice_violates_select_exactly_one"
                    if group_type == "selectatleastone" and len(chosen) < 1 and not hidden:
                        return None, "saved_fomod_choice_violates_select_at_least_one"
                    if group_type == "selectatmostone" and len(chosen) > 1:
                        return None, "saved_fomod_choice_violates_select_at_most_one"
                    result_groups.append({"name": group_name, "choices": chosen})
                    matched_group_keys.add(key)
                    _apply_selected_plugin_flags(plugin_nodes, [
                        str(plugin_nodes[index].attrib.get("name") or "").strip() for index in chosen_indices], flags, set())
            result_steps.append({"name": step_name, "groups": result_groups})
        if not result_steps or matched_group_keys != set(selection_map):
            return None, "saved_fomod_groups_do_not_match_archive_config"
        validated = _validate_vortex_fomod_choices({"type": "fomod", "options": result_steps})
        if validated is None:
            return None, "mapped_fomod_choices_failed_validation"
        return name_choices_like_vortex(root, validated), None
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, ET.ParseError, subprocess.SubprocessError) as exc:
        reason = str(exc) or type(exc).__name__
        if logger:
            logger.warning("Could not convert saved FOMOD selections to Vortex native installer choices for %s: %s", archive_path, reason)
        return None, reason
