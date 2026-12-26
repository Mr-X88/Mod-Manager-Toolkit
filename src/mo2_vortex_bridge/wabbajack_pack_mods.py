"""Find the mods that the author of a Wabbajack list made for it, and leave them out.

These "Collection Modification Packs" are patches, settings and generated files.
The author uploaded them to a mod page or put them into the list file itself.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import os
import re
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from .wabbajack import read_wabbajack_modlist_document, xxhash64_base64
from .wabbajack_plan import _TEMP_BSA, _archive_hash, _is_meta, _kind, _mod_folder, _parts, _payloads, _write_list

_INLINE = {"inlinefile", "remappedinlinefile"}
_PLUGINS = (".esp", ".esm", ".esl")
_PROFILE_FILES = {"modlist.txt", "plugins.txt", "loadorder.txt"}


def _people(value: Any) -> set[str]:
    return {name.strip().casefold() for name in re.split(r"[,;&/]| and ", str(value or "")) if name.strip()}


def _own_archives(document: dict[str, Any]) -> set[str]:
    """Return the hashes of the archives that the author of the list uploaded."""
    authors = _people(document.get("Author"))
    result = set()
    for item in document.get("Archives") or []:
        state = item.get("State") if isinstance(item, dict) else None
        if isinstance(state, dict) and (
                authors & _people(state.get("Author")) or _kind(state).startswith("wabbajackcdn")):
            result.add(str(item.get("Hash")))
    return result


def _bsa_folders(directives: list[dict[str, Any]]) -> dict[str, str]:
    """Return the mod folder of every game archive that Wabbajack builds, by its ID."""
    return {str(item.get("TempID")): _mod_folder(item) for item in directives if _kind(item) == "createbsa"}


def _folder(item: dict[str, Any], bsa: dict[str, str]) -> str:
    parts = _parts(item.get("To"))
    if len(parts) > 1 and parts[0].casefold() == _TEMP_BSA:
        return bsa.get(parts[1], "")
    return _mod_folder(item)


def pack_mods(document: dict[str, Any]) -> list[str]:
    """Return the mod folders whose files mostly come from the author of the list."""
    directives = [item for item in document.get("Directives") or [] if isinstance(item, dict)]
    own, bsa = _own_archives(document), _bsa_folders(directives)
    names: dict[str, str] = {}
    sources: dict[str, Counter[str]] = defaultdict(Counter)
    merged: set[str] = set()
    for item in directives:
        for source in item.get("Sources") or [] if _kind(item) == "mergedpatch" else []:
            merged.add(_mod_folder({"To": source.get("RelativePath")}).casefold())
        folder = _folder(item, bsa)
        if not folder or folder.casefold().endswith("_separator") or _is_meta(item) or _kind(item) == "createbsa":
            continue
        names.setdefault(folder.casefold(), folder)
        digest = _archive_hash(item)
        sources[folder.casefold()][
            "own" if digest in own else "list" if not digest and _kind(item) in _INLINE else "other"] += 1
    # Merged plugins need the files of their sources, so these stay.
    return sorted((names[key] for key, count in sources.items()
                   if key not in merged and count["own"] + count["list"] > count["other"]
                   and (count["own"] or not count["other"])), key=str.casefold)


def pack_offers(list_file: Path, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the profiles with their mods of the author; the whole list if no profile is readable."""
    if candidates:
        return candidates
    names = pack_mods(read_wabbajack_modlist_document(list_file))
    return [{"name": "", "packMods": names}] if names else []


def _without(text: str, name: str, folders: set[str], plugins: set[str]) -> str:
    """Remove the mods from modlist.txt or their plugins from the load order."""
    def keep(line: str) -> bool:
        value = line.strip()
        if name == "modlist.txt":
            return value[:1] not in {"+", "-", "*"} or value[1:].casefold() not in folders
        return value.lstrip("*").casefold() not in plugins
    return "".join(line for line in text.splitlines(keepends=True) if keep(line))


def list_without_pack_mods(source: Path, logger: logging.Logger) -> Path:
    """Return a copy of the list without the mods of its author; ``source`` stays unchanged."""
    output = source.parent / "WithoutPackMods" / source.name
    stamp = source.stat().st_mtime
    if output.is_file() and abs(output.stat().st_mtime - stamp) < 0.01:
        return output
    document = read_wabbajack_modlist_document(source)
    names = pack_mods(document)
    if not names:
        return source
    member = str(document.pop("_mvtbEmbeddedMember", "modlist"))
    folders = {name.casefold() for name in names}
    directives = [item for item in document["Directives"] if isinstance(item, dict)]
    bsa = _bsa_folders(directives)
    kept, dropped = [], []
    for item in directives:
        (dropped if _folder(item, bsa).casefold() in folders else kept).append(item)

    def plugins(items: list[dict[str, Any]]) -> set[str]:
        paths = (_parts(item.get("To")) for item in items if _mod_folder(item))
        return {path[2].casefold() for path in paths if len(path) == 3 and path[2].casefold().endswith(_PLUGINS)}
    lost = plugins(dropped) - plugins(kept)
    replaced: dict[str, bytes] = {}
    with zipfile.ZipFile(source) as archive:
        for item in kept:
            parts, key = _parts(item.get("To")), str(item.get("SourceDataID") or "")
            if key and len(parts) == 3 and parts[0].casefold() == "profiles" and parts[2].casefold() in _PROFILE_FILES:
                raw = archive.read(key)
                text = raw.decode("utf-8", errors="surrogateescape")
                data = _without(text, parts[2].casefold(), folders, lost).encode("utf-8", errors="surrogateescape")
                replaced[key] = data
                # An entry that did not match its description before must not look verified now.
                if item.get("Size") == len(raw) and item.get("Hash") == xxhash64_base64(raw):
                    item["Size"], item["Hash"] = len(data), xxhash64_base64(data)
    unused = {_archive_hash(item) for item in dropped} - {_archive_hash(item) for item in kept}
    document["Directives"] = kept
    document["Archives"] = [item for item in document["Archives"] if item.get("Hash") not in unused]
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + ".tmp")
    try:
        _write_list(source, temporary, member, document, _payloads(dropped) - _payloads(kept), replaced)
        os.utime(temporary, (stamp, stamp))
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    logger.info("Collection Modification Packs left out: mods=%d archives=%d plugins=%d names=%s",
                len(names), len(unused), len(lost), names)
    return output