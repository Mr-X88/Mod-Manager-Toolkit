"""File Assignment: read FOMOD choices from where the installed files come from.

The Wabbajack compiler records for every installed file which archive member has
the same content. This module does the same for one installed mod: a file that
only one option of the installer can have written proves that this option was
chosen, a missing file, or one that the option would have replaced, proves that it was
not. No combinations are tried.

If that decides every group, the choice is complete. Otherwise the proven options
are handed to the Installation Simulation in ``fomod_reconstruction``.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import product
from math import prod
from typing import Any, Callable, NamedTuple
import xml.etree.ElementTree as ET

from . import fomod_reconstruction as fomod
from .fomod_matching import group_occurrences
from .worker_runtime import check_thread_cancelled

Option = tuple[int, int, int]  # step, group and option in the order of the wizard
_REQUIRED = "required"
_MAX_COMBINATIONS = 64  # of open choices that are compared file by file


class _Writer(NamedTuple):
    """One archive member that an owner puts to a target."""
    owner: Any  # an Option, the number of a conditional pattern, or _REQUIRED
    member: str
    size: int
    automatic: bool  # alwaysInstall/installIfUsable: also written without a choice
    mo2: tuple[int, int]
    vortex: tuple[int, str]


@dataclass
class Assignment:
    """``proven`` holds the decided options; ``selections`` is set if all are."""
    proven: dict[Option, bool] = field(default_factory=dict)
    selections: list[dict[str, Any]] | None = None
    exact: bool = False
    reason: str = ""
    groups: int = 0
    hidden: int = 0
    installer: _Installer | None = None


class _Installer:
    """Files, options and conditions of one ModuleConfig.xml."""

    def __init__(self, root: ET.Element, archive: Any, prefix: str, mapped: dict[int, list[dict[str, Any]]]) -> None:
        self.archive, self.prefix, self.mapped = archive, prefix, mapped
        self.files, self.index = archive.list_files(), archive.file_index()
        self.directories = set(archive._directories)
        self.order = {id(element): number for number, element in enumerate(
            element for element in root.iter() if fomod._local(element.tag) in {"file", "folder"})}
        self.writers: dict[str, list[_Writer]] = {}
        self.unclear: dict[str, set[Any]] = {}  # targets with a source that cannot be read, and their owners
        self.options: dict[Option, ET.Element] = {}
        self.effective: set[Any] = set()  # owners that write files, create folders or set flags that matter
        self.steps: list[tuple[str, ET.Element, list[tuple[str, str, ET.Element, list[str]]]]] = []

        phase = 10 ** 9  # Vortex: required files first, conditional files last
        required = fomod._child(root, "requiredInstallFiles")
        self._add(required, _REQUIRED, -phase)
        steps = fomod._ordered_fomod_children(fomod._child(root, "installSteps"), "installStep")
        for step_index, step in enumerate(steps):
            groups = []
            nodes = fomod._ordered_fomod_children(fomod._child(step, "optionalFileGroups"), "group")
            for group_index, group in enumerate(nodes):
                names = []
                plugins = fomod._ordered_fomod_children(fomod._child(group, "plugins"), "plugin")
                for number, plugin in enumerate(plugins):
                    names.append(str(plugin.attrib.get("name") or f"Option {number + 1}").strip())
                    option = (step_index, group_index, number)
                    self.options[option] = plugin
                    self._add(fomod._child(plugin, "files"), option, 0)
                groups.append((str(group.attrib.get("name") or f"Group {group_index + 1}").strip(),
                               str(group.attrib.get("type") or "SelectAny"), group, names))
            self.steps.append((str(step.attrib.get("name") or f"Step {step_index + 1}").strip(), step, groups))
        patterns = fomod._child(fomod._child(root, "conditionalFileInstalls"), "patterns")
        self.patterns = fomod._children(patterns, "pattern")
        for number, pattern in enumerate(self.patterns):
            self._add(fomod._child(pattern, "files"), number, phase)
        # A flag matters if a page or option reads it, or a pattern that installs something.
        readers = [step for _name, step, _groups in self.steps]
        readers += [pattern for number, pattern in enumerate(self.patterns) if number in self.effective]
        flags = set().union(*map(fomod._condition_flag_names, readers))
        self.effective.update(option for option, plugin in self.options.items()
                              if any(name in flags for name, _value in fomod._plugin_condition_flags(plugin)))

    def _add(self, parent: ET.Element | None, owner: Any, offset: int) -> None:
        nodes = [] if parent is None else [item for item in parent if fomod._local(item.tag) in {"file", "folder"}]
        if not nodes and parent is not None and fomod._local(parent.tag) != "files":
            nodes = [item for item in fomod._child(parent, "files") or ()
                     if fomod._local(item.tag) in {"file", "folder"}]
        found = []
        for node in nodes:
            rows = self.mapped.get(id(node))
            if rows is None:
                wrapper = ET.Element("files")
                wrapper.append(node)
                rows = self.mapped[id(node)] = fomod._map_file_descriptors(
                    wrapper, self.files, self.prefix, self.archive._ambiguous_members, self.index, self.directories)
            found += [(node, row) for row in rows if not row.get("ignoredEmptySource")]
        if owner != _REQUIRED and all(row.get("unsupported") == "archive_source_not_found" for _node, row in found):
            return  # names only files that the archive does not have
        for node, row in found:
            self.effective.add(owner)
            target = str(row.get("target") or "").replace("\\", "/").strip("/").casefold()
            if not target:
                continue
            if row.get("unsupported") or not row.get("member"):
                self.unclear.setdefault(target, set()).add(owner)
                continue
            member, priority = str(row["member"]), int(row.get("priority") or 0)
            self.writers.setdefault(target, []).append(_Writer(
                owner, member, int(row["size"]), bool(row.get("alwaysInstall") or row.get("installIfUsable")),
                (priority, self.order.get(id(node), 0)),
                # Vortex ignores the phase for folders, only single files get it.
                (priority + (offset if fomod._local(node.tag) == "file" else 0), member.replace("/", "\\"))))


def _all_flags(node: ET.Element | None) -> list[tuple[str, str]] | None:
    """Return the flags that must all be set, or None for another condition."""
    if node is None:
        return []
    if str(node.attrib.get("operator") or "And").strip().casefold() != "and" and len(node) > 1:
        return None
    result: list[tuple[str, str]] = []
    for child in node:
        kind = fomod._local(child.tag)
        if kind == "flagdependency":
            result.append((str(child.attrib.get("flag") or ""), str(child.attrib.get("value") or "")))
        elif kind == "dependencies":
            inner = _all_flags(child)
            if inner is None:
                return None
            result.extend(inner)
        else:
            return None
    return result


def assign_files(root: ET.Element, archive: Any, prefix: str, installed: Any, ambiguous: set[str],
                 checksums: dict[tuple[Any, ...], int], runtime_context: dict[str, Any] | None,
                 mapped: dict[int, list[dict[str, Any]]],
                 load_context: Callable[[], dict[str, Any] | None] | None = None) -> Assignment:
    """Assign the installed files to archive members and read the choice from it.

    ``checksums`` and ``mapped`` are caches shared with the Installation Simulation.
    ``load_context`` reads plugins and files of the profile. It is called only if
    the files of the mod alone do not decide every group.
    """
    installer = _Installer(root, archive, prefix, mapped)
    result = Assignment(installer=installer)
    sizes = {target: installed.inventory_by_path[target][0]["size"] if target in installed else None
             for target in installer.writers}
    unknown = ambiguous | installed.unknown | set(installer.unclear)  # filled by the lookups above
    size_of = sizes.get

    def same_content(target: str, writers: list[_Writer]) -> list[_Writer] | None:
        """Return the writers whose member is the installed file; None if unknown."""
        fitting = [writer for writer in writers if writer.size == size_of(target)]
        if any(writer.size < 0 for writer in writers):
            return None
        if len({writer.member.casefold() for writer in writers}) < 2 or not fitting:
            return fitting
        codes = {writer.member: installer.index.crc_for(writer.member) if writer.size else 0 for writer in fitting}
        if None in codes.values():
            return None
        content = fomod._installed_file_crc32(installed.get(target), checksums) if size_of(target) else 0
        return [writer for writer in fitting if codes[writer.member] == content]

    # Which options and conditional patterns do the installed files prove?
    owners: dict[Any, bool] = {}
    contradiction = False

    def prove(owner: Any, value: bool) -> None:
        nonlocal contradiction
        if owners.setdefault(owner, value) is not value:
            contradiction = True

    contents: dict[str, list[_Writer] | None] = {}
    for number, (target, writers) in enumerate(installer.writers.items()):
        if number % 512 == 0:
            check_thread_cancelled()
        if target in unknown or all(writer.owner == _REQUIRED for writer in writers):
            continue
        if size_of(target) is None:
            for writer in writers:
                if not writer.automatic and writer.owner != _REQUIRED:
                    prove(writer.owner, False)
            continue
        fitting = contents[target] = same_content(target, writers)
        found = {writer.owner for writer in fitting or ()}
        if len(found) == 1 and _REQUIRED not in found and not any(writer.automatic for writer in fitting):
            prove(found.pop(), True)
        if fitting:
            # An owner that would have replaced the installed file was not active.
            last_mo2, last_vortex = max(item.mo2 for item in fitting), max(item.vortex for item in fitting)
            for writer in writers:
                if (writer.owner not in found and writer.owner != _REQUIRED and not writer.automatic
                        and writer.mo2 > last_mo2 and writer.vortex > last_vortex):
                    prove(writer.owner, False)

    # A pattern that was applied proves its flags, and with them the options that set them.
    setters: dict[tuple[str, str], list[Option]] = {}
    flag_groups: dict[str, set[tuple[int, int]]] = {}
    for option, plugin in installer.options.items():
        for name, value in fomod._plugin_condition_flags(plugin):
            setters.setdefault((name, value), []).append(option)
            flag_groups.setdefault(name, set()).add(option[:2])

    def final(name: str) -> bool:
        """Whether a chosen option's value of this flag cannot be replaced by another option."""
        givers = {option for (flag, _value), found in setters.items() if flag == name for option in found}
        if len(givers) < 2:
            return True
        groups = flag_groups[name]
        step, group = next(iter(groups))
        return len(groups) == 1 and installer.steps[step][2][group][1].casefold() in {
            "selectexactlyone", "selectatmostone"}

    inactive = []
    for number, pattern in enumerate(installer.patterns):
        flags = _all_flags(fomod._child(pattern, "dependencies")) if number in owners else None
        if flags and owners[number]:
            for flag in flags:
                if flag[1] and len(setters.get(flag, ())) == 1:
                    prove(setters[flag][0], True)
        elif flags:
            inactive.append(set(flags))
    # A pattern was not applied although all its other flags are certainly set:
    # then nothing has set the remaining flag.
    for flags in inactive:
        missing = [flag for flag in flags if not (
            flag[1] and final(flag[0]) and any(owners.get(option) for option in setters.get(flag, ())))]
        if len(missing) == 1 and missing[0][1] and final(missing[0][0]):
            for option in setters.get(missing[0], ()):
                prove(option, False)
    if contradiction:
        result.reason = "files_contradict_each_other"
        return result
    result.proven = {owner: value for owner, value in owners.items() if isinstance(owner, tuple)}

    _decide(installer, result, runtime_context, contents, size_of, same_content, unknown, installed)
    if result.selections is None and load_context is not None and (context := load_context()) is not None:
        result.groups = result.hidden = 0
        result.reason = ""
        _decide(installer, result, context, contents, size_of, same_content, unknown, installed)
    return result


