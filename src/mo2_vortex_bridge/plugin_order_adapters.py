"""Game-specific plugin activation and load-order adapter primitives.

The shared representation keeps complete plugin order and activation as
separate fields. Manager/game adapters decide where that state lives; this
module deliberately does not assume every Bethesda game uses plugins.txt.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

MORROWIND_BACKEND = "morrowind_ini_filetime"
CLASSIC_FILETIME_BACKEND = "classic_plugins_txt_filetime"
EXPLICIT_MARKER_BACKEND = "bethesda_explicit_marker"

_GAME_BACKENDS: dict[str, str] = {
    "morrowind": MORROWIND_BACKEND,
    "oblivion": CLASSIC_FILETIME_BACKEND,
    "fallout3": CLASSIC_FILETIME_BACKEND,
    "falloutnv": CLASSIC_FILETIME_BACKEND,
    "newvegas": CLASSIC_FILETIME_BACKEND,
    "skyrim": CLASSIC_FILETIME_BACKEND,
    "enderal": CLASSIC_FILETIME_BACKEND,
    "skyrimse": EXPLICIT_MARKER_BACKEND,
    "skyrimspecialedition": EXPLICIT_MARKER_BACKEND,
    "skyrimvr": EXPLICIT_MARKER_BACKEND,
    "fallout4": EXPLICIT_MARKER_BACKEND,
    "fallout4vr": EXPLICIT_MARKER_BACKEND,
    "falloutvr": EXPLICIT_MARKER_BACKEND,
    "starfield": EXPLICIT_MARKER_BACKEND,
    "starfieldsteam": EXPLICIT_MARKER_BACKEND,
    "starfieldepic": EXPLICIT_MARKER_BACKEND,
    "enderalspecialedition": EXPLICIT_MARKER_BACKEND,
    "enderal_se": EXPLICIT_MARKER_BACKEND,
    "enderalse": EXPLICIT_MARKER_BACKEND,
}

MORROWIND_SUFFIXES = {".esm", ".esp"}
MORROWIND_ORDER_MEMBER = "profile-data/plugin-order/morrowind-loadorder.json"


def plugin_backend_for_game(game_id: str | None) -> str:
    """Return a registered backend or ``unknown``; never infer by filename."""
    return _GAME_BACKENDS.get(str(game_id or "").strip().casefold(), "unknown")


def plugin_name_key(value: Any) -> str:
    return str(value or "").strip().casefold()


def is_morrowind_plugin_name(value: Any) -> bool:
    raw = str(value or "").strip().replace("\\", "/")
    if not raw or Path(raw).name != raw or "/" in raw:
        return False
    return Path(raw).suffix.casefold() in MORROWIND_SUFFIXES


def normalize_morrowind_entries(raw_entries: Any, *, require_activation: bool = False) -> list[dict[str, Any]]:
    """Validate and normalize Vortex/MO2 entries without guessing activation."""
    if not isinstance(raw_entries, list):
        raise ValueError("Morrowind plugin order must be a list of entries.")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_entries):
        if isinstance(raw, str):
            name = raw.strip()
            enabled: bool | None = None
            mod_id = None
        elif isinstance(raw, dict):
            name = str(raw.get("name") or raw.get("fileName") or raw.get("id") or "").strip()
            state = raw.get("enabled")
            enabled = state if isinstance(state, bool) else None
            mod_id_value = raw.get("modId") or raw.get("mod_id") or raw.get("originId")
            mod_id = str(mod_id_value).strip() if isinstance(mod_id_value, str) and mod_id_value.strip() else None
        else:
            raise ValueError(f"Morrowind plugin entry {index + 1} has an unsupported type.")
        if not name or not is_morrowind_plugin_name(name):
            raise ValueError(f"Morrowind plugin entry {index + 1} has an invalid .esm/.esp filename: {name!r}.")
        key = plugin_name_key(name)
        if key in seen:
            raise ValueError(f"Morrowind plugin order contains a duplicate filename: {name!r}.")
        if require_activation and enabled is None:
            raise ValueError(f"Morrowind plugin activation is unknown for {name!r}; refusing to infer it.")
        seen.add(key)
        item: dict[str, Any] = {"id": name, "name": name, "enabled": enabled}
        if mod_id:
            item["modId"] = mod_id
        result.append(item)
    return result


def parse_morrowind_ini_game_files(payload: bytes | str) -> list[str]:
    """Read ordered GameFileN entries from Morrowind.ini [Game Files]."""
    if isinstance(payload, bytes):
        raw = bytes(payload)
        if raw.startswith(b"\xef\xbb\xbf"):
            text = raw.decode("utf-8-sig")
        else:
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("cp1252")
    else:
        text = str(payload)
    in_section = False
    values: list[tuple[int, str]] = []
    seen: set[str] = set()
    for line_no, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if line.startswith("[") and line.endswith("]"):
            in_section = line[1:-1].strip().casefold() == "game files"
            continue
        if not in_section or not line or line.startswith((";", "#")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        match = re.fullmatch(r"gamefile(\d+)", key.strip(), flags=re.IGNORECASE)
        if not match:
            continue
        name = value.strip().strip('"')
        if not is_morrowind_plugin_name(name):
            raise ValueError(f"Morrowind.ini [Game Files] has an unsupported plugin on line {line_no}: {name!r}.")
        normalized = plugin_name_key(name)
        if normalized in seen:
            raise ValueError(f"Morrowind.ini [Game Files] contains duplicate plugin {name!r}.")
        seen.add(normalized)
        values.append((int(match.group(1)), name))
    values.sort(key=lambda item: item[0])
    indices = [index for index, _ in values]
    if len(indices) != len(set(indices)):
        raise ValueError("Morrowind.ini [Game Files] contains duplicate GameFile indices.")
    return [name for _, name in values]


def _decode_ini(payload: bytes | str) -> tuple[str, str, bool, str]:
    if isinstance(payload, str):
        text, encoding, bom = payload, "utf-8", False
    else:
        raw = bytes(payload)
        bom = raw.startswith(b"\xef\xbb\xbf")
        if bom:
            text, encoding = raw.decode("utf-8-sig"), "utf-8"
        else:
            try:
                text, encoding = raw.decode("utf-8"), "utf-8"
            except UnicodeDecodeError:
                text, encoding = raw.decode("cp1252"), "cp1252"
    newline = "\r\n" if "\r\n" in text else "\n"
    return text, encoding, bom, newline


def replace_morrowind_ini_game_files(payload: bytes | str | None,
                                     entries: list[dict[str, Any]]) -> bytes:
    """Replace only [Game Files], preserving every other INI section and line."""
    normalized = normalize_morrowind_entries(entries, require_activation=True)
    active = [item["name"] for item in normalized if item["enabled"] is True]
    if payload is None:
        text, encoding, bom, newline = "", "utf-8", False, "\r\n"
    else:
        text, encoding, bom, newline = _decode_ini(payload)
    lines = text.splitlines()
    out: list[str] = []
    section_found = False
    insertion_done = False
    in_game_files = False
    for raw_line in lines:
        stripped = raw_line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_game_files and not insertion_done:
                out.extend(f"GameFile{index}={name}" for index, name in enumerate(active))
                insertion_done = True
            in_game_files = stripped[1:-1].strip().casefold() == "game files"
            section_found = section_found or in_game_files
            out.append(raw_line)
            continue
        if in_game_files:
            if "=" in raw_line:
                key = raw_line.split("=", 1)[0].strip()
                if re.fullmatch(r"GameFile\d+", key, flags=re.IGNORECASE):
                    continue
            out.append(raw_line)
            continue
        out.append(raw_line)
    if in_game_files and not insertion_done:
        out.extend(f"GameFile{index}={name}" for index, name in enumerate(active))
        insertion_done = True
    if not section_found:
        if out and out[-1].strip():
            out.append("")
        out.append("[Game Files]")
        out.extend(f"GameFile{index}={name}" for index, name in enumerate(active))
    result = newline.join(out) + (newline if text.endswith(("\n", "\r")) or not payload else "")
    if bom:
        result = "\ufeff" + result
    return result.encode(encoding, errors="strict")


def parse_morrowind_loadorder_text(payload: bytes | str) -> list[str]:
    if isinstance(payload, bytes):
        text = bytes(payload).decode("utf-8-sig", errors="strict")
    else:
        text = str(payload)
    names: list[str] = []
    seen: set[str] = set()
    for line_no, raw_line in enumerate(text.splitlines(), 1):
        name = raw_line.strip()
        if not name or name.startswith(("#", ";")):
            continue
        if not is_morrowind_plugin_name(name):
            raise ValueError(f"Morrowind loadorder.txt contains an unsupported entry on line {line_no}: {name!r}.")
        key = plugin_name_key(name)
        if key in seen:
            raise ValueError(f"Morrowind loadorder.txt contains duplicate plugin {name!r}.")
        seen.add(key)
        names.append(name)
    return names


def build_morrowind_entries(order_names: list[str], active_names: list[str] | None) -> list[dict[str, Any]]:
    """Combine complete order with independent activation; None means unknown."""
    active_keys = {plugin_name_key(name) for name in (active_names or [])}
    return normalize_morrowind_entries([
        {"id": name, "name": name,
         "enabled": (plugin_name_key(name) in active_keys) if active_names is not None else None}
        for name in order_names
    ])


def encode_morrowind_order_payload(entries: list[dict[str, Any]], *, source: str,
                                   game_ini_payload: bytes | None = None) -> bytes:
    normalized = normalize_morrowind_entries(entries)
    payload = {
        "schemaVersion": 1,
        "backend": MORROWIND_BACKEND,
        "source": str(source or "unknown"),
        "entries": normalized,
    }
    if game_ini_payload is not None:
        payload["gameIniBase64"] = base64.b64encode(bytes(game_ini_payload)).decode("ascii")
    return (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def decode_morrowind_order_payload(payload: bytes | str, *, require_activation: bool = False) -> dict[str, Any]:
    try:
        text = bytes(payload).decode("utf-8-sig") if isinstance(payload, (bytes, bytearray)) else str(payload)
        value = json.loads(text)
    except (UnicodeError, json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"Morrowind plugin-order payload is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(value, dict) or value.get("schemaVersion") != 1 or value.get("backend") != MORROWIND_BACKEND:
        raise ValueError("Morrowind plugin-order payload has an unsupported schema or backend.")
    entries = normalize_morrowind_entries(value.get("entries"), require_activation=require_activation)
    ini_payload = None
    encoded_ini = value.get("gameIniBase64")
    if encoded_ini is not None:
        if not isinstance(encoded_ini, str) or len(encoded_ini) > 16 * 1024 * 1024:
            raise ValueError("Morrowind plugin-order payload has an invalid or oversized gameIniBase64 field.")
        try:
            ini_payload = base64.b64decode(encoded_ini, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("Morrowind plugin-order payload has an invalid gameIniBase64 field.") from exc
    return {"schemaVersion": 1, "backend": MORROWIND_BACKEND,
            "source": str(value.get("source") or "unknown"), "entries": entries,
            "gameIniPayload": ini_payload}


def vortex_loadorder_for_morrowind(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Produce portable Vortex entries without stale source-manager mod IDs.

    Vortex reconstructs ``modId`` from the deployed plugin inventory when the
    target profile becomes active. Carrying a source instance's key into a new
    installation could point at an unrelated target mod, so only the stable
    plugin filename and enabled state are written.
    """
    normalized = normalize_morrowind_entries(entries, require_activation=True)
    return [{"id": item["name"], "name": item["name"], "enabled": item["enabled"]}
            for item in normalized]


