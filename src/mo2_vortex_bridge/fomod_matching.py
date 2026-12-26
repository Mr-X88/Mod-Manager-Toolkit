"""Comparison-only FOMOD normalisation shared by Profile Transfer and Collections.

The source payload is deliberately never mutated.  We make a detached,
canonical comparison view; the original Vortex/MO2 fields continue through the
existing transfer/export paths byte-for-byte (apart from the package's usual
JSON serialization).
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import logging
from pathlib import Path
import re
from typing import Any, Callable, Iterable

MATCH = "match"
MISMATCH = "mismatch"
UNKNOWN = "unknown"
_MODULE_CONFIG_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _canonical_sha256(value: Any) -> str | None:
    text = str(value or "").strip().casefold()
    return text if _MODULE_CONFIG_SHA256.fullmatch(text) else None


def _digest(value: Any) -> str:
    blob = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def _selected_names(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple, set)):
        value = [value] if value not in (None, "") else []
    result: set[str] = set()
    for item in value:
        if isinstance(item, dict):
            item = item.get("name") or item.get("pluginName") or item.get("value")
        name = _text(item)
        if name:
            result.add(name)
    return sorted(result)


def group_occurrences(rows: list[dict[str, Any]]) -> list[int]:
    """Number groups which share page and group heading: 1, 2, 3 ...

    Vortex, FOMOD Plus and ModuleConfig.xml keep equal headings in the same
    order, so the number tells them apart in every source. ``occurrence`` is
    set where a record is sorted differently or may be incomplete.
    """
    counts: dict[tuple[str, str], int] = {}
    result: list[int] = []
    for row in rows:
        key = (_text(row.get("stepName") or row.get("step")), _text(row.get("groupName") or row.get("group")))
        number = row.get("occurrence")
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            number = counts.get(key, 0) + 1
        counts[key] = number
        result.append(number)
    return result


def _selection_entries(record: dict[str, Any]) -> list[dict[str, Any]] | None:
    if not isinstance(record, dict):
        return None
    if str(record.get("installerType") or "").casefold() not in {"fomod", "fomod-plus", "xml-fomod"}:
        return None
    if str(record.get("selectionState") or "").casefold() not in {"known", "complete"}:
        return None
    selections = record.get("selections")
    if not isinstance(selections, list):
        return None
    entries = [item for item in selections if isinstance(item, dict)]
    if len(entries) != len(selections) or not entries:
        return None
    seen: set[tuple[str, str, int]] = set()
    for item, occurrence in zip(entries, group_occurrences(entries)):
        key = (
            _text(item.get("stepName") or item.get("step")),
            _text(item.get("groupName") or item.get("group")),
            occurrence,
        )
        if item.get("groupIdentityAmbiguous") or key in seen:
            return None
        seen.add(key)
    return entries


def _canonical_file_list(record: dict[str, Any]) -> list[str] | None:
    """Return selected/resulting file names only when the source provides them."""
    for key in ("resolvedFiles", "selectedFiles", "installedFiles", "fileList"):
        raw = record.get(key)
        if isinstance(raw, list):
            values: set[str] = set()
            for item in raw:
                value = item.get("path") or item.get("name") or item.get("file") if isinstance(item, dict) else item
                normalized = re.sub(r"[\\/]+", "/", _text(value)).strip("/")
                if normalized:
                    values.add(normalized)
            return sorted(values)
    return None


def normalize_fomod_for_comparison(record: Any) -> dict[str, Any] | None:
    """Build a stable comparison view without changing or replacing source data.

    This is intentionally not an installer-payload converter.  Raw selection
    objects and manager-specific extension fields are retained in the manifest;
    only this returned object is normalised for equality checks.
    """
    if not isinstance(record, dict):
        return None
    entries = _selection_entries(record)
    if entries is None:
        return None

    canonical: list[dict[str, Any]] = []
    for index, (item, occurrence) in enumerate(zip(entries, group_occurrences(entries))):
        step = _text(item.get("stepName") or item.get("step") or f"step {index + 1}")
        group = _text(item.get("groupName") or item.get("group") or f"group {index + 1}")
        selected_key = next((key for key in ("selectedPlugins", "choices", "selected") if key in item), None)
        # A missing key is not an explicit empty selection.  Empty arrays are
        # valid, but absent selection state must remain unknown.
        if selected_key is None or not isinstance(item.get(selected_key), (list, tuple, set)):
            return None
        selected = _selected_names(item.get(selected_key))
        group_type = _text(item.get("groupType") or item.get("type"))
        group_record = {
            "step": step,
            "group": group,
            "selected": selected,
        }
        if occurrence > 1:
            group_record["occurrence"] = occurrence
        if "visibility" in item:
            raw_visibility = item.get("visibility")
            if raw_visibility is False or str(raw_visibility).strip().casefold() in {"false", "hidden", "0", "no"}:
                group_record["visibility"] = False
            elif raw_visibility is True or str(raw_visibility).strip().casefold() in {"true", "visible", "1", "yes"}:
                group_record["visibility"] = True
        # Vortex's persisted installerChoices often omits the XML group type.
        # Preserve a known type when available, but a missing type is not a
        # missing selection and must not prevent selection comparison.  The
        # corresponding ModuleConfig can supply cardinality during validation.
        if group_type:
            group_record["groupType"] = group_type
        deselected_key = next((key for key in ("deselectedPlugins", "deselected") if key in item), None)
        if deselected_key is not None:
            raw_deselected = item.get(deselected_key)
            if not isinstance(raw_deselected, (list, tuple, set)):
                return None
            group_record["deselected"] = _selected_names(raw_deselected)
        canonical.append(group_record)

    canonical.sort(key=lambda item: (item["step"], item["group"], item.get("occurrence", 1), item["selected"]))
    output: dict[str, Any] = {
        "schema": 1,
        "installerType": "fomod",
        "groups": canonical,
    }
    files = _canonical_file_list(record)
    if files is not None:
        output["resolvedFiles"] = files
    raw_module_config_hash = record.get("moduleConfigSha256")
    if raw_module_config_hash not in (None, ""):
        canonical_hash = _canonical_sha256(raw_module_config_hash)
        # A digest only proves the script identity when it was read from one
        # uniquely resolved archive member. Unverified/imported strings are
        # not treated as evidence.
        if canonical_hash is None or record.get("moduleConfigIdentityState") != "verified":
            return None
        output["moduleConfigSha256"] = canonical_hash
    return output


def compare_fomod_selections(source: Any, target: Any,
                             target_archive: Callable[[], Path | None] | None = None) -> str:
    """Compare two selections; a wrongly installed mod never proves a mismatch.

    Its files do not belong to its saved choice, so a difference must not make
    the transfer create a second variant of a mod which is already there.

    FOMOD Plus saves the default options of pages which the installer did not
    show, Vortex saves them empty. Only the ModuleConfig.xml tells which pages
    these are, so ``target_archive`` is asked for it, but only after a mismatch.
    """
    from .fomod_install_check import skipped_for_wrong_files

    result = _compare_selections(source, target)
    if result == MISMATCH and target_archive is not None and _same_installer(source, target):
        result = _compare_without_hidden_pages(source, target, target_archive)
    if result == MISMATCH and (skipped_for_wrong_files(source) or skipped_for_wrong_files(target)):
        return UNKNOWN
    return result


def plus_data_is_outdated(payload: dict[str, Any], vortex_choices: Any, archive: Path | None) -> bool:
    """Whether FOMOD Plus data kept in Vortex differs from the choice Vortex has now."""
    from .fomod_reconstruction import fomod_plus_meta_record
    from .vortex_files import _normalize_installer_choices

    return compare_fomod_selections(
        fomod_plus_meta_record(payload), _normalize_installer_choices(vortex_choices, None),
        lambda: archive) == MISMATCH


def _same_installer(source: dict[str, Any], target: dict[str, Any]) -> bool:
    return _canonical_sha256(source.get("moduleConfigSha256")) == _canonical_sha256(target.get("moduleConfigSha256"))


def _compare_without_hidden_pages(source: dict[str, Any], target: dict[str, Any],
                                  target_archive: Callable[[], Path | None]) -> str:
    from .fomod_reconstruction import read_shared_module_config
    from .fomod_xml import parse_fomod_xml_bytes
    from .worker_runtime import OperationCancelled

    try:
        archive = target_archive()
        if archive is None:
            return MISMATCH
        root = parse_fomod_xml_bytes(read_shared_module_config(archive))
        return _compare_selections(_mark_hidden_pages(source, root), _mark_hidden_pages(target, root))
    except OperationCancelled:
        raise
    except Exception as exc:  # the ordinary comparison result stays in force
        logging.getLogger(__name__).debug("Could not check the hidden FOMOD pages: %s", exc)
        return MISMATCH


def _mark_hidden_pages(record: dict[str, Any], root: Any) -> dict[str, Any]:
    """Return a copy in which the pages not shown for these choices are empty and marked."""
    from . import fomod_reconstruction as fomod

    result = deepcopy(record)
    rows = {(_text(row.get("stepName") or row.get("step")), _text(row.get("groupName") or row.get("group")), number): row
            for row, number in zip(result["selections"], group_occurrences(result["selections"]))}
    counts: dict[tuple[str, str], int] = {}
    flags: dict[str, str] = {}

    def heading(element: Any, word: str, number: int) -> str:
        # The readers call an unnamed page "Step 1".
        return _text(element.attrib.get("name")) or f"{word} {number}"

    for step_number, step in enumerate(fomod._children(fomod._child(root, "installSteps"), "installStep"), start=1):
        page = []
        for group_number, group in enumerate(
                fomod.groups_in_fomod_plus_order(fomod._child(step, "optionalFileGroups")), start=1):
            key = (heading(step, "step", step_number), heading(group, "group", group_number))
            counts[key] = counts.get(key, 0) + 1
            row = rows.get((*key, counts[key]))
            if row is not None:
                names = _selected_names(next(
                    (row[field] for field in ("selectedPlugins", "choices", "selected") if field in row), None))
                page.append((row, names, fomod._children(fomod._child(group, "plugins"), "plugin")))
        if fomod.step_was_hidden(step, flags, answered=any(names for _row, names, _plugins in page)):
            for row, _names, _plugins in page:
                for field in ("choices", "selected", "deselected", "deselectedPlugins"):
                    row.pop(field, None)
                row.update(selectedPlugins=[], visibility=False)
            continue
        for _row, names, plugins in page:
            fomod._apply_selected_plugin_flags(plugins, [
                name for plugin in plugins
                if _text(name := str(plugin.attrib.get("name") or "").strip()) in names], flags, set())
    return result


def choose_equal_variant(keys: Iterable[str], enabled_by_profile: dict[str, set[str]],
                         target_profile: str | None) -> str:
    """Pick one of several installed variants with the same FOMOD choice.

    Prefer the variant which is active in the target profile, then the one active
    in most profiles. The rest is only a stable order (shortest name first).
    """
    active_in_target = enabled_by_profile.get(target_profile or "", set())
    return min(keys, key=lambda key: (
        key not in active_in_target,
        -sum(key in enabled for enabled in enabled_by_profile.values()),
        len(key), key.casefold()))


def _group_row(record: dict[str, Any], key: tuple[str, str, int]) -> dict[str, Any] | None:
    entries = _selection_entries(record) or []
    return next((row for row, occurrence in zip(entries, group_occurrences(entries)) if key == (
        _text(row.get("stepName") or row.get("step")), _text(row.get("groupName") or row.get("group")), occurrence)), None)


def _same_files(row: dict[str, Any], left: list[str], right: list[str]) -> bool:
    """Whether a reconstruction found that both choices of a group install the same files."""
    ignored = set(_selected_names([*(row.get("filteredNoEffectPlugins") or []), *(row.get("idlePlugins") or [])]))
    if set(left) - ignored == set(right) - ignored:
        return True
    equal = [_selected_names(choice) for choice in row.get("equivalentSelections") or []]
    return left in equal and right in equal


def _compare_selections(source: Any, target: Any) -> str:
    """Return match/mismatch/unknown while respecting proven hidden groups.

    A group omitted by one manager may be ignored only when the other side
    explicitly proves that exact group was hidden. The choices which make a page
    visible are compared as well, so a hidden group is hidden on both sides and
    a default option saved there has no effect.
    Missing visible groups remain a mismatch; absence of visibility evidence
    never upgrades a missing group to a match.
    """
    left = normalize_fomod_for_comparison(source)
    right = normalize_fomod_for_comparison(target)
    if left is None or right is None:
        return UNKNOWN
    left_config = left.get("moduleConfigSha256")
    right_config = right.get("moduleConfigSha256")
    if bool(left_config) != bool(right_config):
        return UNKNOWN
    if left_config and right_config and left_config != right_config:
        return MISMATCH

    def keyed(groups: list[dict[str, Any]]) -> dict[tuple[str, str, int], dict[str, Any]] | None:
        result: dict[tuple[str, str, int], dict[str, Any]] = {}
        for item in groups:
            key = (item["step"], item["group"], item.get("occurrence", 1))
            if key in result:
                return None
            result[key] = item
        return result

    left_groups = keyed(left.get("groups") or [])
    right_groups = keyed(right.get("groups") or [])
    if left_groups is None or right_groups is None:
        return UNKNOWN

    for key in sorted(set(left_groups) | set(right_groups)):
        left_group = left_groups.get(key)
        right_group = right_groups.get(key)
        if left_group is None or right_group is None:
            present = left_group or right_group
            # This exact group is explicitly known to be hidden on the side
            # that exposes it, so it is not part of the installer wizard path.
            if present.get("visibility") is False:
                continue
            return MISMATCH

        left_hidden = left_group.get("visibility") is False
        right_hidden = right_group.get("visibility") is False
        # When either record proves the group was hidden, no choice could be made there.
        if left_hidden or right_hidden:
            continue

        if left_group.get("step") != right_group.get("step") or left_group.get("group") != right_group.get("group"):
            return MISMATCH
        if left_group.get("selected") != right_group.get("selected") and not (left_config and any(
                _same_files(row, left_group["selected"], right_group["selected"])
                for row in (_group_row(source, key), _group_row(target, key)) if row is not None)):
            return MISMATCH
        # Compare cardinality only when BOTH sources provide it; Vortex often
        # omits the XML group type in installerChoices.
        left_type = str(left_group.get("groupType") or "").strip().casefold()
        right_type = str(right_group.get("groupType") or "").strip().casefold()
        if left_type and right_type and left_type != right_type:
            return MISMATCH
        # Compare deselected options when both adapters recorded them. In the
        # same installer the selected options decide alone: FOMOD Plus saves
        # only manual deselections, a reconstruction every other option.
        if not left_config and "deselected" in left_group and "deselected" in right_group:
            if left_group["deselected"] != right_group["deselected"]:
                return MISMATCH

    left_files = left.get("resolvedFiles")
    right_files = right.get("resolvedFiles")
    if left_files is not None and right_files is not None and left_files != right_files:
        return MISMATCH
    return MATCH


def _normalize_fomod_choices_only(record: Any) -> dict[str, Any] | None:
    """Normalize the choices without depending on optional script-identity evidence."""
    if not isinstance(record, dict):
        return None
    choices = deepcopy(record)
    choices.pop("moduleConfigSha256", None)
    choices.pop("moduleConfigIdentityState", None)
    normalized = normalize_fomod_for_comparison(choices)
    if normalized is not None:
        for group in normalized.get("groups", []):
            group.pop("visibility", None)
    return normalized


def fomod_options_signature(record: Any) -> str | None:
    """Full SHA-256 of canonical user choices, independent of script identity."""
    normalized = _normalize_fomod_choices_only(record)
    if normalized is None:
        return None
    return _digest(normalized)


def fomod_option_signatures(record: Any) -> list[dict[str, str]] | None:
    """Return deterministic per-step/group option signatures for diagnostics."""
    normalized = _normalize_fomod_choices_only(record)
    if normalized is None:
        return None
    results: list[dict[str, str]] = []
    for group in normalized.get("groups", []):
        key = {name: group.get(name) for name in (
            "step", "group", "occurrence", "groupType", "selected", "deselected"
        ) if name in group}
        results.append({
            "step": str(group.get("step") or ""),
            "group": str(group.get("group") or ""),
            "groupType": str(group.get("groupType") or ""),
            "signature": _digest(key),
        })
    return results


def fomod_signature(record: Any) -> str | None:
    """Short stable ID for a comparison-only variant folder suffix.

    The ModuleConfig.xml digest participates in this identity, so a changed
    FOMOD descriptor cannot silently reuse the same variant suffix merely
    because its visible option names happen to be unchanged.
    """
    normalized = normalize_fomod_for_comparison(record)
    if normalized is None:
        return None
    return _digest(normalized)[:8]


def preserve_raw_fomod(record: Any) -> Any:
    """Return a detached raw payload for installer hand-off, not a normalized copy."""
    return deepcopy(record)