def _decide(installer: _Installer, result: Assignment, runtime_context: dict[str, Any] | None,
            contents: dict[str, list[_Writer] | None], size_of: Any, same_content: Any,
            unknown: set[str], installed: Any) -> None:
    """Walk through the wizard; every group must be decided by proven options."""
    flags: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    writes: set[Any] = {_REQUIRED}
    usable_options: set[Option] = set()
    headings = iter(group_occurrences([
        {"stepName": step, "groupName": group[0]} for step, _element, groups in installer.steps for group in groups]))
    for step_index, (step, element, groups) in enumerate(installer.steps):
        step_visible = fomod._evaluate_element_conditions(element, flags, set(), runtime_context)
        for group_index, (name, kind, group, names) in enumerate(groups):
            occurrence = next(headings)
            options = [(step_index, group_index, number) for number in range(len(names))]
            visible = step_visible and fomod._evaluate_element_conditions(group, flags, set(), runtime_context)
            row = {"stepName": step, "groupName": name, **({"occurrence": occurrence} if occurrence > 1 else {}),
                   "groupType": kind}
            if visible is None:
                result.reason = f"visibility_unknown:{step}/{name}"
                return
            if not visible:
                if any(result.proven.get(option) for option in options):
                    result.reason = f"files_of_hidden_group:{step}/{name}"
                    return
                rows.append({**row, "selectedPlugins": [], "deselectedPlugins": [], "availablePlugins": [],
                             "visibility": False, "selectionCompleteness": "not_applicable_hidden",
                             "resolutionState": "not_applicable_hidden"})
                result.hidden += 1
                continue
            result.groups += 1
            without_effect: list[str] = []
            chosen = _decide_group(
                installer, options, names, kind, result.proven, flags, runtime_context, usable_options, without_effect)
            if chosen is None or len(set(names)) != len(names):
                result.reason = f"not_decided_by_files:{step}/{name}"
                return
            selected = [names[option[2]] for option in options if option in chosen]
            rows.append({
                **row, "selectedPlugins": selected,
                "deselectedPlugins": [value for value in names if value not in selected and value not in without_effect],
                "availablePlugins": [names[option[2]] for option in options if option in usable_options],
                "availabilityUncertainPlugins": [], "filteredNoEffectPlugins": without_effect,
                "selectionCompleteness": "excluding_no_effect_options" if without_effect else "complete", "visibility": True, "resolutionState": "unique"})
            for option in options:
                if option in chosen:
                    writes.add(option)
                    flags.update(fomod._plugin_condition_flags(installer.options[option]))
    for number, pattern in enumerate(installer.patterns):
        state = fomod._evaluate_fomod_condition(fomod._child(pattern, "dependencies"), flags, set(), runtime_context)
        if state is None:
            result.reason = "condition_unknown"
            return
        if state:
            writes.add(number)

    # The choice must give exactly this folder, with the order of MO2 or Vortex.
    edited = False
    for target, writers in installer.writers.items():
        if target in unknown:
            result.reason = f"file_unknown:{target}"
            return
        active = [writer for writer in writers if writer.owner in writes
                  or (writer.automatic and writer.owner in usable_options)]
        size = size_of(target)
        if (size is None) != (not active):
            result.reason = f"{'missing' if size is None else 'unexpected'}_file:{target}"
            return
        if not active:
            continue
        fitting = contents[target] if target in contents else same_content(target, active)
        if fitting is None:
            result.reason = f"content_unknown:{target}"
            return
        if not fitting:
            edited = True  # changed after the installation; it proves nothing
        elif not ({max(active, key=lambda item: item.mo2), max(active, key=lambda item: item.vortex)} & set(fitting)):
            # Equal contents under another name are the same result.
            result.reason = f"other_source:{target}"
            return
    extra = any(path not in installer.writers and path != "meta.ini" and not path.startswith("meta.ini.")
                for path in installed.inventory_by_path)
    result.exact = not edited and not extra
    # Same order as the Installation Simulation, so both results can be compared.
    result.selections = sorted(rows, key=lambda item: (item["stepName"], item["groupName"], item.get("occurrence", 1)))


