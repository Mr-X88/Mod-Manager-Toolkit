"""Root-mod detection and safe layout conversion for Vortex Engine Injector / MO2 Root Builder."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

from .app_paths import data_root
from .mod_file_copy import copy_mod_file_inventory, is_mo2_metadata_file

ROOT_LIST_DIRNAME = "root mods list"
ROOT_LIST_FILENAME = "nexus_mod_ids.txt"
DEFAULT_NEXUS_MOD_IDS = {"30379"}  # Skyrim Script Extender (SKSE64)
VORTEX_ENGINE_INJECTOR_ID = "dinput"
VORTEX_OVERRIDE_FILENAME = "vortex_override_instructions.json"


def project_root() -> Path:
    return data_root()


def user_root_mod_list_root() -> Path:
    """Return the per-user config root; ensure_root_mod_list adds its own subfolder."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "MO2VortexTransferBridge"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "MO2VortexTransferBridge"


def ensure_root_mod_list(project: str | Path | None = None) -> Path:
    """Create the editable Nexus-ID allowlist and return its text-file path."""
    root = Path(project) if project is not None else project_root()
    directory = root / ROOT_LIST_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / ROOT_LIST_FILENAME
    if not target.exists():
        target.write_text(
            "# One Nexus Mods mod ID per line. Lines beginning with #, ; or // are comments.\n"
            "# Default: Skyrim Script Extender (SKSE64)\n"
            "30379\n",
            encoding="utf-8",
        )
    return target


def load_root_mod_ids(project: str | Path | None = None, logger: logging.Logger | None = None) -> set[str]:
    path = ensure_root_mod_list(project)
    result: set[str] = set()
    try:
        for raw_line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("#", ";", "//")):
                continue
            # Also tolerate comma/semicolon-separated IDs for convenient editing.
            for value in line.replace(",", " ").replace(";", " ").split():
                value = value.strip()
                if value.isdigit():
                    result.add(value)
                elif logger:
                    logger.warning("Ignoring non-numeric Nexus ID in root mod allowlist: %r (%s)", value, path)
    except OSError:
        result.update(DEFAULT_NEXUS_MOD_IDS)
        if logger:
            logger.exception("Could not read root mod allowlist; built-in SKSE ID fallback remains enabled: %s", path)
    return result


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def root_mod_reasons(record: dict[str, Any], nexus_ids: set[str] | None = None) -> list[str]:
    """Return grounded reasons why a manifest record should be treated as a root mod."""
    reasons: list[str] = []
    extensions = _mapping(record.get("extensions"))
    mo2 = _mapping(extensions.get("mo2"))
    vortex = _mapping(extensions.get("vortex"))
    root_extension = _mapping(extensions.get("rootInjector"))

    if root_extension.get("isRootMod") is True:
        stored = root_extension.get("reasons")
        if isinstance(stored, list):
            reasons.extend(str(item) for item in stored if item)
        if not reasons:
            reasons.append("previously_detected_root_mod")

    if mo2.get("hasRootFolder") is True:
        reasons.append("mo2_root_builder_root_folder")

    mod_type_values = {
        str(value or "").strip().casefold()
        for value in (vortex.get("modTypeId"), record.get("modType"), vortex.get("modTypeName"))
    }
    if VORTEX_ENGINE_INJECTOR_ID in mod_type_values or mod_type_values.intersection({
        "engine injector", "engine_injector", "engine-injector"
    }):
        reasons.append("vortex_engine_injector")

    identifiers = _mapping(record.get("identifiers"))
    nexus_id = str(identifiers.get("nexusModId") or "").strip()
    if nexus_ids and nexus_id and nexus_id in nexus_ids:
        reasons.append(f"nexus_allowlist:{nexus_id}")

    # Keep reasons deterministic and avoid duplicate annotations.
    return list(dict.fromkeys(reasons))


def mark_root_mod(record: dict[str, Any], reasons: list[str], *, from_mo2: bool) -> None:
    """Mark a record as a mod that belongs beside the game's exe."""
    if not isinstance(record.get("extensions"), dict):
        record["extensions"] = {}
    extensions = record["extensions"]
    previous = _mapping(extensions.get("rootInjector"))
    extensions["rootInjector"] = {
        "isRootMod": True,
        "reasons": reasons,
        "nexusModId": str(_mapping(record.get("identifiers")).get("nexusModId") or "") or None,
        # Preserve source type so an explicit opt-out on a later import
        # can undo the Vortex dinput mapping introduced below.
        "originalModTypePresent": bool(previous.get("originalModTypePresent", "modType" in record)),
        "originalModType": previous.get("originalModType", record.get("modType")),
    }
    if from_mo2:
        record["modType"] = VORTEX_ENGINE_INJECTOR_ID


