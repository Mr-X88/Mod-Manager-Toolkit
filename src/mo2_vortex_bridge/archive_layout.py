# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Decide which file of an archive goes where, the way MO2 and Vortex do.

Nothing is unpacked or written here. The rules follow the source code of both
managers: ``ArchiveStructure``/``XmlScriptInstaller`` (Nexus-Mods/fomod-installer),
``gameSupport.ts`` (Nexus-Mods/Vortex), ``installerquick.cpp`` and
``fomodinstallerdialog.cpp`` (ModOrganizer2).
"""
from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from zlib import crc32

from . import fomod_reconstruction as fomod

_VORTEX_FOLDERS = (
    "distantlod", "textures", "meshes", "music", "shaders", "video", "interface", "fonts", "scripts",
    "facegen", "menus", "lodsettings", "lsdata", "sound", "strings", "trees", "asi", "tools", "calientetools",
)
_SCRIPT_EXTENDERS = {
    "skyrim": "skse", "skyrimse": "skse", "skyrimvr": "skse", "enderal": "skse", "enderalspecialedition": "skse",
    "fallout3": "fose", "falloutnv": "nvse", "fallout4": "f4se", "fallout4vr": "f4se", "oblivion": "obse",
    "nehrim": "obse", "morrowind": "mwse", "starfield": "sfse",
}
_MO2_FOLDERS = {
    "fonts", "interface", "menus", "meshes", "music", "scripts", "shaders", "sound", "strings", "textures", "trees",
    "video", "facegen", "materials", "distantlod", "asi", "tools", "mcm", "distantland", "mits", "dllplugins",
    "calientetools", "netscriptframework", "shadersfx",
}
_MO2_GAME_FOLDERS = {
    "skyrimse": {"nemesis_engine", "platform", "grass", "lightplacer", "mainmenuwallpapers", "mainmenuvideo",
                 "pbrmaterialobjects", "pbrnifpatcher", "pbrtexturesets", "pandora_engine"},
    "skyrim": {"skyproc patchers", "nemesis_engine"},
    "skyrimvr": {"nemesis_engine", "lightplacer"},
    "enderal": {"skyproc patchers"},
    "enderalspecialedition": {"nemesis_engine"},
    "fallout4": {"aaf"}, "fallout4vr": {"aaf"},
    "starfield": {"aaf", "geometries"},
    "falloutnv": {"config", "keywords", "baseobjectswapper", "racemenupresets", "devkit"},
    "morrowind": {"icons", "bookart", "splash", "animations"},
}
_MO2_FILES = {".esp", ".esm", ".esl", ".bsa", ".ba2", ".modgroups", ".ini"}
_TEXT_FILES = {".txt", ".pdf", ".md", ".jpg", ".jpeg", ".png", ".bmp"}
_GAME_IDS = {"skyrimspecialedition": "skyrimse", "newvegas": "falloutnv", "enderalse": "enderalspecialedition"}


class CannotInstall(Exception):
    """This archive has no result that is certain; the text tells the user why."""


class SkippedByUser(CannotInstall):
    """The user does not want this mod."""


@dataclass
class InstallPlan:
    """``files`` maps every target to its archive member."""
    files: dict[str, str]
    fomod_steps: dict[str, Any] | None = None  # the answers as FOMOD Plus saves them


def game_key(game_id: Any) -> str:
    value = str(game_id or "").strip().casefold()
    return _GAME_IDS.get(value, value)


def module_config_member(archive: Any) -> str | None:
    """Return the ModuleConfig.xml, or None for an archive without installer."""
    names = [name for name in archive.list_files() if f"/{name.casefold()}".endswith("/fomod/moduleconfig.xml")]
    if len(names) > 1:
        raise CannotInstall("the archive contains more than one FOMOD installer")
    if not names and any(re.search(r"(^|/)fomod/script\.cs$", name.casefold()) for name in archive.list_files()):
        raise CannotInstall("the archive uses a C# installer script, which the Toolkit does not run")
    return names[0] if names else None


def _strip(files: list[str], prefix: str) -> dict[str, str]:
    """Remove ``prefix`` from the targets; files outside of it keep their path."""
    return {name[len(prefix):].lstrip("/") if name.startswith(prefix) else name: name for name in files}


def _without_data_folder(targets: dict[str, str], game: str) -> dict[str, str]:
    """Vortex leaves out a Data folder at the start of every target, also in a FOMOD."""
    if game not in _SCRIPT_EXTENDERS or game == "starfield":
        return targets
    folder = "data files/" if game == "morrowind" else "data/"
    return {target[len(folder):] if target.casefold().startswith(folder) else target: member
            for target, member in targets.items()}


def _single_folder(files: list[str]) -> str:
    """Return the folder that holds the complete archive, or an empty string."""
    tops = {name.split("/", 1)[0] for name in files}
    return next(iter(tops)) + "/" if len(tops) == 1 and all("/" in name for name in files) else ""


def _vortex_prefix(files: list[str], game: str) -> str | None:
    """Return the folder above the first known game file, None if there is no such file."""
    folders = ["fomod"]
    patterns: list[str] = []
    if game in _SCRIPT_EXTENDERS and game != "starfield":
        folders += [*_VORTEX_FOLDERS, _SCRIPT_EXTENDERS[game]]
        folders += ["SkyProc Patchers"] if game in {"skyrim", "enderal"} else []
        patterns = [r"[^/]*\.(?:esp|esm|esl|bsa|ba2)$"]
    patterns += [f"(?:^|/){re.escape(name)}(?:/|$)" for name in folders]
    known = re.compile("|".join(patterns), re.IGNORECASE)
    # Vortex takes the first match in the order in which Windows lists the unpacked files.
    for name in sorted(files, key=lambda value: value.upper().split("/")):
        if name.casefold().startswith("__macosx"):
            continue
        match = known.search(name)
        if match:
            return name[:match.start()]
    return None


def _mo2_base(files: list[str], game: str) -> str | None:
    """Return the folder MO2's simple installer uses, None if it would ask the user."""
    extender = _SCRIPT_EXTENDERS.get(game)
    if extender is None:
        return None
    folders = _MO2_FOLDERS | _MO2_GAME_FOLDERS.get(game, set()) | {extender}
    base = ""
    while True:
        inside = [name[len(base):] for name in files]
        top_folders = {name.split("/", 1)[0].casefold() for name in inside if "/" in name}
        top_files = [name for name in inside if "/" not in name]
        if top_folders & folders or any(PurePosixPath(name).suffix.casefold() in _MO2_FILES for name in top_files):
            return base
        if (top_folders == {"data"} and top_files
                and all(PurePosixPath(name).suffix.casefold() in _TEXT_FILES for name in top_files)):
            return base + next(name for name in inside if "/" in name).split("/", 1)[0] + "/"
        nested = _single_folder(inside)
        if not nested:
            return None
        base += nested


