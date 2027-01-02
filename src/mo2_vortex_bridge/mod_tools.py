"""MMTools list: register the programs of known mods as tools in MO2 and Vortex.

After a transfer every enabled mod of the target profile is compared with the
list by its Nexus mod ID. A listed mod that contains the listed .exe becomes a
tool of the target manager. A tool with the same .exe name is never added twice;
only its path is corrected when it is not the start location of the list.

The start location is where the manager deploys the file, or the mod folder if
the list says so. MO2 deploys virtually and only while a program runs: Root
Builder copies the ``Root`` files into the game folder, and everything else
exists only inside the virtual Data folder. MO2 cannot start a path which it
has not created yet, so for these files the entry must name the mod folder; MO2
itself turns ``mods/<mod>/x.exe`` into ``<game>/Data/x.exe`` at the start.

Tools belong to all profiles of a manager. A path that works for the profile
used so far is therefore not replaced by one that does not exist yet.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterable, NamedTuple

from .mo2_instance import mo2_game_folder, mo2_instance_paths
from .root_injector import VORTEX_ENGINE_INJECTOR_ID, is_root_builder_installed, user_root_mod_list_root
from .user_notifications import user_note

TOOL_LIST_DIRNAME = "MMTools list"
TOOL_LIST_FILENAME = "mm_tools.txt"


class ModTool(NamedTuple):
    nexus_id: str
    exe: str
    name: str
    from_mod_folder: bool = False


DEFAULT_TOOLS = (
    ModTool("30379", "skse64_loader.exe", "Skyrim Script Extender (SKSE64)"),
    ModTool("133232", "Pandora Behaviour Engine+.exe", "Pandora Behaviour Engine Plus", True),
    ModTool("60033", "Nemesis Unlimited Behavior Engine.exe", "Project New Reign - Nemesis Unlimited Behavior Engine"),
    ModTool("3038", "GenerateFNISforUsers.exe", "Fores New Idles in Skyrim SE"),
    ModTool("164", "SSEEdit.exe", "SSEEdit"),
    ModTool("52313", "EasyNPC.exe", "EasyNPC"),
)
_OLD_COLUMNS = "#   Nexus mod ID | name of the .exe | name shown in MO2 and Vortex\n"
_COLUMNS = """\
#   Nexus mod ID | name of the .exe | name shown in MO2 and Vortex | start from the mod folder
# Start from the mod folder: true = from the mod's own folder of MO2 or Vortex,
# false = from the place in the game folder where the manager deploys it.
"""
_HEADER = f"""\
# MMTools list. One tool per line:
{_COLUMNS}# After a transfer MMT adds these programs as tools if the mod is enabled in the
# target profile. The .exe may be in a subfolder of the mod.
# Lines beginning with #, ; or // are comments.
"""
# Vortex already knows these tools of the game under fixed IDs. With the same ID
# its own entry is filled in instead of a second one appearing beside it.
_VORTEX_TOOL_IDS = {"skyrimse": {
    "skse64_loader.exe": "skse64", "generatefnisforusers.exe": "FNIS", "sseedit.exe": "SSEEdit",
}}


# -- list ----------------------------------------------------------------------

def ensure_tool_list(root: str | Path | None = None) -> Path:
    """Create the editable list on first use and return its path."""
    path = Path(root if root is not None else user_root_mod_list_root()) / TOOL_LIST_DIRNAME / TOOL_LIST_FILENAME
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_HEADER + "".join(f"{_line(tool)}\n" for tool in DEFAULT_TOOLS), encoding="utf-8")
        return path
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    if _OLD_COLUMNS in text:  # list of an earlier version, without the start location
        lines = text.replace(_OLD_COLUMNS, _COLUMNS).splitlines()
        path.write_text("".join(
            f"{_line(tool) if (tool := _parse(line)) and line.count('|') < 3 else line}\n" for line in lines),
            encoding="utf-8")
    return path


def _line(tool: ModTool) -> str:
    return f"{tool.nexus_id} | {tool.exe} | {tool.name} | {'true' if tool.from_mod_folder else 'false'}"


def _parse(line: str) -> ModTool | None:
    """Read one tool; None for anything else. Without a start location the built-in one counts."""
    nexus_id, exe, name, start = (*(part.strip() for part in line.split("|", 3)), "", "", "")[:4]
    if not re.fullmatch(r"[0-9]+", nexus_id) or not re.fullmatch(r'[^\\/:*?"<>|]+\.exe', exe, re.IGNORECASE):
        return None
    if start.casefold() not in {"", "true", "false"}:
        return None
    from_mod_folder = start.casefold() == "true" if start else any(
        tool.from_mod_folder for tool in DEFAULT_TOOLS
        if (tool.nexus_id, tool.exe.casefold()) == (nexus_id, exe.casefold()))
    return ModTool(nexus_id, exe, name or exe[:-4], from_mod_folder)


def load_tool_list(logger: logging.Logger, root: str | Path | None = None) -> list[ModTool]:
    try:
        lines = ensure_tool_list(root).read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError as exc:
        logger.warning("The MMTools list could not be read; the built-in entries are used: %s", exc)
        return list(DEFAULT_TOOLS)
    tools: dict[tuple[str, str], ModTool] = {}
    for line in map(str.strip, lines):
        if not line or line.startswith(("#", ";", "//")):
            continue
        tool = _parse(line)
        if tool is None:
            logger.warning("Ignoring an invalid line in the MMTools list: %r", line)
            continue
        tools.setdefault((tool.nexus_id, tool.exe.casefold()), tool)
    return list(tools.values())


# -- shared --------------------------------------------------------------------

def _find_exe(folder: Path, exe: str) -> str | None:
    """Return the path of ``exe`` inside ``folder``; the least nested one wins."""
    found = [
        (Path(current) / name).relative_to(folder).as_posix()
        for current, _dirs, names in os.walk(folder) for name in names if name.casefold() == exe.casefold()
    ]
    return min(found, key=lambda path: (path.count("/"), path.casefold()), default=None)


def _key(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _inside(path: str | Path, folder: str | Path) -> bool:
    return _key(path).startswith(_key(folder) + os.sep)


def _exe_name(path: Any) -> str:
    return PureWindowsPath(str(path or "")).name.casefold()


def _record(results: list[dict[str, str]], logger: logging.Logger, manager: str, tool: ModTool,
            action: str, path: str, previous: str = "") -> None:
    results.append({"tool": tool.name, "exe": tool.exe, "action": action, "path": path, "previousPath": previous})
    extra = None
    if action != "unchanged":
        extra = user_note("mm_tools_notice", [f"{manager}: {tool.name} ({tool.exe}) => {action}: {path}"])
    logger.info("MMTools %s: %s %s path=%s previous=%s", manager, tool.name, action, path, previous or "-", extra=extra)


# -- MO2 -----------------------------------------------------------------------

def _ini_decode(raw: str) -> str:
    raw = raw.strip()
    if len(raw) > 1 and raw[0] == raw[-1] == '"':
        raw = raw[1:-1]
    # Older MO2 versions write other characters as UTF-16 units (\xe4).
    text = re.sub(r"\\(?:x([0-9a-fA-F]{1,4})|(.))",
                  lambda item: chr(int(item[1], 16)) if item[1] else item[2], raw)
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def _ini_encode(text: str) -> str:
    """Write a value so that MO2 with Qt 5 and with Qt 6 reads the same text."""
    result, after_escape = "", False
    units = text.encode("utf-16-le", "surrogatepass")
    for low, high in zip(units[::2], units[1::2]):
        code = high << 8 | low
        character = chr(code)
        # A hex digit directly after \xe4 would be read as part of that code.
        after_escape = code < 32 or code > 126 or (after_escape and character in "0123456789abcdefABCDEF")
        result += f"\\x{code:x}" if after_escape else f"\\{character}" if character in '\\"' else character
    return f'"{result}"' if re.search(r'[;,="]', text) or text != text.strip() else result


def _enabled_mo2_mods(profile: Path, mods: Path, wanted: set[str]) -> list[tuple[str, Path]]:
    """Return (Nexus ID, folder) of the listed and enabled mods, highest priority first."""
    result = []
    for line in (profile / "modlist.txt").read_text(encoding="utf-8-sig", errors="replace").splitlines():
        folder = mods / line[1:].strip()
        if not line.startswith("+") or not line[1:].strip():
            continue
        try:
            meta = (folder / "meta.ini").read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        found = re.search(r"^\s*modid\s*=\s*\"?(\d+)", meta, re.IGNORECASE | re.MULTILINE)
        if found and found[1] in wanted:
            result.append((found[1], folder))
    return result


def register_mo2_tools(instance: str | Path, profile: str | Path, logger: logging.Logger,
                       transferred_ids: Iterable[str] = ()) -> list[dict[str, str]]:
    """Add or correct the executables of one MO2 instance. MO2 must be closed.

    ``transferred_ids`` also covers a mod whose files the user had placed
    directly in the game folder: it has no mod folder in MO2.
    """
    results: list[dict[str, str]] = []
    paths = mo2_instance_paths(instance)
    ini, mods = paths["ini"], Path(str(paths["mods"]))
    tools = load_tool_list(logger)
    if ini is None or not tools:
        return results
    installed = _enabled_mo2_mods(Path(profile), mods, {tool.nexus_id for tool in tools})
    game, transferred = mo2_game_folder(instance), {str(value) for value in transferred_ids}
    root_builder = is_root_builder_installed(instance)

    text = Path(ini).read_bytes().decode("utf-8-sig")
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip().casefold() == "[customexecutables]"), None)
    if start is None:
        lines += ["", "[customExecutables]", "size=0"]
        start = len(lines) - 2
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("[")), len(lines))
    section, tail = lines[start + 1:end], lines[end:]
    while section and not section[-1].strip():
        tail.insert(0, section.pop())
    entries: dict[int, dict[str, int]] = {}  # number of the executable -> setting -> line
    for index, line in enumerate(section):
        match = re.match(r"\s*(\d+)\\(\w+)\s*=", line)
        if match:
            entries.setdefault(int(match[1]), {})[match[2].casefold()] = index

    def value(number: int, name: str) -> str:
        index = entries[number].get(name.casefold())
        return "" if index is None else _ini_decode(section[index].split("=", 1)[1])

    def put(number: int, name: str, content: str) -> None:
        line, index = f"{number}\\{name}={content}", entries.setdefault(number, {}).get(name.casefold())
        if index is None:
            entries[number][name.casefold()] = len(section)
            section.append(line)
        else:
            section[index] = line

    changed = False
    for tool in tools:
        found = [folder / relative for nexus_id, folder in installed if nexus_id == tool.nexus_id
                 if (relative := _find_exe(folder, tool.exe))]
        if not found and game is not None and tool.nexus_id in transferred and (game / tool.exe).is_file():
            found = [game / tool.exe]
        if not found:
            continue
        target = found[0]
        parts = target.relative_to(mods).parts if _inside(target, mods) else ()
        if game is not None and root_builder and not tool.from_mod_folder and len(parts) > 2 \
                and parts[1].casefold() == "root":
            # Root Builder puts the file there before MO2 starts it. This path
            # also stays valid when the mod folder gets another name.
            target = game.joinpath(*parts[2:])
        expected = target.as_posix()
        existing = [number for number in sorted(entries) if _exe_name(value(number, "binary")) == tool.exe.casefold()]
        for number in existing:
            old = value(number, "binary")
            # Another variant of the mod with the same inner path starts the same
            # virtual file, so the entry serves its profile and this one.
            same_start = target == found[0] and len(parts) > 1 and _inside(old, mods) and os.path.isfile(old) \
                and _key(Path(*Path(os.path.normpath(old)).parts[len(mods.parts) + 1:])) == _key(Path(*parts[1:]))
            if _key(old) == _key(expected) or same_start:
                _record(results, logger, "MO2", tool, "unchanged", old)
                continue
            put(number, "binary", _ini_encode(expected))
            folder = value(number, "workingDirectory")
            if folder and (not os.path.isdir(folder) or _key(folder) == _key(os.path.dirname(old))):
                put(number, "workingDirectory", "")
            changed = True
            _record(results, logger, "MO2", tool, "path corrected", expected, old)
        if existing:
            continue
        titles = {value(number, "title").casefold() for number in entries}
        title = next(name for name in (tool.name, tool.exe[:-4], *(f"{tool.name} ({i})" for i in range(2, 999)))
                     if name.casefold() not in titles)
        number = max(entries, default=0) + 1
        for name, content in (
            ("arguments", ""), ("binary", _ini_encode(expected)), ("hide", "false"), ("ownicon", "true"),
            ("steamAppID", ""), ("title", _ini_encode(title)), ("toolbar", "false"), ("workingDirectory", ""),
        ):
            put(number, name, content)
        changed = True
        _record(results, logger, "MO2", tool, "added", expected)
    if not changed:
        return results
    size = f"size={max(entries)}"
    index = next((i for i, line in enumerate(section) if re.match(r"\s*size\s*=", line, re.IGNORECASE)), None)
    if index is None:
        section.insert(0, size)
    else:
        section[index] = size
    ini = Path(ini)
    temporary = ini.with_name(ini.name + ".mmt-tmp")
    try:
        temporary.write_bytes((newline.join([*lines[:start + 1], *section, *tail]) + newline).encode("utf-8"))
        os.replace(temporary, ini)
    finally:
        temporary.unlink(missing_ok=True)
    return results


def register_mo2_tools_after_transfer(result: dict[str, Any], manifest: dict[str, Any],
                                      logger: logging.Logger) -> dict[str, Any]:
    """Finish an import into MO2. A problem here does not undo the finished transfer."""
    instance = result.get("targetInstance")
    if not instance:
        return result
    try:
        identifiers = (mod.get("identifiers") for mod in manifest.get("mods", []) if isinstance(mod, dict))
        result["modTools"] = register_mo2_tools(instance, result["targetProfile"], logger, {
            str(item.get("nexusModId") or "") for item in identifiers if isinstance(item, dict)})
    except (OSError, UnicodeError, ValueError) as exc:
        logger.warning("The profile was transferred, but its tools could not be added to MO2: %s", exc)
    return result


# -- Vortex --------------------------------------------------------------------

def vortex_tools_patch(game_id: str, game_entry: dict[str, Any], staging: Path, mods: dict[str, Any],
                       enabled: Iterable[str], logger: logging.Logger, *, now_ms: int | None = None,
                       ) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Return the changed entries for ``settings.gameMode.discovered.<game>.tools``."""
    results: list[dict[str, str]] = []
    patch: dict[str, Any] = {}
    tools = load_tool_list(logger)
    wanted = {tool.nexus_id for tool in tools}
    installed = []
    for key in enabled:
        mod = mods.get(key) if isinstance(mods.get(key), dict) else {}
        attributes = mod.get("attributes") if isinstance(mod.get("attributes"), dict) else {}
        if str(attributes.get("modId") or "") in wanted:
            installed.append((str(attributes.get("installTime") or ""), str(attributes["modId"]), mod,
                              staging / str(mod.get("installationPath") or key)))
    installed.sort(key=lambda item: item[0], reverse=True)  # the variant installed last comes first
    raw = game_entry.get("tools")
    known = {str(key): value for key, value in raw.items() if isinstance(value, dict)} if isinstance(raw, dict) else {}
    game_path = str(game_entry.get("path") or "").strip()

    for tool in tools:
        match = next(((mod, folder, relative) for _time, nexus_id, mod, folder in installed
                      if nexus_id == tool.nexus_id and (relative := _find_exe(folder, tool.exe))), None)
        if match is None:
            continue
        mod, folder, relative = match
        # The deployed path exists after "Deploy Mods": Nemesis, FNIS and SKSE
        # only work from the game folder.
        deployed = None
        if tool.from_mod_folder:
            pass
        elif game_path and mod.get("type") == VORTEX_ENGINE_INJECTOR_ID:
            deployed = PurePosixPath(relative)
        elif game_path and not mod.get("type") and (Path(game_path) / "Data").is_dir():
            deployed = PurePosixPath("Data", relative)
        expected = str(Path(game_path, deployed) if deployed else folder / relative)

        def after_deploy() -> None:
            if deployed and not os.path.isfile(expected):
                logger.info("MMTools Vortex: %s exists only after Deploy Mods", expected,
                            extra=user_note("user_note_tools_after_deploy", [tool.name]))
        existing = [key for key, value in known.items() if _exe_name(value.get("path")) == tool.exe.casefold()]
        for key in existing:
            old = str(known[key]["path"])
            if _key(old) == _key(expected):
                _record(results, logger, "Vortex", tool, "unchanged", old)
                continue
            # The same place in another game folder belongs to a game
            # installation this Vortex instance no longer manages.
            other_game = bool(deployed) and _key(old).endswith(os.sep + _key(str(deployed)))
            if os.path.isfile(old) and not os.path.isfile(expected) and not other_game:
                logger.info("MMTools Vortex: %s still works for the deployed profile and is kept; %s exists only "
                            "after Deploy Mods", old, expected)
                _record(results, logger, "Vortex", tool, "unchanged", old)
                continue
            patch[key] = {"path": expected}
            directory = str(known[key].get("workingDirectory") or "")
            if directory and (not os.path.isdir(directory) or _key(directory) == _key(os.path.dirname(old))):
                patch[key]["workingDirectory"] = ""
            _record(results, logger, "Vortex", tool, "path corrected", expected, old)
            after_deploy()
        if existing:
            continue
        own_id = _VORTEX_TOOL_IDS.get(game_id, {}).get(tool.exe.casefold())
        base = own_id or f"mmt-{tool.nexus_id}-{re.sub('[^a-z0-9]+', '-', tool.exe[:-4].casefold()).strip('-')}"
        key = base if own_id else next(
            name for name in (base, *(f"{base}-{i}" for i in range(2, 999))) if name not in known and name not in patch)
        patch[key] = {
            "id": key, "name": tool.name, "path": expected, "custom": True, "hidden": False, "executable": None,
            "requiredFiles": [], "parameters": [], "environment": {}, "workingDirectory": "",
            "shell": False, "detach": True, "timestamp": now_ms or int(time.time() * 1000),
        }
        _record(results, logger, "Vortex", tool, "added", expected)
        after_deploy()
    return patch, results