def filetime_timestamp_for_rank(rank: int) -> float:
    """Vortex/MO2 Morrowind-compatible timestamp: 2000-01-01 + rank days."""
    if isinstance(rank, bool) or not isinstance(rank, int) or rank < 0:
        raise ValueError("Plugin load-order rank must be a non-negative integer.")
    return 946684800.0 + (86400.0 * rank)



def _safe_directory(path: Path) -> bool:
    """Accept only an actual directory, not a symlink or Windows reparse point."""
    try:
        info = path.lstat()
        return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode) and not (
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )
    except OSError:
        return False


def _safe_regular_file(path: Path, boundary: Path) -> bool:
    """Accept only regular, non-reparse files strictly below a trusted root."""
    try:
        if not _safe_directory(boundary):
            return False
        root = boundary.resolve(strict=True)
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root):
            return False
        current = path
        while current != boundary and current != current.parent:
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            ):
                return False
            current = current.parent
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and not (
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )
    except (OSError, RuntimeError, ValueError):
        return False


def _plugin_candidates_in_folder(folder: Path, plugin_name: str, boundary: Path) -> list[Path]:
    """Find only Morrowind root/Data Files plugin candidates in one mod origin."""
    candidates: list[Path] = []
    for relative in (Path(plugin_name), Path("Data Files") / plugin_name):
        candidate = folder / relative
        if candidate.exists() and _safe_regular_file(candidate, boundary):
            candidates.append(candidate.resolve(strict=True))
    unique = {os.path.normcase(str(item)).casefold(): item for item in candidates}
    return list(unique.values())