def plan_plain_archive(archive: Any, manager: str, game_id: Any, *, root_mod: bool = False,
                       source_manager: str = "") -> InstallPlan:
    """Plan an archive without installer.

    With several variants in the archive MO2 would ask the user. Vortex never
    asks, so a mod that comes from Vortex gets the files it has there.
    """
    files = list(archive.list_files())
    if not files:
        raise CannotInstall("the archive contains no files")
    if archive._ambiguous_members:
        raise CannotInstall("the archive contains two files with the same name")
    game = game_key(game_id)
    if root_mod:  # belongs beside the game's exe, so a Data folder must stay
        folder = _single_folder(files)
        return InstallPlan(_strip(files, "" if folder.casefold() == "data/" else folder))
    if manager == "Vortex":
        return InstallPlan(_without_data_folder(_strip(files, _vortex_prefix(files, game) or ""), game))
    base = _mo2_base(files, game)
    if base is None:
        # MO2 opens its manual dialog here. One data folder leaves nothing to decide.
        base = _vortex_prefix(files, game)
        if base is None:
            base = _single_folder(files)
        elif any(not name.startswith(base) for name in files) and any(
                # The prefix ends with or without a slash, depending on the file that was found.
                prefix is not None and prefix.rstrip("/") != base.rstrip("/")
                for prefix in (_vortex_prefix([name], game) for name in files)):
            if source_manager.casefold() == "vortex":
                return plan_plain_archive(archive, "Vortex", game_id)
            raise CannotInstall("the archive contains several variants without an installer")
    return InstallPlan(_strip(files, base))


