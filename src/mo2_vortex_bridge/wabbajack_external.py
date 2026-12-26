"""Hand the missing downloads of a Wabbajack list to Wabbajack or to MO2.

Wabbajack gets a list with only the mods that the target manager needs, and
folders beside the mod folder of that manager. MMT then imports the finished
mods. The manager's own folders are never used: Wabbajack deletes unknown files
where it installs, and marks every other archive in its download folder as
removed, which hides it in MO2.

MO2 gets a build file for the plugin "MO2 Collection Installer" (Nexus Mods,
tool 2350). Both programs download with the user's own account.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Iterable

from .nexus_file_contents import nexus_file
from .wabbajack import resolve_wabbajack_cli, safe_filename, xxhash64_base64
from .wabbajack_plan import FOMOD_COMPLETE, ModPlan, WabbajackPlan, write_reduced_list

MO2_COLLECTION_INSTALLER_PAGE = "https://www.nexusmods.com/site/mods/2350"
_PLUGIN_FOLDER = "mo2_collection_installer"
_FOLDER_NAME = "MMT Wabbajack Downloads"


# ---- Wabbajack ----
def wabbajack_program(cli_path: str) -> Path:
    """Return the Wabbajack window program that belongs to the CLI."""
    command, _folder = resolve_wabbajack_cli(cli_path)
    folder = Path(command[-1]).parent
    for candidate in (folder.parent / "Wabbajack.exe", folder / "Wabbajack.exe"):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"Wabbajack.exe not found next to {folder}")


def _special_folders() -> list[Path]:
    """Return folders in which Wabbajack refuses to work, such as Documents."""
    names = ("USERPROFILE", "APPDATA", "LOCALAPPDATA", "PUBLIC", "ProgramData", "ProgramFiles",
             "ProgramFiles(x86)", "ProgramW6432", "SystemRoot")
    values = [os.environ.get(name, "") for name in names]
    try:
        import winreg

        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
            for index in range(winreg.QueryInfoKey(key)[1]):
                name, value, _kind = winreg.EnumValue(key, index)
                if not name.startswith("{"):  # Wabbajack does not know these, e.g. Downloads
                    values.append(os.path.expandvars(str(value)))
    except (ImportError, OSError):
        pass
    return [Path(value) for value in values if value and Path(value).is_absolute()]


def _inside(path: Path, folder: Path) -> bool:
    parts = [part.casefold() for part in Path(os.path.abspath(path)).parts]
    outer = [part.casefold() for part in Path(os.path.abspath(folder)).parts]
    return parts[:len(outer)] == outer


def manager_folders(
    target: str, args: Iterable[Any], logger: logging.Logger,
) -> tuple[Path | None, Path | None]:
    """Ask the target manager for its mod and game folder; nothing is changed."""
    values = list(args)
    try:
        if target == "mo2":
            from .mo2_instance import mo2_game_folder, mo2_instance_paths, resolve_mo2_instance

            instance = resolve_mo2_instance(values[0])
            return Path(mo2_instance_paths(instance)["mods"]), mo2_game_folder(instance)
        from .root_injector import resolve_vortex_game_root
        from .vortex_direct import _resolve_staging_folder, _resolve_vortex_game_id
        from .vortex_leveldb import load_vortex_leveldb_state

        root = Path(str(values[0])).expanduser().resolve()
        state = load_vortex_leveldb_state(root, logger)
        game = _resolve_vortex_game_id(state, str(values[1]), "")
        return _resolve_staging_folder(state, root, game), resolve_vortex_game_root(state, game)
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        logger.warning("The folders of the target manager are not available: %s", exc)
        return None, None


def external_folders(
    program: Path, downloads_root: str | Path, manager_mods: Path | None = None, used: Iterable[str | Path] = (),
) -> tuple[Path, Path]:
    """Return an installation and a download folder that Wabbajack accepts.

    They lie beside ``manager_mods`` if possible. ``used`` names folders with
    downloads of the managers and the browser, which Wabbajack must not get.
    """
    special = _special_folders()
    home = program.parent
    if re.fullmatch(r"\d+(?:\.\d+)+", home.name):
        home = home.parent

    def allowed(path: Path) -> bool:
        return not any(_inside(path, folder) for folder in (*special, home))
    bases = [home.parent / _FOLDER_NAME, Path(os.environ.get("SystemDrive", "C:") + os.sep) / _FOLDER_NAME]
    if manager_mods is not None:
        bases.insert(0, manager_mods.parent / _FOLDER_NAME)
    base = next((path for path in bases if allowed(path)), bases[-1])
    downloads = Path(downloads_root)
    shared = any(_inside(downloads, Path(folder)) or _inside(Path(folder), downloads) for folder in used)
    return base / "install", downloads if allowed(downloads) and not shared else base / "downloads"


def _remember_folders(list_file: Path, install: Path, downloads: Path) -> bool:
    """Preset both folders for this one list, as Wabbajack does after an install."""
    settings = Path(os.environ.get("LOCALAPPDATA", "")) / "Wabbajack" / "saved_settings"
    if not settings.is_absolute() or not settings.is_dir():
        return False
    key = base64.b64decode(xxhash64_base64(list_file.name.encode("utf-8"))).hex()
    (settings / f"install-settings-{key}.json").write_text(json.dumps({
        "ModListLocation": str(list_file), "InstallLocation": str(install),
        "DownloadLocation": str(downloads), "Metadata": None,
    }, indent=2), encoding="utf-8")
    return True


def start_wabbajack(plan: WabbajackPlan, cli_path: str, title: str, logger: logging.Logger) -> None:
    """Open Wabbajack with the mods that the target manager needs."""
    program = wabbajack_program(cli_path)
    install, downloads = Path(plan.install_root), Path(plan.downloads_root)
    install.mkdir(parents=True, exist_ok=True)
    downloads.mkdir(parents=True, exist_ok=True)
    list_file = install.parent / safe_filename(f"MMT - {title}", ".wabbajack")
    source = Path(plan.list_file)
    if write_reduced_list(source, list_file, plan, logger) == source:
        shutil.copyfile(source, list_file)  # everything is needed
    preset = _remember_folders(list_file, install, downloads)
    subprocess.Popen([str(program), str(list_file)], cwd=str(program.parent), close_fds=True)
    logger.info(
        "Opened Wabbajack: mods=%d missing_downloads=%d folders_preset=%s install=%s downloads=%s",
        sum(not mod.supplied for mod in plan.mods), len(plan.missing), preset, install, downloads)


# ---- MO2 Collection Installer ----
def mo2_downloads(plan: WabbajackPlan) -> list[ModPlan]:
    """Return the missing mods that MO2 can install completely by itself.

    These have no FOMOD, or their choices are known. The plugin skips files that
    are installed already, so second variants are not included.
    """
    result = []
    for mod in plan.mods:
        file = nexus_file(mod.archives[0]["link"]) if len(mod.archives) == 1 else None
        if (file and file[0] != "site" and mod.missing and mod.archive_possible
                and not mod.supplied and not mod.target
                and (mod.fomod != FOMOD_COMPLETE or mod.selections)):
            result.append(mod)
    return result


def _choices(selections: list[dict[str, Any]]) -> dict[str, Any]:
    steps: list[dict[str, Any]] = []
    for item in selections:
        if item.get("visibility") is False:
            continue  # the installer does not show this group
        name = str(item.get("stepName") or "")
        if not steps or steps[-1]["name"] != name:
            steps.append({"name": name, "groups": []})
        steps[-1]["groups"].append({
            "name": str(item.get("groupName") or ""),
            "choices": [{"name": str(plugin)} for plugin in item.get("selectedPlugins") or []]})
    return {"type": "fomod", "options": steps}


def write_mo2_build(plan: WabbajackPlan, output: Path) -> int:
    """Write the build file of the plugin and return the number of mods."""
    rows: list[tuple[str, dict[str, Any]]] = []
    domains = []
    for mod in mo2_downloads(plan):
        link = mod.archives[0]["link"]
        domain, mod_id, file_id = nexus_file(link)
        domains.append(domain)
        row = {"installed_name": mod.folder, "nexus_mod_id": mod_id, "nexus_file_id": file_id, "files_url": link}
        if mod.fomod == FOMOD_COMPLETE:
            row["choices"] = _choices(mod.selections)
        rows.append((domain, row))
    if not rows:
        return 0
    game = max(set(domains), key=domains.count)
    mods = [row for domain, row in rows if domain == game]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps({
        "format": "download-source-reference", "format_version": 1, "nexus_game_domain": game, "mods": mods,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(mods)


def _mo2_program(instance: str) -> tuple[Path, list[str]]:
    from .mo2_instance import mo2_instance_paths, resolve_mo2_instance

    root = Path(resolve_mo2_instance(instance))
    paths = mo2_instance_paths(root)
    program = Path(str(paths.get("executable") or "")).resolve()
    if not program.is_file():
        raise FileNotFoundError(f"ModOrganizer.exe not found for {root}")
    ini = paths.get("ini")
    portable = not ini or os.path.normcase(Path(ini).resolve().parent) == os.path.normcase(program.parent)
    return program, [] if portable else ["--instance", root.name]


def mo2_plugin_available(instance: str) -> bool:
    program, _arguments = _mo2_program(instance)
    return (program.parent / "plugins" / _PLUGIN_FOLDER / "__init__.py").is_file()


def start_mo2(instance: str, logger: logging.Logger) -> None:
    """Open MO2 unless it is running already."""
    from .vortex_direct import find_running_mod_managers

    if "MO2" in find_running_mod_managers():
        return
    program, arguments = _mo2_program(instance)
    subprocess.Popen([str(program), *arguments], cwd=str(program.parent), close_fds=True)
    logger.info("Opened MO2 for the downloads of a Wabbajack list: %s", program)