def has_mo2_root_folder(record: dict[str, Any]) -> bool:
    """Whether the mod has a Root folder in MO2, whatever the option Auto Root Injector says."""
    return _mapping(_mapping(record.get("extensions")).get("mo2")).get("hasRootFolder") is True


def contains_root_folder(folder: str | Path) -> bool:
    """Whether a mod folder keeps files in MO2's Root folder."""
    try:
        return any(
            child.is_dir() and child.name.casefold() == "root" and any(item.is_file() for item in child.rglob("*"))
            for child in Path(folder).iterdir())
    except OSError:
        return False


def annotate_manifest_for_root_mods(manifest: dict[str, Any], nexus_ids: set[str],
                                    logger: logging.Logger | None = None) -> int:
    """Annotate manifest records before import so both transfer directions share detection."""
    count = 0
    for record in manifest.get("mods", []):
        if not isinstance(record, dict):
            continue
        reasons = root_mod_reasons(record, nexus_ids)
        extensions = record.setdefault("extensions", {})
        if not isinstance(extensions, dict):
            extensions = {}
            record["extensions"] = extensions
        if reasons:
            # MO2's Root folder is the authoritative root marker. Mark its Vortex
            # equivalent as dinput so both direct and handoff imports deploy to game root.
            source_manager = str(_mapping(manifest.get("source")).get("manager") or "").casefold()
            mark_root_mod(record, reasons, from_mo2=source_manager == "mo2")
            count += 1
            if logger:
                logger.info("Auto Root Injector detected: %s reasons=%s nexus_id=%s",
                            record.get("name") or record.get("id"), ",".join(reasons),
                            _mapping(record.get("identifiers")).get("nexusModId"))
        else:
            extensions.pop("rootInjector", None)
    return count


def is_root_mod(record: dict[str, Any]) -> bool:
    return _mapping(_mapping(record.get("extensions")).get("rootInjector")).get("isRootMod") is True


def is_root_builder_installed(mo2_instance: str | Path) -> bool:
    root = Path(mo2_instance).expanduser()
    candidates = [
        root / "plugins" / "rootbuilder",
        root.parent / "plugins" / "rootbuilder",
    ]
    for candidate in candidates:
        if candidate.is_dir() and (
            (candidate / "__init__.py").is_file()
            or (candidate / "rootbuilder" / "__init__.py").is_file()
            or any(candidate.glob("*.py"))
        ):
            return True
    return False


def _safe_files(source_root: Path, logger: logging.Logger | None = None, include_hidden: bool = False):
    source_root = source_root.resolve()
    for current, dirs, filenames in os.walk(source_root, topdown=True, followlinks=False):
        current_path = Path(current)
        safe_dirs: list[str] = []
        for dirname in dirs:
            child = current_path / dirname
            try:
                info = child.lstat()
                reparse = child.is_symlink() or bool(
                    getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                )
            except OSError:
                reparse = True
            if reparse:
                if logger:
                    logger.warning("Skipping symbolic-link/junction in root mod: %s", child)
            else:
                safe_dirs.append(dirname)
        dirs[:] = safe_dirs
        for filename in filenames:
            candidate = current_path / filename
            try:
                info = candidate.lstat()
                reparse = candidate.is_symlink() or bool(
                    getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                )
            except OSError:
                reparse = True
            if reparse:
                if logger:
                    logger.warning("Skipping symbolic-link/reparse-point file in root mod: %s", candidate)
                continue
            if is_mo2_metadata_file(filename) or (not include_hidden and filename.casefold().endswith(".mohidden")):
                continue
            if filename.casefold() == VORTEX_OVERRIDE_FILENAME.casefold():
                continue
            yield candidate, candidate.relative_to(source_root).as_posix()


def _mapped_vortex_to_mo2(relative: str) -> str:
    parts = PurePosixPath(relative).parts
    if not parts:
        return relative
    if parts[0].casefold() == "data":
        return str(PurePosixPath(*parts[1:])) if len(parts) > 1 else ""
    if parts[0].casefold() == "root":
        return str(PurePosixPath("Root", *parts[1:])) if len(parts) > 1 else ""
    return str(PurePosixPath("Root", *parts))