def plan_installed_files(archive: Any, folder: Path) -> InstallPlan | None:
    """Plan the files of ``archive`` that are installed in the mod folder of the source.

    This shows what the user has chosen when the archive alone does not. A file
    that was changed later gets its original; files that are not from the archive
    are left out. None means that the folder does not give a certain result.
    """
    index = archive.file_index()
    by_size: dict[int, list[str]] = {}
    by_name: dict[str, list[str]] = {}
    for member, size in archive.list_files().items():
        by_size.setdefault(int(size), []).append(member)
        by_name.setdefault(member.rsplit("/", 1)[-1].casefold(), []).append(member)
    files: dict[str, str] = {}
    proven = False
    for current, _folders, names in os.walk(folder, followlinks=False):
        for name in names:
            path = Path(current) / name
            target = path.relative_to(folder).as_posix()
            ending = f"/{target.casefold()}"
            found = []
            same_size = by_size.get(path.stat().st_size, [])
            if same_size:
                checksum = 0
                with path.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        checksum = crc32(chunk, checksum)
                found = [member for member in same_size if index.crc_for(member) == checksum]
            if found:
                # Equal files are interchangeable; the one in the same place is only nicer to read.
                files[target] = next((member for member in found if f"/{member.casefold()}".endswith(ending)), found[0])
                proven = proven or path.stat().st_size > 0
                continue
            originals = [member for member in by_name.get(name.casefold(), [])
                         if f"/{member.casefold()}".endswith(ending)]
            if len(originals) > 1:
                return None
            if originals:
                files[target] = originals[0]
    if not proven or any(member.casefold() in archive._ambiguous_members for member in files.values()):
        return None
    return InstallPlan(files)


def plan_fomod_archive(archive: Any, config: str, root: ET.Element, answers: dict[str, Any], manager: str,
                       game_id: Any, context: dict[str, Any] | None) -> InstallPlan:
    """Plan the files that these answers install.

    ``answers`` has the pages and groups in the positions of FOMOD Plus. With
    equal priority MO2 takes the last source in the XML, Vortex the one with the
    greater source path. Vortex installs in three phases, but only for single files.
    """
    if archive._ambiguous_members:
        raise CannotInstall("the archive contains two files with the same name")
    files, index, directories = archive.list_files(), archive.file_index(), set(archive._directories)
    prefix = str(PurePosixPath(config).parent.parent)
    prefix = "" if prefix == "." else prefix
    position = {id(element): number for number, element in enumerate(root.iter())}
    winners: dict[str, tuple[tuple[Any, ...], str, str]] = {}
    phase = 10 ** 9

    def add(parent: ET.Element | None, offset: int = 0, chosen: bool = True, usable: bool | None = True) -> None:
        for descriptor in () if parent is None else parent:
            kind = fomod._local(descriptor.tag)
            if kind not in {"file", "folder"}:
                continue
            always, if_usable = (str(descriptor.attrib.get(name, "false")).strip().casefold() == "true"
                                 for name in ("alwaysInstall", "installIfUsable"))
            if not chosen and not always:
                if not if_usable or usable is False:
                    continue
                if usable is None:
                    raise CannotInstall("a condition of the FOMOD installer could not be checked")
            wrapper = ET.Element("files")
            wrapper.append(descriptor)
            for row in fomod._map_file_descriptors(wrapper, files, prefix, set(), index, directories):
                if row.get("unsupported") and "invalid" in str(row["unsupported"]):
                    raise CannotInstall("the FOMOD installer contains an invalid file entry")
                target = str(row.get("target") or "").replace("\\", "/").strip("/")
                if not target or not row.get("member"):
                    continue  # both managers go on when the archive lacks a file
                member, priority = str(row["member"]), int(row.get("priority") or 0)
                rank = ((priority + (offset if kind == "file" else 0), member.replace("/", "\\"))
                        if manager == "Vortex" else (priority, position[id(descriptor)]))
                current = winners.get(target.casefold())
                if current is None or rank >= current[0]:
                    winners[target.casefold()] = (rank, target, member)

    add(fomod._child(root, "requiredInstallFiles"), -phase)
    flags: dict[str, str] = {}
    steps = fomod._children(fomod._child(root, "installSteps"), "installStep")
    if len(steps) != len(answers["steps"]):
        raise CannotInstall("the saved FOMOD choice belongs to another version of the installer")
    for step, saved_step in zip(steps, answers["steps"]):
        groups = fomod.groups_in_fomod_plus_order(fomod._child(step, "optionalFileGroups"))
        if len(groups) != len(saved_step["groups"]):
            raise CannotInstall("the saved FOMOD choice belongs to another version of the installer")
        visible = fomod._child(step, "visible")
        shown = True if visible is None else fomod._evaluate_fomod_condition(visible, flags, set(), context)
        if shown is None:
            shown = any(group["plugins"] for group in saved_step["groups"])
        for group, saved_group in zip(groups, saved_step["groups"]):
            plugins = fomod._children(fomod._child(group, "plugins"), "plugin")
            names = saved_group["plugins"] if shown else []
            for plugin in plugins:
                kind, _error = fomod._resolve_plugin_type(plugin, flags, set(), runtime_context=context)
                add(fomod._child(plugin, "files"), chosen=plugin.attrib.get("name", "").strip() in names,
                    usable=shown and (None if kind is None else kind != "notusable"))
            fomod._apply_selected_plugin_flags(plugins, names, flags, set())
    patterns = fomod._child(fomod._child(root, "conditionalFileInstalls"), "patterns")
    for pattern in fomod._children(patterns, "pattern"):
        state = fomod._evaluate_fomod_condition(fomod._child(pattern, "dependencies"), flags, set(), context)
        if state is None:
            raise CannotInstall("a condition of the FOMOD installer could not be checked")
        if state:
            add(fomod._child(pattern, "files"), phase)
    if not winners:
        raise CannotInstall("the FOMOD choice installs no files")
    targets = {target: member for _rank, target, member in winners.values()}
    return InstallPlan(_without_data_folder(targets, game_key(game_id)) if manager == "Vortex" else targets, answers)