def resolve_mo2_morrowind_plugin_origins(
    mods_root: Path,
    profile_entries: list[dict[str, Any]],
    plugin_names: list[str],
    *,
    overwrite_root: Path | None = None,
    game_data_root: Path | None = None,
) -> tuple[dict[str, Path], dict[str, Any]]:
    """Resolve each plugin to the active MO2 virtual winner without guessing.

    MO2's modlist snapshot is stored in file order, which is the reverse of the
    visible pane order. The larger paneOrderIndex is the higher-priority winner.
    Overwrite and an explicitly supplied game Data Files directory are separate
    origins; the game directory is the lowest-priority fallback.
    """
    mods_root = Path(mods_root).expanduser()
    if not _safe_directory(mods_root):
        raise ValueError(f"MO2 mods root is not a safe directory: {mods_root}")
    active: list[tuple[str, int]] = []
    for row in profile_entries:
        if not isinstance(row, dict) or row.get("marker") != "+":
            continue
        name = str(row.get("name") or "").strip()
        pane = row.get("paneOrderIndex")
        if (not name or Path(name).name != name or name in {".", ".."}
                or name.casefold().endswith("_separator") or not isinstance(pane, int)
                or isinstance(pane, bool) or pane < 0):
            continue
        active.append((name, pane))

    mapping: dict[str, Path] = {}
    diagnostics: dict[str, Any] = {
        "backend": MORROWIND_BACKEND, "pluginCount": len(plugin_names),
        "resolved": [], "unresolved": [], "ambiguous": [], "timestampsWritten": [],
        "timestampFailures": [], "originSourceCounts": {"mo2_mod": 0, "overwrite": 0, "game_data": 0},
    }
    for plugin_name in plugin_names:
        if not is_morrowind_plugin_name(plugin_name):
            diagnostics["unresolved"].append({"plugin": str(plugin_name), "reason": "invalid_plugin_name"})
            continue
        ranked: list[tuple[int, str, Path]] = []
        for mod_name, pane_order in active:
            mod_folder = mods_root / mod_name
            if not _safe_directory(mod_folder):
                continue
            candidates = _plugin_candidates_in_folder(mod_folder, plugin_name, mods_root)
            if len(candidates) > 1:
                diagnostics["ambiguous"].append({"plugin": plugin_name, "reason": "multiple_paths_in_mod", "mod": mod_name})
                continue
            if candidates:
                ranked.append((pane_order, mod_name, candidates[0]))

        if overwrite_root is not None:
            overwrite = Path(overwrite_root).expanduser()
            if _safe_directory(overwrite):
                candidates = _plugin_candidates_in_folder(overwrite, plugin_name, overwrite)
                if len(candidates) > 1:
                    diagnostics["ambiguous"].append({"plugin": plugin_name, "reason": "multiple_paths_in_overwrite"})
                    continue
                if candidates:
                    ranked.append((2**31 - 1, "Overwrite", candidates[0]))

        if game_data_root is not None:
            game_root = Path(game_data_root).expanduser()
            data_root = game_root / "Data Files"
            if _safe_directory(game_root) and _safe_directory(data_root):
                candidate = data_root / plugin_name
                if candidate.exists() and _safe_regular_file(candidate, data_root):
                    ranked.append((-1, "Game Data Files", candidate.resolve(strict=True)))

        if not ranked:
            diagnostics["unresolved"].append({"plugin": plugin_name, "reason": "origin_not_found_in_active_virtual_sources"})
            continue
        highest = max(item[0] for item in ranked)
        winners = [item for item in ranked if item[0] == highest]
        paths = {os.path.normcase(str(item[2])).casefold() for item in winners}
        if len(paths) != 1:
            diagnostics["ambiguous"].append({
                "plugin": plugin_name, "reason": "multiple_equal_priority_origins",
                "origins": [str(item[2]) for item in winners],
            })
            continue
        winner = winners[0]
        mapping[plugin_name] = winner[2]
        source_kind = "overwrite" if winner[1] == "Overwrite" else (
            "game_data" if winner[1] == "Game Data Files" else "mo2_mod"
        )
        diagnostics["originSourceCounts"][source_kind] += 1
        diagnostics["resolved"].append({"plugin": plugin_name, "origin": winner[1], "path": str(winner[2])})
    return mapping, diagnostics