_SCRIPT_EXTENDER_LOADER = re.compile(
    r"(?:skse|skse64|sksevr|f4se|f4sevr|nvse|fose|obse|obse64|sfse)_loader\.exe", re.IGNORECASE)


def _is_below_root(relative: str) -> bool:
    return relative.casefold().startswith("root/")


def _script_extender_folder(relatives: Iterable[str]) -> str:
    """Return the folder that wrongly holds a script extender, e.g. ``skse64_2_03_01/``.

    The loader only works beside the game's exe. Empty if it is there already.
    """
    folders = []
    for relative in relatives:
        folder, _slash, name = (relative[5:] if _is_below_root(relative) else relative).rpartition("/")
        if _SCRIPT_EXTENDER_LOADER.fullmatch(name):
            folders.append(folder)
    best = min(folders, key=lambda folder: (folder.count("/") + bool(folder), folder), default="")
    return f"{best}/" if best and best.casefold() != "data" else ""


def mo2_root_layout(relatives: Iterable[str], *, from_mo2: bool) -> dict[str, str]:
    """Map every file of a root mod to its place in an MO2 mod with a Root folder.

    Vortex deploys a root mod into the game folder, so its tree starts there and
    has a Data folder. An MO2 tree (``from_mo2``) starts inside Data instead:
    its known game folders and plugins stay where they are. A script extender
    that still has the folder of its archive is taken out of it.
    """
    from .archive_layout import _MO2_FILES, _MO2_FOLDERS, _SCRIPT_EXTENDERS

    files = list(relatives)
    wrapper = _script_extender_folder(files)
    in_data = from_mo2 and not any(name.casefold().startswith("data/") for name in files)

    def is_data(name: str) -> bool:
        top, slash, _rest = name.partition("/")
        if slash:
            return top.casefold() in _MO2_FOLDERS or top.casefold() in _SCRIPT_EXTENDERS.values()
        return PurePosixPath(name.casefold().removesuffix(".mohidden")).suffix in _MO2_FILES - {".ini"}

    result = {}
    for relative in files:
        below_root = _is_below_root(relative)
        inside = relative[5:] if below_root else relative
        if wrapper and inside.casefold().startswith(wrapper.casefold()):
            result[relative] = _mapped_vortex_to_mo2(inside[len(wrapper):])
        elif is_data(inside) and (wrapper or (in_data and not below_root)):
            result[relative] = inside
        else:
            result[relative] = _mapped_vortex_to_mo2(relative)
    return result