def _decide_group(installer: _Installer, options: list[Option], names: list[str], kind: str,
                  proven: dict[Option, bool], flags: dict[str, str], runtime_context: dict[str, Any] | None,
                  usable_options: set[Option], without_effect: list[str]) -> set[Option] | None:
    """Return the chosen options, or None if the files leave a doubt.

    Options that change nothing are left out where the group allows it, like in
    the Installation Simulation; ``without_effect`` receives their names.
    """
    states: dict[Option, bool | None] = {}
    for option in options:
        variants = fomod._plugin_state_variants(installer.options[option], flags, runtime_context)
        if len(variants) != 1:
            return None
        usable, plugin_type, _uncertain = variants[0]
        forced = True if usable and plugin_type == "required" else False if not usable or plugin_type == "notusable" else None
        if forced is False and proven.get(option) and fomod._was_selectable(installer.options[option], flags):
            forced = None  # only the profile of today blocks it, and its files are installed
        if forced is not False:
            usable_options.add(option)
        states[option] = proven.get(option) if forced is None else forced
        if forced is not None and proven.get(option, forced) is not forced:
            return None
    kind = kind.casefold()
    if len(options) == 1:
        kind = {"selectexactlyone": "selectall", "selectatleastone": "selectall",
                "selectatmostone": "selectany"}.get(kind, kind)
    if kind in {"selectany", "selectatmostone"} or (
            kind != "selectall" and any(state and option not in proven for option, state in states.items())):
        for option in options:
            if states[option] is None and option not in installer.effective:
                states[option] = False
                without_effect.append(names[option[2]])
    chosen = [option for option, state in states.items() if state]
    open_options = [option for option, state in states.items() if state is None]
    if kind == "selectall":
        # The installers check every entry, even one marked NotUsable.
        return None if False in states.values() else set(options)
    if kind in {"selectexactlyone", "selectatmostone"}:
        if len(chosen) > 1:
            return None
        if chosen:
            return set(chosen)
        if kind == "selectexactlyone":
            return set(open_options) if len(open_options) == 1 else None
    if open_options or (kind == "selectatleastone" and not chosen):
        return set(open_options) if kind == "selectatleastone" and not chosen and len(open_options) == 1 else None
    return set(chosen)


