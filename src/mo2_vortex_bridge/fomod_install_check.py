# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Find FOMOD files in Vortex which do not belong to the saved choice.

Some installers write one target file from several sources, for example a
standard texture and the one of the chosen option. The higher priority wins. With
equal priority the managers differ: MO2 takes the last source in the XML, Vortex the
one with the greater source path (``XmlScriptInstaller.ShouldUpdate`` in Nexus-Mods/
fomod-installer). Both results are correct. If yet another source won, the installed
mod differs from what the user selected.

The check only reads. It reports a file only if its content is exactly that of
another source of the same target, so files edited by the user are not reported.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
import xml.etree.ElementTree as ET
import zlib

REQUIRED_FILES = ""  # source label of files which no option selects directly
WRONG_FILES_REASON = "installed_files_differ_from_saved_choice"


def skipped_for_wrong_files(record: Any) -> bool:
    """True if a wrongly installed mod was skipped; do not rebuild its choice from those files."""
    report = record.get("fomodPlusConversion") if isinstance(record, dict) else None
    return isinstance(report, dict) and report.get("reason") == WRONG_FILES_REASON


def _file_crc32(path: Path) -> int:
    value = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            value = zlib.crc32(chunk, value)
    return value


@dataclass
class _Target:
    """One file of the installed mod with every source the choice writes to it."""
    path: str
    checksums: list[int | None]
    options: list[str]
    mo2_winner: int
    vortex_winner: int

    def accepts(self, checksum: int) -> bool:
        return checksum in (self.checksums[self.mo2_winner], self.checksums[self.vortex_winner])


def find_wrong_fomod_files(payload: dict[str, Any], archive_path: Path, installed_folder: Path,
                           runtime_context_provider: Any = None) -> list[dict[str, str]]:
    """Return ``path``, ``expected`` and ``installed`` option per wrong file.

    ``payload`` is the choice from ``convert_vortex_choices_to_mo2_fomod_plus``.
    """
    wrong: list[dict[str, str]] = []
    targets, _not_chosen = _targets_of_choice(payload, archive_path, runtime_context_provider)
    for target in targets:
        if len(set(target.checksums)) < 2:
            continue
        path = installed_folder / target.path
        if not path.is_file():
            continue
        content = _file_crc32(path)
        if target.accepts(content) or content not in target.checksums:
            continue
        wrong.append({"path": target.path, "expected": target.options[target.mo2_winner],
                      "installed": target.options[target.checksums.index(content)]})
    return wrong


def folder_has_choice(payload: dict[str, Any], archive_path: Path, installed_folder: Path) -> bool:
    """True if the folder holds exactly the files which this choice installs."""
    targets, not_chosen = _targets_of_choice(payload, archive_path, None)
    return bool(targets) and not any((installed_folder / path).is_file() for path in not_chosen) and all(
        (installed_folder / target.path).is_file() and target.accepts(_file_crc32(installed_folder / target.path))
        for target in targets)


def members_match_choice(payload: dict[str, Any], archive_path: Path, members: dict[str, str]) -> bool:
    """True if this choice installs exactly ``members`` (lower-case target -> archive member).

    Only the checksums of the archive listing are read; nothing is unpacked.
    """
    from .fomod_reconstruction import shared_archive_reader

    targets, not_chosen = _targets_of_choice(payload, archive_path, None)
    if not targets or not_chosen & set(members) or {target.path.casefold() for target in targets} != set(members):
        return False
    crc32 = shared_archive_reader(archive_path)._member_crc32_cache
    checksums = {target.path.casefold(): crc32.get(members[target.path.casefold()].casefold()) for target in targets}
    return all(checksums[target.path.casefold()] is not None and target.accepts(checksums[target.path.casefold()])
               for target in targets)