def copy_vortex_mod_to_mo2_root_builder(
    source_folder: str | Path,
    target_folder: str | Path,
    logger: logging.Logger | None = None,
    preserve_meta: bool = False,
    *,
    progress_callback: Any = None,
    cancel_check: Any = None,
    from_mo2: bool = False,
) -> dict[str, int]:
    """Convert a Vortex root-deployed tree into MO2 Root Builder's Root/Data layout.

    Root/Data path conversion requires an exact file inventory, so the shared
    bounded worker copies independent files in parallel rather than using the
    ordinary-tree Robocopy route. Cancellation is checked between 4-MiB chunks;
    GUI progress is emitted once after the complete mod has been prepared.
    """
    source = Path(source_folder).resolve()
    target = Path(target_folder)
    if not source.is_dir() or source.is_symlink():
        raise FileNotFoundError(f"Root mod source folder is missing or unsafe: {source}")
    if target.exists():
        raise FileExistsError(f"Root Builder target folder already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".mvtb-rootbuilder-", dir=target.parent))
    copied = bytes_total = skipped = 0
    try:
        transferable: list[tuple[Path, str, int]] = []
        found = list(_safe_files(source, logger, include_hidden=from_mo2))
        layout = mo2_root_layout((relative for _file, relative in found), from_mo2=from_mo2)
        for source_file, relative in found:
            if callable(cancel_check):
                cancel_check()
            mapped = layout[relative]
            if mapped:
                transferable.append((source_file, mapped, int(source_file.stat().st_size)))
        if not transferable:
            raise ValueError(f"Root mod source contains no transferable files: {source}")

        stats = copy_mod_file_inventory(
            source, temporary, transferable, logger or logging.getLogger(__name__),
            allow_robocopy=False,
            skipped_reparse_points=skipped,
            cancel_check=cancel_check,
        )
        copied = int(stats.get("filesCopied", 0) or 0)
        bytes_total = int(stats.get("bytesCopied", 0) or 0)
        (temporary / "Root").mkdir(exist_ok=True)
        if preserve_meta and (source / "meta.ini").is_file():
            if callable(cancel_check):
                cancel_check()
            shutil.copy2(source / "meta.ini", temporary / "meta.ini")
        if copied == 0:
            raise ValueError(f"Root mod source contains no transferable files: {source}")
        if callable(cancel_check):
            cancel_check()
        if callable(progress_callback):
            progress_callback(
                bytes_total, max(1, bytes_total),
                f"Staging {target.name}: {copied} files copied", "mod_file_copy",
            )
        if callable(cancel_check):
            cancel_check()
        os.replace(temporary, target)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    if logger:
        logger.info(
            "Converted Vortex root mod to MO2 Root Builder using independent parallel copies: "
            "%s -> %s files=%d bytes=%d method=threadpool threads=%d elapsed=%.3fs throughput=%.2f MiB/s",
            source, target, copied, bytes_total,
            int(stats.get("copyThreads", 1)), float(stats.get("elapsedSeconds", 0.0)),
            float(stats.get("throughputMiBs", 0.0)),
        )
    return {"filesCopied": copied, "bytesCopied": bytes_total, "filesSkipped": skipped}


def mo2_relative_to_vortex(relative: str, has_root_folder: bool) -> str:
    """Map an MO2 mod file to Vortex's game-root-based dinput staging layout."""
    parts = PurePosixPath(relative).parts
    if not parts:
        return relative
    if parts[0].casefold() == "root":
        return str(PurePosixPath(*parts[1:])) if len(parts) > 1 else ""
    if parts[0].casefold() == "data":
        return str(PurePosixPath("Data", *parts[1:])) if len(parts) > 1 else ""
    if has_root_folder:
        return str(PurePosixPath("Data", *parts))
    # A whitelisted mod without an explicit Root folder is assumed to have
    # already separated Data/ from game-root files in its MO2 folder.
    return relative


def create_vortex_engine_injector_archive(source_folder: str | Path, output_path: str | Path,
                                          has_root_folder: bool,
                                          logger: logging.Logger | None = None,
                                          cancel_check: Callable[[], None] | None = None) -> dict[str, int]:
    """Build a cancellable ZIP with Root Builder files and Vortex's dinput override."""
    source = Path(source_folder).resolve()
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + ".tmp")
    count = bytes_total = 0
    source_files: list[tuple[Path, str]] = []
    for source_file, relative in _safe_files(source, logger):
        if cancel_check:
            cancel_check()
        mapped = mo2_relative_to_vortex(relative, has_root_folder)
        if mapped:
            source_files.append((source_file, mapped))
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for source_file, mapped in source_files:
                if cancel_check:
                    cancel_check()
                info = zipfile.ZipInfo.from_file(source_file, mapped)
                info.compress_type = zipfile.ZIP_DEFLATED
                with source_file.open("rb") as source_handle, archive.open(info, "w", force_zip64=True) as target_handle:
                    while True:
                        if cancel_check:
                            cancel_check()
                        chunk = source_handle.read(1024 * 1024)
                        if not chunk:
                            break
                        target_handle.write(chunk)
                        bytes_total += len(chunk)
                count += 1
            if cancel_check:
                cancel_check()
            override = json.dumps(
                [{"type": "setmodtype", "value": VORTEX_ENGINE_INJECTOR_ID}],
                ensure_ascii=False, indent=2,
            ) + "\n"
            archive.writestr(VORTEX_OVERRIDE_FILENAME, override.encode("utf-8"))
        if count == 0:
            raise ValueError(f"Root mod source contains no transferable files: {source}")
        if cancel_check:
            cancel_check()
        os.replace(temporary, output)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    if logger:
        logger.info("Created Vortex Engine Injector archive: %s files=%d bytes=%d", output, count, bytes_total)
    return {"files": count, "bytes": bytes_total}