def mark_idle_options(installer: _Installer, rows: list[dict[str, Any]]) -> None:
    """Note in each group which options change nothing, even if the installer requires them."""
    headings = [({"stepName": step, "groupName": group[0]}, (step_index, group_index), group[3])
                for step_index, (step, _element, groups) in enumerate(installer.steps)
                for group_index, group in enumerate(groups)]
    idle = {(heading["stepName"], heading["groupName"], number): [
        name for index, name in enumerate(names) if (*position, index) not in installer.effective]
        for (heading, position, names), number in zip(headings, group_occurrences([item[0] for item in headings]))}
    for row in rows:
        names = idle.get((row["stepName"], row["groupName"], int(row.get("occurrence", 1))))
        if names and row.get("visibility") is not False:
            row["idlePlugins"] = names


def settle_without_effect(installer: _Installer, simulation: dict[str, Any],
                          runtime_context: dict[str, Any] | None) -> dict[str, Any]:
    """Settle open groups whose possible choices all install the same files.

    Every combination of the open choices is replayed with the overwrite order of
    MO2 and of Vortex. Only if all give the same files with the same content, the
    options that make no difference are left out; the names are kept in
    ``filteredNoEffectPlugins``. Otherwise the groups stay open.
    """
    unresolved = simulation.get("unresolvedGroups") or []
    if simulation.get("status") != "completed" or not unresolved or any(row.get("reason") not in {
            "multiple_selection_sets_reproduce_best_installed_state",
            "multiple_plugins_have_identical_install_effects"} for row in unresolved):
        return simulation

    def key_of(row: dict[str, Any]) -> tuple[str, str, int]:
        return str(row["stepName"]), str(row["groupName"]), int(row.get("occurrence", 1))

    groups = [(step_index, group_index, step, *group[:2], group[3])
              for step_index, (step, _element, found) in enumerate(installer.steps) for group_index, group in enumerate(found)]
    headings = [{"stepName": step, "groupName": name} for _s, _g, step, name, _kind, _names in groups]
    where = {(row["stepName"], row["groupName"], number): group
             for row, number, group in zip(headings, group_occurrences(headings), groups)}
    fixed = {key_of(row): row for row in simulation.get("selections") or []}
    if set(where) != set(fixed) | {key_of(row) for row in unresolved} or any(
            len(set(group[5])) != len(group[5]) for group in groups):
        return simulation

    possible: dict[tuple[str, str, int], list[tuple[str, ...]]] = {}
    for row in unresolved:
        choices = {frozenset(choice) for choice in row.get("possibleSelections") or []}
        for same in row.get("equivalentPluginChoices") or []:
            canonical = same["canonicalPlugin"]
            choices |= {choice - {canonical} | {name} for choice in choices if canonical in choice
                        for name in same["equivalentPlugins"]}
        names = where[key_of(row)][5]
        # The smallest choice first, then the order of the wizard.
        possible[key_of(row)] = sorted(
            (tuple(sorted(choice, key=names.index)) for choice in choices),
            key=lambda choice: (len(choice), [names.index(name) for name in choice]))
    if prod(map(len, possible.values())) > _MAX_COMBINATIONS:
        return simulation

    first: dict[str, Any] | None = None
    for combination in product(*possible.values()):
        check_thread_cancelled()
        chosen = {key: row["selectedPlugins"] if row.get("visibility") is not False else None for key, row in fixed.items()}
        chosen.update(zip(possible, combination))
        files = _files_of({where[key][:2]: names for key, names in chosen.items()}, installer, runtime_context)
        if files is None or (first is not None and files != first):
            return simulation
        first = files

    rows = list(fixed.values())
    for row in unresolved:
        step_index, group_index, step, name, kind, names = where[key_of(row)]
        choices = possible[key_of(row)]
        selected = list(choices[0])
        others = set().union(*choices) | {
            option for number, option in enumerate(names) if (step_index, group_index, number) not in installer.effective}
        without_effect = [option for option in names if option in others and option not in selected]
        rows.append({
            "stepName": step, "groupName": name,
            **({"occurrence": row["occurrence"]} if row.get("occurrence", 1) > 1 else {}),
            "groupType": kind, "selectedPlugins": selected,
            "deselectedPlugins": [option for option in names if option not in selected and option not in without_effect],
            "availablePlugins": names, "availabilityUncertainPlugins": row.get("availabilityUncertainPlugins") or [],
            "filteredNoEffectPlugins": without_effect, "equivalentSelections": [list(choice) for choice in choices],
            "selectionCompleteness": "excluding_no_effect_options", "visibility": True, "resolutionState": "same_files"})
    return {**simulation, "selectionState": "known", "unresolvedGroups": [],
            "selections": sorted(rows, key=key_of), "groupsResolved": simulation.get("groupsTotal", len(rows))}