def _targets_of_choice(payload: dict[str, Any], archive_path: Path,
                       runtime_context_provider: Any) -> tuple[list[_Target], set[str]]:
    """Return the decidable targets and those which only options not chosen would write."""
    from . import fomod_reconstruction as fomod
    from .fomod_xml import parse_fomod_xml_bytes

    archive = fomod.shared_archive_reader(archive_path)
    files = archive.list_files()
    configs = [name for name in files if f"/{name.casefold()}".endswith("/fomod/moduleconfig.xml")]
    if len(configs) != 1:
        return [], set()
    prefix = str(PurePosixPath(configs[0]).parent.parent)
    prefix = "" if prefix == "." else prefix
    root = parse_fomod_xml_bytes(archive.read_member(configs[0]))
    index, directories, crc32 = archive.file_index(), set(archive._directories), archive._member_crc32_cache
    order = {id(element): number for number, element in enumerate(
        element for element in root.iter() if fomod._local(element.tag) in {"file", "folder"})}

    # target -> (MO2 order, Vortex order, archive member, option)
    writers: dict[str, list[tuple[tuple[int, int], tuple[int, str], str, str]]] = {}
    spelling: dict[str, set[str]] = {}
    uncertain: set[str] = set()
    not_chosen: set[str] = set()

    def mapped(parent: ET.Element | None, vortex_offset: int = 0) -> list[tuple[int, str, dict[str, Any]]]:
        """Return the position, target and archive member of every file."""
        result = []
        for descriptor in () if parent is None else parent:
            if fomod._local(descriptor.tag) not in {"file", "folder"}:
                continue
            wrapper = ET.Element("files")
            wrapper.append(descriptor)
            for row in fomod._map_file_descriptors(
                    wrapper, files, prefix, archive._ambiguous_members, index, directories):
                target = str(row.get("target") or "").replace("\\", "/").strip("/")
                if target:
                    spelling.setdefault(target.casefold(), set()).add(target)
                    # Vortex ignores the phase for folders, only single files get it.
                    row["vortexPriority"] = int(row.get("priority") or 0) + (
                        vortex_offset if fomod._local(descriptor.tag) == "file" else 0)
                    result.append((order[id(descriptor)], target.casefold(), row))
        return result

    def add(rows: list[tuple[int, str, dict[str, Any]]], option: str, installed: bool | None = True) -> None:
        for position, target, row in rows:
            applies = installed or (True if row.get("alwaysInstall") else None if row.get("installIfUsable") else installed)
            if applies is False:
                not_chosen.add(target)
                continue
            if applies is None or not row.get("member"):
                uncertain.add(target)
                continue
            member = str(row["member"])
            writers.setdefault(target, []).append((
                (int(row.get("priority") or 0), position),
                (row["vortexPriority"], member.replace("/", "\\")), member, option))

    def contents(members: list[str]) -> set[int | None]:
        return {crc32.get(member.casefold()) for member in members}

    phase = 10 ** 9  # Vortex: required files first, conditional files last
    add(mapped(fomod._child(root, "requiredInstallFiles"), -phase), REQUIRED_FILES)
    flags: dict[str, str] = {}
    steps = fomod._children(fomod._child(root, "installSteps"), "installStep")
    if len(steps) != len(payload["steps"]):
        return [], set()
    for step, saved_step in zip(steps, payload["steps"]):
        groups = fomod.groups_in_fomod_plus_order(fomod._child(step, "optionalFileGroups"))
        if len(groups) != len(saved_step["groups"]):
            return [], set()
        hidden = fomod.step_was_hidden(step, flags, answered=any(item["plugins"] for item in saved_step["groups"]))
        for group, saved_group in zip(groups, saved_step["groups"]):
            plugins = fomod._children(fomod._child(group, "plugins"), "plugin")
            chosen = [] if hidden else saved_group["plugins"]
            for plugin in plugins:
                name = plugin.attrib.get("name", "").strip()
                add(mapped(fomod._child(plugin, "files")), name, name in chosen)
            fomod._apply_selected_plugin_flags(plugins, chosen, flags, set())
    conditional = fomod._child(fomod._child(root, "conditionalFileInstalls"), "patterns")
    undecided = []
    for pattern in fomod._children(conditional, "pattern"):
        dependencies = fomod._child(pattern, "dependencies")
        state = fomod._evaluate_fomod_condition(dependencies, flags, set(), None)
        rows = mapped(fomod._child(pattern, "files"), phase)
        if state is None:
            undecided.append((dependencies, rows))
        else:
            add(rows, REQUIRED_FILES, state)
    # Reading the plugin state takes seconds per mod. It matters only if such a
    # pattern can put different content where another source writes as well.
    possible: dict[str, list[str]] = {}
    for _dependencies, rows in undecided:
        for _position, target, row in rows:
            possible.setdefault(target, []).append(str(row.get("member") or ""))
    context = None
    if runtime_context_provider and any(
            len(contents(members + [row[2] for row in writers.get(target, [])])) > 1
            for target, members in possible.items()):
        context = runtime_context_provider(root)
    for dependencies, rows in undecided:
        add(rows, REQUIRED_FILES, fomod._evaluate_fomod_condition(dependencies, flags, set(), context))

    result = []
    for target, rows in sorted(writers.items()):
        checksums = [crc32.get(member.casefold()) for _mo2, _vortex, member, _option in rows]
        # Vortex keeps targets apart which differ in upper and lower case.
        if target in uncertain or None in checksums or len(spelling[target]) > 1:
            uncertain.add(target)
            continue
        numbers = range(len(rows))
        result.append(_Target(
            next(iter(spelling[target])), checksums, [row[3] for row in rows],
            max(numbers, key=lambda number: rows[number][0]), max(numbers, key=lambda number: rows[number][1])))
    return result, not_chosen - set(writers) - uncertain