def with_plugin_files(profile: Any, members: dict[str, bytes] | None) -> dict[str, Any]:
    """Return the profile with the plugin lists that the package carries as files.

    A profile that was exported from Vortex has its ``plugins.txt`` and
    ``loadorder.txt`` only there, not in the profile record itself.
    """
    from .profile_data import profile_data_metadata

    profile = dict(profile) if isinstance(profile, dict) else {}
    declared = profile_data_metadata(profile).get("pluginOrderFiles")
    texts = {str(name).rsplit("/", 1)[-1].casefold(): members[name].decode("utf-8-sig", errors="replace")
             for name in (declared if isinstance(declared, list) else []) if name in (members or {})}
    settings = dict(profile["settings"]) if isinstance(profile.get("settings"), dict) else {}
    if not settings.get("pluginsTxt") and "plugins.txt" in texts:
        profile["settings"] = {**settings, "pluginsTxt": texts["plugins.txt"]}
    if not profile.get("pluginOrder") and "loadorder.txt" in texts:
        lines = (line.strip().lstrip("*") for line in texts["loadorder.txt"].splitlines())
        profile["pluginOrder"] = [line for line in lines if line and not line.startswith(("#", ";"))]
    return profile


def plugin_context(profile: Any, manager: str, manager_version: Any = None, game_id: Any = None) -> dict[str, Any]:
    """Describe the plugins of the transferred profile for the conditions of an installer.

    The target gets exactly this profile, so a plugin which is not in its list is
    missing there. Without a plugin list nothing is known.
    """
    from .fomod_runtime_context import _VORTEX_FALLOUT4_PLUGIN_FORMAT_GAMES, _loaded_by_game

    profile = profile if isinstance(profile, dict) else {}
    settings = profile.get("settings") if isinstance(profile.get("settings"), dict) else {}
    text = settings.get("pluginsTxt")
    rows = [line.strip() for line in str(text or "").splitlines() if line.strip() and not line.startswith(("#", ";"))]
    starred = any(row.startswith("*") for row in rows)
    # These games load DLC and Creation Club files themselves, also with an empty plugins.txt.
    marker_format = starred or game_key(game_id) in _VORTEX_FALLOUT4_PLUGIN_FORMAT_GAMES
    order = [str(name).strip() for name in profile.get("pluginOrder") or [] if isinstance(name, str)]
    states = {name.casefold(): "Inactive" for name in order}
    states.update({row.lstrip("*").strip().casefold(): "Active" if row.startswith("*") or not starred else "Inactive"
                   for row in rows})

    class Plugins(dict):
        def get(self, key: Any, default: Any = None) -> Any:
            name = str(key).replace("\\", "/").rsplit("/", 1)[-1].casefold()
            if _loaded_by_game(name, marker_format=marker_format) and (name in states or not order or not name.startswith("cc")):
                return "Active"
            if rows:
                return states.get(name, "Missing")
            return "Missing" if order and name not in states else default  # listed, but active or not is unknown

    return {"plugins": Plugins(), "files": {}, "gameDependencyPolicy": "unknown",
            # MO2 always reports this version to an installer.
            "fommVersion": "0.13.21" if manager == "MO2" else (str(manager_version) if manager_version else None)}


def read_installer(archive_path: Path) -> tuple[Any, str | None, ET.Element | None]:
    """Open an archive and return its reader, ModuleConfig.xml name and content."""
    from .fomod_xml import parse_fomod_xml_bytes

    try:
        archive = fomod.shared_archive_reader(archive_path)
        config = module_config_member(archive)
        return archive, config, parse_fomod_xml_bytes(archive.read_member(config)) if config else None
    except CannotInstall:
        raise
    except (OSError, RuntimeError, ValueError, ET.ParseError) as exc:
        raise CannotInstall(f"the archive could not be read: {exc}") from exc
