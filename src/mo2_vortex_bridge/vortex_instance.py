"""Helpers for creating an isolated Vortex ``--user-data`` instance.

The selected Vortex application directory is never used as a staging directory.
A clean user-data root is created next to the executable's installation folder,
and a Windows shortcut launches that exact executable with ``--user-data``.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import windows_native
from .vortex_files import is_vortex_user_data_folder
from .vortex_direct import _looks_like_vortex_executable


INSTANCE_NUMBER_MIN = 2
INSTANCE_NUMBER_MAX = 10
INSTANCE_NAME = "Instance2"
DATA_FOLDER_NAME = "Vortex Data"
SHORTCUT_NAME = "Vortex Instance2.lnk"
MANIFEST_NAME = ".mvtb-vortex-instance2.json"


def _validate_instance_number(instance_number: int) -> int:
    number = int(instance_number)
    if number < INSTANCE_NUMBER_MIN or number > INSTANCE_NUMBER_MAX:
        raise ValueError(f"Vortex isolated instance must be between {INSTANCE_NUMBER_MIN} and {INSTANCE_NUMBER_MAX}.")
    return number


def instance_name(instance_number: int) -> str:
    return f"Instance{_validate_instance_number(instance_number)}"


def instance_shortcut_name(instance_number: int) -> str:
    return f"Vortex {instance_name(instance_number)}.lnk"


def instance_manifest_name(instance_number: int) -> str:
    return f".mvtb-vortex-instance{_validate_instance_number(instance_number)}.json"


@dataclass(frozen=True)
class VortexInstanceSetup:
    executable: Path
    data_container: Path
    user_data_root: Path
    staging_root: Path
    shortcut_path: Path
    manifest_path: Path
    created_user_data_root: bool
    initialized: bool
    instance_number: int = 2

    @property
    def instance_name(self) -> str:
        return instance_name(self.instance_number)



def _path_key(path: Path) -> str:
    return os.path.normcase(str(path.expanduser().resolve())).casefold()


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _discover_executable_in_selection(selection: Path) -> Path | None:
    """Resolve Vortex.exe from a selected installation root or executable path.

    Supported layouts include an outer install directory and a nested
    application directory when the user selects the installation root.
    A direct executable always wins over a nested candidate so the selection is
    deterministic when multiple installations happen to be below one folder.
    """
    selected = selection.expanduser().resolve()
    if selected.is_file():
        return selected if _looks_like_vortex_executable(selected) else None
    if not selected.is_dir():
        return None

    candidates: list[Path] = [selected / "Vortex.exe", selected / "Vortex" / "Vortex.exe"]
    try:
        # Also support a one-level custom application folder name. Avoid a deep
        # recursive search that could accidentally find an unrelated old copy.
        candidates.extend(sorted(
            (child / "Vortex.exe" for child in selected.iterdir() if child.is_dir()),
            key=lambda item: (item.parent.name.casefold(), str(item).casefold()),
        ))
    except OSError:
        pass

    seen: set[str] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
            key = _path_key(resolved)
            if key in seen:
                continue
            seen.add(key)
            if _looks_like_vortex_executable(resolved):
                return resolved
        except (OSError, RuntimeError, ValueError):
            continue
    return None


def _create_windows_shortcut(
    shortcut_path: Path,
    executable: Path,
    user_data_root: Path,
    *,
    platform_name: str | None = None,
) -> None:
    """Create/update a real .lnk with the Windows Shell link API."""
    if (platform_name or os.name) != "nt":
        raise OSError("Creating a Vortex .lnk shortcut is supported only on Windows.")

    shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        windows_native.create_shortcut(
            shortcut_path, executable,
            arguments=f'--user-data "{user_data_root}"',
            working_directory=executable.parent,
            description=f"Vortex isolated user-data instance: {user_data_root.name}",
        )
    except OSError as exc:
        raise OSError(f"Windows could not create the shortcut '{shortcut_path}': {exc}") from exc
    if not shortcut_path.is_file():
        raise OSError(f"Windows could not create the shortcut '{shortcut_path}'.")


def _load_manifest(manifest_path: Path) -> dict[str, Any] | None:
    if not manifest_path.is_file():
        return None
    try:
        value = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"The Vortex instance setup marker is unreadable: {manifest_path}: {exc}") from exc
    if not isinstance(value, dict) or int(value.get("schemaVersion", 0) or 0) != 1:
        raise ValueError(f"The Vortex instance setup marker has an unsupported format: {manifest_path}")
    return value


def _write_manifest(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_name(path.name + ".tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _instance_root_is_safe_to_reuse(user_data_root: Path, game_id: str) -> bool:
    """Allow an empty root or our staging-only skeleton; never adopt unknown data."""
    if not user_data_root.exists():
        return True
    if not user_data_root.is_dir():
        return False
    if is_vortex_user_data_folder(user_data_root):
        return True
    try:
        top_level = list(user_data_root.iterdir())
    except OSError:
        return False
    if not top_level:
        return True
    if any(item.name.casefold() != game_id.casefold() or not item.is_dir() for item in top_level):
        return False
    for game_folder in top_level:
        try:
            children = list(game_folder.iterdir())
            if len(children) != 1 or children[0].name.casefold() != "mods" or not children[0].is_dir():
                return False
            # A staging folder with files but no Vortex database is not a clean
            # first-launch skeleton. Do not silently adopt potentially orphaned
            # mods that Vortex has never registered in this user-data instance.
            if next(children[0].iterdir(), None) is not None:
                return False
        except OSError:
            return False
    return True


def _setup_from_manifest(
    selected: Path,
    *,
    instance_number: int,
    game_id: str,
    platform_name: str | None,
    logger: logging.Logger | None,
    create_shortcut: bool,
) -> VortexInstanceSetup | None:
    """Reopen an already prepared instance when its data folder is selected."""
    number = _validate_instance_number(instance_number)
    name = instance_name(number)
    marker_name = instance_manifest_name(number)
    candidate_containers: list[Path] = []
    if selected.name.casefold() == name.casefold():
        candidate_containers.append(selected.parent)
    elif selected.name.casefold() == DATA_FOLDER_NAME.casefold():
        candidate_containers.append(selected)
    for container in candidate_containers:
        manifest_path = container / marker_name
        manifest = _load_manifest(manifest_path)
        if manifest is None:
            continue
        executable = Path(str(manifest.get("executable") or "")).expanduser().resolve()
        user_data_root = Path(str(manifest.get("userData") or "")).expanduser().resolve()
        expected_root = (container / name).resolve()
        if (str(manifest.get("instanceName") or "").casefold() != name.casefold()
                or _path_key(user_data_root) != _path_key(expected_root)):
            raise ValueError(
                f"The Vortex {name} setup marker points to a different user-data folder: {manifest_path}"
            )
        if not _looks_like_vortex_executable(executable):
            raise FileNotFoundError(
                f"The Vortex executable recorded for {name} no longer exists: {executable}"
            )
        staging_root = (user_data_root / game_id / "mods").resolve()
        if _is_within(staging_root, executable.parent):
            raise ValueError(
                f"The {name} staging folder would be inside the Vortex application directory: {staging_root}"
            )
        user_data_root.mkdir(parents=True, exist_ok=True)
        # Vortex creates and marks a missing staging folder itself. It reports an unmarked one as invalid.
        shortcut_path = container / instance_shortcut_name(number)
        if create_shortcut:
            _create_windows_shortcut(
                shortcut_path, executable, user_data_root, platform_name=platform_name,
            )
        initialized = (user_data_root / "state.v2").exists() or is_vortex_user_data_folder(user_data_root)
        if logger:
            logger.info(
                "Using prepared Vortex %s instance: executable=%s user_data=%s staging=%s shortcut=%s initialized=%s",
                name, executable, user_data_root, staging_root, shortcut_path, initialized,
            )
        return VortexInstanceSetup(
            executable, container.resolve(), user_data_root, staging_root,
            shortcut_path, manifest_path, False, initialized, number,
        )
    return None


def prepare_vortex_instance(
    selection: str | Path,
    *,
    instance_number: int = 2,
    game_id: str = "skyrimse",
    create_shortcut: bool = True,
    platform_name: str | None = None,
    logger: logging.Logger | None = None,
) -> VortexInstanceSetup | None:
    """Prepare/reuse one isolated ``Vortex Data/InstanceN`` user-data folder.

    ``selection`` can be the Vortex executable, its installation root, the
    Vortex Data container, or this instance's managed user-data folder. Unknown
    pre-existing user-data contents are never overwritten or merged.
    """
    number = _validate_instance_number(instance_number)
    name = instance_name(number)
    selected = Path(selection).expanduser().resolve()
    game = str(game_id or "skyrimse").strip()
    if not game or any(char in game for char in '\\/:*?"<>|'):
        raise ValueError(f"Invalid Vortex game ID for {name} staging: {game_id!r}")

    reopened = _setup_from_manifest(
        selected, instance_number=number, game_id=game,
        platform_name=platform_name, logger=logger, create_shortcut=create_shortcut,
    )
    if reopened is not None:
        return reopened

    executable = _discover_executable_in_selection(selected)
    if executable is None:
        return None
    executable = executable.resolve()
    installation_root = executable.parent.resolve()
    data_container = (installation_root.parent / DATA_FOLDER_NAME).resolve()
    user_data_root = (data_container / name).resolve()
    staging_root = (user_data_root / game / "mods").resolve()
    shortcut_path = data_container / instance_shortcut_name(number)
    manifest_path = data_container / instance_manifest_name(number)

    if _is_within(staging_root, installation_root):
        raise ValueError(
            "The automatically selected Vortex staging folder is still inside the application directory. "
            f"Application={installation_root}; staging={staging_root}."
        )
    if data_container.exists() and not data_container.is_dir():
        raise NotADirectoryError(f"The Vortex data container path is not a directory: {data_container}")

    existing_manifest = _load_manifest(manifest_path)
    if existing_manifest is not None:
        existing_root = Path(str(existing_manifest.get("userData") or "")).expanduser().resolve()
        if (str(existing_manifest.get("instanceName") or "").casefold() != name.casefold()
                or _path_key(existing_root) != _path_key(user_data_root)):
            raise ValueError(
                f"The existing Vortex data-container marker belongs to another user-data path: {manifest_path}"
            )

    if not _instance_root_is_safe_to_reuse(user_data_root, game):
        raise FileExistsError(
            f"The target {name} folder already contains data that is not a recognized Vortex instance or "
            f"the expected staging-only folder structure: {user_data_root}. Nothing was overwritten."
        )

    created_user_data_root = not user_data_root.exists()
    data_container.mkdir(parents=True, exist_ok=True)
    user_data_root.mkdir(parents=True, exist_ok=True)
    # Vortex creates and marks the staging folder itself. It reports an unmarked one as invalid.

    if create_shortcut:
        _create_windows_shortcut(
            shortcut_path, executable, user_data_root, platform_name=platform_name,
        )
    manifest_payload = {
        "schemaVersion": 1,
        "instanceName": name,
        "instanceNumber": number,
        "executable": str(executable),
        "userData": str(user_data_root),
        "stagingTemplate": "{USERDATA}/{GAME}/mods",
        "shortcut": str(shortcut_path),
    }
    _write_manifest(manifest_path, manifest_payload)
    initialized = (user_data_root / "state.v2").exists() or is_vortex_user_data_folder(user_data_root)

    if logger:
        logger.info(
            "Prepared isolated Vortex %s instance: executable=%s install_root=%s data_container=%s "
            "user_data=%s game_staging=%s shortcut=%s created=%s initialized=%s",
            name, executable, installation_root, data_container, user_data_root, staging_root,
            shortcut_path, created_user_data_root, initialized,
        )
    return VortexInstanceSetup(
        executable, data_container, user_data_root, staging_root,
        shortcut_path, manifest_path, created_user_data_root, initialized, number,
    )


def is_prepared_vortex_instance_user_data(user_data_root: str | Path, instance_number: int = 2) -> bool:
    """Return true only for the exact MVTB marker matching this InstanceN root."""
    number = _validate_instance_number(instance_number)
    root = Path(user_data_root).expanduser().resolve()
    name = instance_name(number)
    if root.name.casefold() != name.casefold():
        return False
    manifest = root.parent / instance_manifest_name(number)
    try:
        value = _load_manifest(manifest)
        if value is None or str(value.get("instanceName") or "").casefold() != name.casefold():
            return False
        expected = Path(str(value.get("userData") or "")).expanduser().resolve()
        return _path_key(expected) == _path_key(root)
    except (OSError, RuntimeError, ValueError):
        return False


def vortex_instance_requires_first_launch(user_data_root: str | Path, instance_number: int = 2) -> bool:
    """A clean managed instance must be opened once so Vortex creates state.v2."""
    root = Path(user_data_root).expanduser().resolve()
    if not is_prepared_vortex_instance_user_data(root, instance_number):
        return False
    return not ((root / "state.v2").exists() or is_vortex_user_data_folder(root))


def find_vortex_instance_shortcut(
    search_roots: list[str | Path], user_data_root: str | Path, *,
    platform_name: str | None = None,
) -> Path | None:
    """Find a Windows shortcut that targets this exact --user-data root."""
    if (platform_name or os.name) != "nt":
        return None
    expected = _path_key(Path(user_data_root))
    seen: set[str] = set()
    for raw_root in search_roots:
        root = Path(raw_root).expanduser()
        if not root.is_dir():
            continue
        try:
            links = sorted(root.glob("*.lnk"), key=lambda item: item.name.casefold())
        except OSError:
            continue
        for link in links:
            key = _path_key(link)
            if key in seen:
                continue
            seen.add(key)
            try:
                raw_target, args = windows_native.read_shortcut(link)
            except OSError:
                continue
            target = Path(raw_target)
            match = re.search(r'--user-data\s+(?:"([^"]+)"|(\S+))', args, flags=re.IGNORECASE)
            argument_path = (match.group(1) or match.group(2)) if match else ""
            if (target.name.casefold() == "vortex.exe" and argument_path
                    and _path_key(Path(argument_path)) == expected):
                return link.resolve()
    return None


def launch_vortex_instance_shortcut(shortcut_path: str | Path) -> None:
    """Launch the verified Windows shortcut once."""
    path = Path(shortcut_path).expanduser().resolve()
    if not path.is_file() or path.suffix.casefold() != ".lnk":
        raise FileNotFoundError(f"Vortex instance shortcut was not found: {path}")
    if os.name != "nt":
        raise OSError("Launching a Windows shortcut is supported only on Windows.")
    os.startfile(str(path))  # type: ignore[attr-defined]
