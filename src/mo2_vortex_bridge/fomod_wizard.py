# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""The pages of a FOMOD installer, for mods without a usable saved choice.

``FomodWizard`` holds the rules and works without a window; ``fomod_wizard_ui``
shows it.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any

from . import fomod_reconstruction as fomod
from .archive_layout import CannotInstall

_PRESELECTED = {"required", "recommended"}


@dataclass
class Option:
    name: str
    description: str
    element: ET.Element


@dataclass
class Group:
    name: str
    kind: str  # selectexactlyone, selectatmostone, selectatleastone, selectall, selectany
    options: list[Option]
    chosen: set[int] = field(default_factory=set)
    prepared: bool = False

    @property
    def single(self) -> bool:
        return self.kind in {"selectexactlyone", "selectatmostone"}


@dataclass
class Page:
    name: str
    visible: ET.Element | None
    groups: list[Group]


class FomodWizard:
    """Answers of one installer. Groups are in the positions FOMOD Plus counts."""

    def __init__(self, root: ET.Element, context: dict[str, Any] | None = None, saved: Any = None):
        self.context = context
        self._saved = self._saved_names(saved)
        self.pages: list[Page] = []
        for step in fomod._children(fomod._child(root, "installSteps"), "installStep"):
            groups = []
            for group in fomod.groups_in_fomod_plus_order(fomod._child(step, "optionalFileGroups")):
                options = [Option(plugin.attrib.get("name", "").strip(),
                                  str(getattr(fomod._child(plugin, "description"), "text", None) or "").strip(), plugin)
                           for plugin in fomod._children(fomod._child(group, "plugins"), "plugin")]
                names = [option.name for option in options]
                if "" in names or len(set(names)) != len(names):
                    raise CannotInstall("the FOMOD installer uses the same option name twice")
                groups.append(Group(group.attrib.get("name", "").strip(),
                                    str(group.attrib.get("type") or "").strip().casefold(), options))
            self.pages.append(Page(step.attrib.get("name", "").strip(), fomod._child(step, "visible"), groups))

    @staticmethod
    def _saved_names(saved: Any) -> dict[tuple[str, str], set[str]]:
        rows = saved.get("selections") if isinstance(saved, dict) else None
        return {(str(row.get("stepName") or "").strip().casefold(), str(row.get("groupName") or "").strip().casefold()):
                {str(name).strip().casefold() for name in row.get("selectedPlugins") or []}
                for row in rows or [] if isinstance(row, dict)}

    @property
    def needs_answers(self) -> bool:
        return any(group.options for page in self.pages for group in page.groups)

    def _flags(self, before: int) -> dict[str, str]:
        flags: dict[str, str] = {}
        for index in range(before):
            page = self.pages[index]
            if not self._shown(page, flags):
                continue
            for group in page.groups:
                fomod._apply_selected_plugin_flags(
                    [option.element for option in group.options],
                    [group.options[number].name for number in group.chosen], flags, set())
        return flags

    def _shown(self, page: Page, flags: dict[str, str]) -> bool:
        # An undecidable page is shown, so that the user can answer it.
        return page.visible is None or fomod._evaluate_fomod_condition(
            page.visible, flags, set(), self.context) is not False

    def is_visible(self, index: int) -> bool:
        page = self.pages[index]
        return bool(page.groups) and self._shown(page, self._flags(index))

    def neighbour(self, index: int, direction: int) -> int | None:
        """Return the next or previous visible page."""
        index += direction
        while 0 <= index < len(self.pages):
            if self.is_visible(index):
                return index
            index += direction
        return None

    def kinds(self, index: int, group: Group) -> list[str]:
        """Return required, recommended, optional, couldbeusable or notusable per option."""
        flags = self._flags(index)
        return [fomod._resolve_plugin_type(option.element, flags, set(), runtime_context=self.context)[0] or "optional"
                for option in group.options]

    def prepare(self, index: int) -> None:
        """Preselect a page like the managers do, and correct it after a change on an earlier one."""
        page = self.pages[index]
        for group in page.groups:
            kinds = self.kinds(index, group)
            usable = [number for number, kind in enumerate(kinds) if kind != "notusable"]
            if not group.prepared:
                group.prepared = True
                saved = self._saved.get((page.name.casefold(), group.name.casefold()))
                group.chosen = {number for number in usable if group.options[number].name.casefold() in saved
                                } if saved else {number for number in usable if kinds[number] in _PRESELECTED}
            group.chosen = (group.chosen & set(usable)) | {
                number for number, kind in enumerate(kinds) if kind == "required" or group.kind == "selectall"}
            if group.single and len(group.chosen) > 1:
                group.chosen = {min(group.chosen, key=lambda number: (kinds[number] != "required", number))}
            if group.kind in {"selectexactlyone", "selectatleastone"} and not group.chosen and usable:
                group.chosen = {usable[0]}

    def choose(self, index: int, group: Group, number: int | None, selected: bool = True) -> None:
        """Change one option; ``None`` empties a group which allows no choice."""
        kinds = self.kinds(index, group)
        if number is None:
            group.chosen = {item for item in group.chosen if kinds[item] == "required"}
        elif kinds[number] == "notusable" or group.kind == "selectall" or (kinds[number] == "required" and not selected):
            return
        elif group.single:
            if not any(kind == "required" for kind in kinds):
                group.chosen = {number} if selected else group.chosen - {number}
        else:
            group.chosen = group.chosen | {number} if selected else group.chosen - {number}

    def problem(self, index: int) -> Group | None:
        """Return the first group whose rule is not met."""
        return next((group for group in self.pages[index].groups
                     if group.kind in {"selectexactlyone", "selectatleastone"} and not group.chosen
                     and any(kind != "notusable" for kind in self.kinds(index, group))), None)

    def answers(self) -> dict[str, Any]:
        """Return the choice in the form FOMOD Plus saves."""
        return {"steps": [{"name": page.name, "groups": [
            {"name": group.name, "deselected": [],
             "plugins": [group.options[number].name for number in sorted(group.chosen)] if self.is_visible(index) else []}
            for group in page.groups]} for index, page in enumerate(self.pages)]}


def vortex_choices(root: ET.Element, answers: dict[str, Any]) -> dict[str, Any]:
    """Return the answers as Vortex saves them in ``installerChoices``."""
    from .vortex_archive_installer import name_choices_like_vortex

    options = []
    for step, saved_step in zip(fomod._children(fomod._child(root, "installSteps"), "installStep"), answers["steps"]):
        node = fomod._child(step, "optionalFileGroups")
        saved = {id(group): item for group, item in zip(fomod.groups_in_fomod_plus_order(node), saved_step["groups"])}
        groups = []
        for group in fomod._children(node, "group"):
            saved_group = saved[id(group)]
            names = [plugin.attrib.get("name", "").strip()
                     for plugin in fomod._children(fomod._child(group, "plugins"), "plugin")]
            groups.append({"name": group.attrib.get("name", "").strip(), "choices": [
                {"name": name, "idx": names.index(name)} for name in saved_group["plugins"]]})
        options.append({"name": step.attrib.get("name", "").strip(), "groups": groups})
    return name_choices_like_vortex(root, {"type": "fomod", "options": options})