def install_vortex_root_mod_direct(source_folder: str | Path, game_root: str | Path,
                                   logger: logging.Logger | None = None,
                                   source_manager: str = "vortex",
                                   has_root_folder: bool = False) -> dict[str, int]:
    """Copy root-mod files into a game directory without overwriting existing files.

    Vortex staging folders already use game-root-relative paths. MO2 folders use
    Root/ for game-root files and the remaining mod tree for Data/ content.
    """
    source = Path(source_folder).resolve()
    target_root = Path(game_root).expanduser().resolve()
    if not source.is_dir():
        raise FileNotFoundError(f"Root mod source folder is missing: {source}")
    if not target_root.is_dir():
        raise FileNotFoundError(f"Selected game root does not exist: {target_root}")
    copied = bytes_total = conflicts = 0
    manager = str(source_manager or "vortex").casefold()
    for source_file, relative in _safe_files(source, logger):
        mapped = relative
        if manager == "mo2":
            parts = PurePosixPath(relative).parts
            if parts and parts[0].casefold() == "root":
                mapped = str(PurePosixPath(*parts[1:])) if len(parts) > 1 else ""
            elif has_root_folder and parts and parts[0].casefold() != "data":
                mapped = str(PurePosixPath("Data", *parts))
        if not mapped:
            continue
        destination = target_root.joinpath(*PurePosixPath(mapped).parts)
        if destination.exists():
            conflicts += 1
            if logger:
                logger.warning("Direct Root Injector did not overwrite an existing game file: %s", destination)
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_file, destination)
        copied += 1
        bytes_total += source_file.stat().st_size
    if logger:
        logger.info("Direct Root Injector placement completed: game_root=%s files=%d bytes=%d conflicts=%d",
                    target_root, copied, bytes_total, conflicts)
    return {"filesCopied": copied, "bytesCopied": bytes_total, "conflictsSkipped": conflicts}


def source_folder_for_record(record: dict[str, Any], source_manager: str,
                             source_mods_root: str | Path | None) -> Path | None:
    if source_mods_root is None:
        return None
    root = Path(source_mods_root).expanduser().resolve()
    extensions = _mapping(record.get("extensions"))
    if source_manager.casefold() == "mo2":
        extension = _mapping(extensions.get("mo2"))
        name = str(extension.get("sourceFolderName") or record.get("name") or "")
    else:
        vortex = _mapping(extensions.get("vortex"))
        provenance = _mapping(vortex.get("provenance"))
        name = str(provenance.get("sourceInstallationPath") or provenance.get("vortexModKey") or "")
    if not name:
        return None
    relative = Path(name).expanduser()
    if relative.is_absolute():
        candidate = relative.resolve()
    else:
        if ".." in relative.parts:
            return None
        candidate = (root / relative).resolve()
    try:
        if candidate != root and root in candidate.parents and candidate.is_dir():
            return candidate
    except OSError:
        return None
    return None


def resolve_vortex_game_root(state: dict[str, Any], game_id: str) -> Path | None:
    settings = _mapping(state.get("settings"))
    game_mode = _mapping(settings.get("gameMode"))
    discovered = _mapping(game_mode.get("discovered"))
    for key, value in discovered.items():
        if str(key).casefold() != str(game_id).casefold() or not isinstance(value, dict):
            continue
        for field in ("path", "gamePath", "installPath"):
            raw = value.get(field)
            if isinstance(raw, str) and raw.strip():
                candidate = Path(os.path.expandvars(raw)).expanduser()
                if candidate.is_dir():
                    return candidate.resolve()
    return None


def convert_existing_mo2_folder_to_root_builder(mod_folder: str | Path,
                                                logger: logging.Logger | None = None) -> bool:
    """Transactionally bring an existing MO2 mod folder into Root Builder format.

    A folder with Root stays as it is, unless a script extender in it cannot start.
    """
    target = Path(mod_folder).expanduser().resolve()
    if not target.is_dir() or target.is_symlink():
        raise FileNotFoundError(f"MO2 mod folder is missing or unsafe: {target}")
    if any(child.is_dir() and child.name.casefold() == "root" for child in target.iterdir()) \
            and not _script_extender_folder(relative for _file, relative in _safe_files(target)):
        return False
    temporary = Path(tempfile.mkdtemp(prefix=f".{target.name}.rootbuilder-", dir=target.parent))
    shutil.rmtree(temporary, ignore_errors=True)
    backup = Path(tempfile.mkdtemp(prefix=f".{target.name}.before-rootbuilder-", dir=target.parent))
    shutil.rmtree(backup, ignore_errors=True)
    try:
        copy_vortex_mod_to_mo2_root_builder(target, temporary, logger, preserve_meta=True, from_mo2=True)
        os.replace(target, backup)
        try:
            os.replace(temporary, target)
        except Exception:
            os.replace(backup, target)
            raise
        shutil.rmtree(backup, ignore_errors=True)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        if backup.exists() and not target.exists():
            os.replace(backup, target)
        raise
    if logger:
        logger.info("Converted existing MO2 mod folder to Root Builder layout: %s", target)
    return True