def _files_of(chosen: dict[tuple[int, int], Any], installer: _Installer,
              runtime_context: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return the content of every file a choice installs, or None if that is uncertain.

    ``chosen`` has the option names of each group and None for a hidden group.
    """
    flags: dict[str, str] = {}
    writes: set[Any] = {_REQUIRED}
    usable: set[Option] = set()
    automatic = {writer.owner for writers in installer.writers.values() for writer in writers if writer.automatic}
    for step_index, (_step, element, groups) in enumerate(installer.steps):
        step_visible = fomod._evaluate_element_conditions(element, flags, set(), runtime_context)
        for group_index, (_name, _kind, group, names) in enumerate(groups):
            visible = step_visible and fomod._evaluate_element_conditions(group, flags, set(), runtime_context)
            selected = chosen[step_index, group_index]
            if visible is None or visible is (selected is None):
                return None
            if not visible:
                continue
            options = [(step_index, group_index, number) for number in range(len(names))]
            for option in automatic.intersection(options):
                states = {state and kind != "notusable" for state, kind, _uncertain in
                          fomod._plugin_state_variants(installer.options[option], flags, runtime_context)}
                if len(states) > 1:
                    return None
                if states.pop():
                    usable.add(option)
            for option in options:
                if names[option[2]] in selected:
                    writes.add(option)
                    flags.update(fomod._plugin_condition_flags(installer.options[option]))
    for number, pattern in enumerate(installer.patterns):
        state = fomod._evaluate_fomod_condition(fomod._child(pattern, "dependencies"), flags, set(), runtime_context)
        if state is None:
            return None
        if state:
            writes.add(number)
    if any(owners & (writes | usable) for owners in installer.unclear.values()):
        return None

    def content(writer: _Writer) -> tuple[Any, ...]:
        code = installer.index.crc_for(writer.member) if writer.size else 0
        return (writer.size, code) if writer.size >= 0 and code is not None else (writer.member.casefold(),)

    result = {}
    for target, writers in installer.writers.items():
        active = [writer for writer in writers
                  if writer.owner in writes or (writer.automatic and writer.owner in usable)]
        if active:
            result[target] = (content(max(active, key=lambda item: item.mo2)),
                              content(max(active, key=lambda item: item.vortex)))
    return result