def apply_mo2_morrowind_filetime_order(
    mods_root: Path, profile_dir: Path, plugin_names: list[str], *,
    overwrite_root: Path | None = None, game_data_root: Path | None = None,
) -> dict[str, Any]:
    """Write and verify MO2-visible plugin origin timestamps for full order."""
    modlist_path = Path(profile_dir) / "modlist.txt"
    if not _safe_regular_file(modlist_path, Path(profile_dir)):
        raise ValueError(f"MO2 profile modlist.txt is unavailable or unsafe for Morrowind origin resolution: {modlist_path}")
    try:
        raw = modlist_path.read_bytes().decode("utf-8-sig", errors="strict")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Could not read MO2 modlist.txt for Morrowind origin resolution: {exc}") from exc
    rows: list[dict[str, Any]] = []
    for source_index, line in enumerate(raw.splitlines()):
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        marker = value[0] if value[:1] in {"+", "-", "*"} else "+"
        name = value[1:] if value[:1] in {"+", "-", "*"} else value
        rows.append({"name": name, "marker": marker, "paneOrderIndex": 0})
    count = len(rows)
    # The source line order is reversed relative to the visible MO2 pane.
    for index, row in enumerate(rows):
        row["paneOrderIndex"] = count - 1 - index

    mapping, diagnostics = resolve_mo2_morrowind_plugin_origins(
        mods_root, rows, plugin_names, overwrite_root=overwrite_root, game_data_root=game_data_root,
    )
    written: list[str] = []
    failures: list[dict[str, str]] = []
    for rank, plugin_name in enumerate(plugin_names):
        path = mapping.get(plugin_name)
        if path is None:
            continue
        expected = filetime_timestamp_for_rank(rank)
        try:
            if os.utime in os.supports_follow_symlinks:
                os.utime(path, (expected, expected), follow_symlinks=False)
            else:
                # Windows cannot set timestamps with follow_symlinks=False and
                # raises NotImplementedError. Re-check the link state instead.
                if not _safe_regular_file(path, path.parent):
                    raise OSError("plugin origin is no longer a regular, non-link file")
                os.utime(path, (expected, expected))
            actual = path.stat(follow_symlinks=False).st_mtime
            if abs(actual - expected) > 1.0:
                raise OSError(f"timestamp read-back mismatch: expected={expected}, actual={actual}")
            written.append(plugin_name)
        except OSError as exc:
            failures.append({"plugin": plugin_name, "path": str(path), "error": str(exc)})
    diagnostics["timestampsWritten"] = written
    diagnostics["timestampFailures"] = failures
    diagnostics["fileTimeOrderVerified"] = bool(plugin_names) and len(written) == len(plugin_names) and not failures
    diagnostics["fileTimeIncomplete"] = len(written) != len(plugin_names) or bool(failures)
    return diagnostics

def read_safe_morrowind_ini(path: Path) -> bytes | None:
    """Read a regular, non-reparse Morrowind.ini; unreadable is not empty."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    ):
        raise ValueError(f"Morrowind.ini is not a regular safe file: {path}")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise OSError(f"Could not read Morrowind.ini: {path}: {exc}") from exc


def vortex_profile_loadorder(state: dict[str, Any] | None, profile_id: str) -> list[dict[str, Any]] | None:
    """Return the exact persisted load order for one Vortex profile, never active-profile fallback."""
    if not isinstance(state, dict) or not str(profile_id or "").strip():
        return None
    persistent = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
    load_orders = persistent.get("loadOrder") if isinstance(persistent.get("loadOrder"), dict) else None
    if load_orders is None or profile_id not in load_orders:
        return None
    raw = load_orders.get(profile_id)
    if not isinstance(raw, list):
        return None
    return normalize_morrowind_entries(raw)
