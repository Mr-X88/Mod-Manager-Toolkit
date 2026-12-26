"""Import-side diagnostics for optional data that is missing or incomplete.

These notices are deliberately separate from operation errors. Missing original
archives and optional metadata are visible before/after an import without making
an otherwise usable profile or Collection look like a failed operation.
"""
from __future__ import annotations

import configparser
import json
import os
import re
import subprocess
import zipfile
from pathlib import Path
from typing import Any, Callable

from .privacy import redact_sensitive_text


Severity = str
Translate = Callable[..., str]


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _translate(translate: Translate | None, key: str, fallback: str, **values: Any) -> str:
    if callable(translate):
        try:
            return str(translate(key, **values))
        except (KeyError, TypeError, ValueError):
            pass
    try:
        return fallback.format(**values)
    except (KeyError, ValueError):
        return fallback


def _notice(severity: Severity, title: str, details: str, *, code: str = "") -> dict[str, str]:
    return {
        "severity": severity if severity in {"info", "warning", "error"} else "info",
        "title": str(title or "").strip(),
        "details": str(details or "").strip(),
        "code": str(code or "").strip(),
    }


def normalize_import_notices(notices: Any) -> list[dict[str, str]]:
    """Normalize and deduplicate notice records, keeping the strongest severity."""
    if not isinstance(notices, (list, tuple)):
        return []
    rank = {"info": 0, "warning": 1, "error": 2}
    prepared: dict[tuple[str, str, str], dict[str, str]] = {}
    for raw in notices:
        if not isinstance(raw, dict):
            continue
        severity = str(raw.get("severity") or "info").casefold()
        if severity not in rank:
            severity = "info"
        title = str(raw.get("title") or "").strip()
        details = str(raw.get("details") or "").strip()
        code = str(raw.get("code") or "").strip()
        if not title and not details:
            continue
        key = (title.casefold(), details.casefold())
        current = prepared.get(key)
        candidate = _notice(severity, title, details, code=code)
        if current is None or rank[severity] > rank[current["severity"]]:
            prepared[key] = candidate
    return sorted(
        prepared.values(),
        key=lambda item: (-rank[item["severity"]], item["title"].casefold(), item["details"].casefold()),
    )


def _vortex_mod_name(mod: dict[str, Any], download: dict[str, Any], mod_key: str) -> str:
    attrs = _mapping(mod.get("attributes"))
    info = _mapping(download.get("modInfo"))
    meta = _mapping(info.get("meta"))
    for value in (
        attrs.get("customFileName"), attrs.get("modName"), attrs.get("name"), attrs.get("fileName"),
        meta.get("modName"), meta.get("fileName"), mod.get("name"),
    ):
        if value:
            return str(value)
    return str(mod_key)


def analyze_vortex_profile_source(
    state: dict[str, Any], snapshot: Any, game_id: str, profile_id: str,
    translate: Translate | None = None,
) -> list[dict[str, str]]:
    """Find enabled Vortex source-profile mods whose local download data is absent.

    This checks only the selected profile and follows Vortex's explicit archiveId
    link. It intentionally does not guess an archive from Nexus IDs or filenames.
    """
    from .vortex_direct import _find_game_profiles
    from .vortex_files import (
        _is_collection_mod, _pick, _profile_mod_status,
        _resolve_vortex_download_archive,
    )

    persistent = _mapping(state.get("persistent"))
    all_mods = _mapping(persistent.get("mods"))
    mods = _mapping(next((value for key, value in all_mods.items()
                          if str(key).casefold() == str(game_id).casefold()), {}))
    downloads_root = _mapping(persistent.get("downloads"))
    downloads = _mapping(downloads_root.get("files"))
    profiles = _find_game_profiles(state, str(game_id))
    profile = _mapping(profiles.get(str(profile_id)))
    if not profile:
        return []

    notices: list[dict[str, str]] = []
    seen_missing: set[tuple[str, str]] = set()
    unknown_status_names: list[str] = []
    for mod_key, raw_mod in mods.items():
        mod = _mapping(raw_mod)
        status, _raw_status = _profile_mod_status(profile, str(mod_key), mod)
        if status == "unknown":
            # Only flag explicit profile references; a global installed mod
            # absent from modState is not automatically a transfer candidate.
            mod_state = _mapping(profile.get("modState"))
            if str(mod_key) in mod_state:
                unknown_status_names.append(_vortex_mod_name(mod, {}, str(mod_key)))
            continue
        if status != "enabled":
            continue
        attrs = _mapping(mod.get("attributes"))
        archive_id, _archive_field = _pick([mod, attrs], ("archiveId", "downloadId"))
        download = _mapping(downloads.get(str(archive_id))) if archive_id is not None else {}
        if _is_collection_mod(mod, download, _mapping(download.get("modInfo")),
                              _mapping(download.get("attributes")), mod_key=str(mod_key)):
            continue
        name = _vortex_mod_name(mod, download, str(mod_key))
        expected_name = (
            attrs.get("fileName") or attrs.get("archiveName")
            or _mapping(_mapping(download.get("modInfo")).get("meta")).get("fileName")
            or download.get("localPath")
        )
        archive_label = Path(str(expected_name).replace("\\", "/")).name if expected_name else ""

        if archive_id is not None and not download:
            key = (str(mod_key), "download-row")
            if key not in seen_missing:
                seen_missing.add(key)
                title = _translate(translate, "import_notice_vortex_download_row_missing_title",
                                   "No linked Vortex download record")
                detail = _translate(
                    translate, "import_notice_vortex_download_row_missing_detail",
                    "{mod} has an archive reference, but the linked Vortex downloads.files entry is missing.",
                    mod=name,
                )
                notices.append(_notice("info", title, detail, code="vortex_download_row_missing"))
            continue

        if download:
            try:
                archive_path, resolution = _resolve_vortex_download_archive(
                    state, mod, download, snapshot, str(game_id),
                )
            except (OSError, RuntimeError, TypeError, ValueError):
                archive_path, resolution = None, {"reason": "archive_path_check_failed"}
            if archive_path is None or not archive_path.is_file():
                key = (str(mod_key), "archive-file")
                if key not in seen_missing:
                    seen_missing.add(key)
                    resolved_name = str(
                        (resolution or {}).get("archiveName") or archive_label
                        or _mapping(_mapping(download.get("modInfo")).get("meta")).get("fileName")
                        or name
                    )
                    title = _translate(translate, "import_notice_archive_missing_title", "Original archive not found")
                    detail = _translate(
                        translate, "import_notice_archive_missing_detail",
                        "{mod}: {archive} is referenced by Vortex, but the archive file is not available in the source download folder. Mod/profile metadata can still be transferred.",
                        mod=name, archive=resolved_name,
                    )
                    notices.append(_notice("info", title, detail, code="vortex_archive_file_missing"))
        elif expected_name:
            # Some third-party / old records preserve the archive filename on
            # the mod but no longer have an archiveId linking it to downloads.
            key = (str(mod_key), "archive-link")
            if key not in seen_missing:
                seen_missing.add(key)
                title = _translate(translate, "import_notice_archive_link_missing_title",
                                   "Archive reference is incomplete")
                detail = _translate(
                    translate, "import_notice_archive_link_missing_detail",
                    "{mod}: {archive} is named in the mod metadata, but there is no linked Vortex download record.",
                    mod=name, archive=archive_label,
                )
                notices.append(_notice("info", title, detail, code="vortex_archive_link_missing"))

    if unknown_status_names:
        title = _translate(translate, "import_notice_unknown_profile_state_title",
                           "Profile membership state is incomplete")
        detail = _translate(
            translate, "import_notice_unknown_profile_state_detail",
            "{count} explicitly referenced mod(s) have no recognizable enabled/disabled state. They may not be included automatically; check the profile before importing.",
            count=len(unknown_status_names),
        )
        notices.append(_notice("warning", title, detail, code="vortex_profile_state_unknown"))
    return normalize_import_notices(notices)


def analyze_mo2_profile_source(
    info: dict[str, Any], profile_name: str, translate: Translate | None = None,
) -> list[dict[str, str]]:
    """Report missing selected-profile mod folders and known original archives in MO2."""
    profiles = info.get("profiles") if isinstance(info.get("profiles"), list) else []
    profile = next((item for item in profiles if isinstance(item, dict)
                    and str(item.get("name") or "") == str(profile_name)), None)
    if profile is None:
        return []
    profile_path = Path(str(profile.get("path") or ""))
    mods_dir = Path(str(info.get("modsDir") or ""))
    downloads_dir = Path(str(info.get("downloadsDir") or ""))
    modlist = profile_path / "modlist.txt"
    if not modlist.is_file():
        title = _translate(translate, "import_notice_mo2_modlist_missing_title", "MO2 profile modlist is missing")
        detail = _translate(
            translate, "import_notice_mo2_modlist_missing_detail",
            "The selected profile has no modlist.txt. The toolkit cannot reliably determine its enabled mod membership.",
        )
        return [_notice("warning", title, detail, code="mo2_modlist_missing")]

    active_mods: list[str] = []
    try:
        lines = modlist.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        item = line.strip()
        if len(item) < 2 or item[0] != "+" or item.startswith("#"):
            continue
        name = item[1:].strip()
        if name and not name.casefold().endswith("_separator"):
            active_mods.append(name)

    missing_folders: list[str] = []
    missing_archives: list[tuple[str, str]] = []
    meta_missing = 0
    for mod_name in active_mods:
        mod_folder = mods_dir / mod_name
        if not mod_folder.is_dir():
            missing_folders.append(mod_name)
            continue
        meta_ini = mod_folder / "meta.ini"
        if not meta_ini.is_file():
            meta_missing += 1
            continue
        parser = configparser.ConfigParser(interpolation=None)
        parser.optionxform = str.lower
        try:
            parser.read(meta_ini, encoding="utf-8-sig")
            archive_name = parser.get("General", "installationfile", fallback="").strip()
        except (OSError, configparser.Error):
            archive_name = ""
        if archive_name:
            archive_path = Path(archive_name.replace("\\", "/")).name
            if not (downloads_dir / archive_path).is_file():
                missing_archives.append((mod_name, archive_path))

    notices: list[dict[str, str]] = []
    if missing_folders:
        title = _translate(translate, "import_notice_mo2_mod_folder_missing_title",
                           "Installed MO2 mod folders are missing")
        detail = _translate(
            translate, "import_notice_mo2_mod_folder_missing_detail",
            "{count} enabled profile entry/entries have no matching folder under the MO2 Mods directory. They may be skipped during transfer.",
            count=len(missing_folders),
        )
        notices.append(_notice("warning", title, detail, code="mo2_mod_folder_missing"))
    if missing_archives:
        title = _translate(translate, "import_notice_archive_missing_title", "Original archive not found")
        detail = _translate(
            translate, "import_notice_mo2_archive_missing_detail",
            "{count} active mod(s) have an installationFile reference, but the named archive is missing from the configured MO2 Downloads directory. Installed mod data can still be transferred.",
            count=len(missing_archives),
        )
        notices.append(_notice("info", title, detail, code="mo2_original_archives_missing"))
    if meta_missing:
        title = _translate(translate, "import_notice_mo2_meta_missing_title", "MO2 mod metadata files are missing")
        detail = _translate(
            translate, "import_notice_mo2_meta_missing_detail",
            "{count} active mod folder(s) have no meta.ini. Some optional source metadata may be unavailable.",
            count=meta_missing,
        )
        notices.append(_notice("info", title, detail, code="mo2_meta_ini_missing"))
    return normalize_import_notices(notices)


def read_collection_manifest_preview(path: str | Path) -> tuple[dict[str, Any], bool]:
    """Read only package metadata for the import preview, not payload files.

    For MVTB ZIP packages only manifest.json is read. Native Vortex ZIP/7z
    archives expose only collection.json to this preview. Text MVTB JSON
    containers necessarily need their envelope parsed, but no output/extraction
    or destination writes happen here. Integrity is still verified by the real
    import worker before it changes the target.
    """
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(str(source))
    if source.stat().st_size > 256 * 1024 * 1024:
        raise ValueError("Import package is too large for the lightweight preview.")

    with source.open("rb") as stream:
        prefix = stream.read(4096)
    if prefix.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] == b"{":
        raw = json.loads(source.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("The selected JSON file does not contain an object.")
        if raw.get("containerFormat") == "MVTB-JSON":
            manifest = raw.get("manifest")
            if not isinstance(manifest, dict):
                raise ValueError("The MVTB JSON container has no manifest object.")
            return manifest, False
        # Native Vortex collection.json is the only supported standalone JSON
        # input that is not wrapped in the MVTB-JSON envelope. Keep a plain
        # historical manifest as a manifest instead of mislabeling it native.
        if isinstance(raw.get("info"), dict) and isinstance(raw.get("mods"), list):
            return raw, True
        manifest = raw.get("manifest") if isinstance(raw.get("manifest"), dict) else raw
        return manifest, False

    if source.suffix.casefold() == ".7z":
        from .vortex_files import _find_seven_zip_executable
        seven_zip = _find_seven_zip_executable()
        if not seven_zip:
            raise RuntimeError("7-Zip is required to preview a native Vortex .7z Collection.")
        listing = subprocess.run(
            [seven_zip, "l", "-slt", "-sccUTF-8", str(source)], capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        if listing.returncode != 0:
            raise RuntimeError("7-Zip could not list the selected Collection archive.")
        candidates: list[tuple[str, int]] = []
        current: dict[str, str] = {}
        for line in listing.stdout.splitlines() + [""]:
            if not line.strip():
                member = current.get("Path", "")
                if (
                    member
                    and Path(member.replace("\\", "/")).name.casefold() == "collection.json"
                    and current.get("Folder", "-") != "+"
                ):
                    try:
                        size = int(current.get("Size", "0"))
                    except ValueError:
                        size = 0
                    candidates.append((member, size))
                current = {}
            elif " = " in line:
                key, value = line.split(" = ", 1)
                current[key.strip()] = value.strip()
        if len(candidates) != 1:
            raise ValueError(f"Native Vortex archive must contain exactly one collection.json; found {len(candidates)}.")
        member, size = candidates[0]
        if size < 0 or size > 32 * 1024 * 1024:
            raise ValueError("The native collection.json exceeds the 32 MiB preview limit.")
        from .bundle import _safe_member_name
        extracted = subprocess.run(
            [seven_zip, "e", "-so", str(source), _safe_member_name(member)],
            capture_output=True, timeout=60, check=False,
        )
        if extracted.returncode != 0 or len(extracted.stdout) > 32 * 1024 * 1024:
            raise RuntimeError("7-Zip could not safely read collection.json for the import preview.")
        raw = json.loads(extracted.stdout.decode("utf-8-sig"))
        if not isinstance(raw, dict) or not isinstance(raw.get("info"), dict):
            raise ValueError("The selected 7z archive does not contain valid Vortex collection.json data.")
        return raw, True

    with zipfile.ZipFile(source, "r") as archive:
        try:
            info = archive.getinfo("manifest.json")
        except KeyError:
            native_candidates = [item for item in archive.infolist()
                                 if Path(item.filename.replace("\\", "/")).name.casefold() == "collection.json"
                                 and not item.is_dir()]
            if len(native_candidates) != 1:
                raise ValueError("The selected ZIP contains neither manifest.json nor exactly one collection.json.")
            native_info = native_candidates[0]
            if native_info.file_size < 0 or native_info.file_size > 32 * 1024 * 1024:
                raise ValueError("The native collection.json exceeds the 32 MiB preview limit.")
            native = json.loads(archive.read(native_info).decode("utf-8-sig"))
            if not isinstance(native, dict) or not isinstance(native.get("info"), dict):
                raise ValueError("The selected ZIP does not contain valid Vortex collection.json data.")
            return native, True
        if info.file_size < 0 or info.file_size > 64 * 1024 * 1024:
            raise ValueError("The import manifest exceeds the preview size limit.")
        raw = json.loads(archive.read("manifest.json").decode("utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("The package manifest does not contain an object.")
        return raw, False


def analyze_collection_import_package(
    manifest: dict[str, Any], native_json: bool, package_path: str | Path,
    sidecar_path: str | Path | None, include_mod_files: bool,
    translate: Translate | None = None,
) -> list[dict[str, str]]:
    """Explain metadata/payload gaps visible from an import package selection."""
    source = Path(package_path)
    mods = manifest.get("mods") if isinstance(manifest.get("mods"), list) else []
    profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
    notices: list[dict[str, str]] = []

    if native_json:
        title = _translate(translate, "import_notice_native_collection_title",
                           "Native Vortex Collection metadata selected")
        detail = _translate(
            translate, "import_notice_native_collection_detail",
            "This file contains Collection references and metadata, not local downloaded archive binaries. Vortex must resolve the required files from its existing downloads or the referenced source.",
        )
        notices.append(_notice("info", title, detail, code="native_collection_metadata_only"))
        native_info = _mapping(manifest.get("info"))
        if not str(native_info.get("domainName") or "").strip():
            notices.append(_notice(
                "error",
                _translate(translate, "import_notice_native_collection_game_missing_title",
                           "Native Collection game identifier is missing"),
                _translate(translate, "import_notice_native_collection_game_missing_detail",
                           "The native collection.json has no info.domainName value. The Collection cannot be converted safely without its game identifier."),
                code="native_collection_game_missing",
            ))
        if not mods:
            notices.append(_notice(
                "error",
                _translate(translate, "import_notice_native_collection_mods_missing_title",
                           "Native Collection contains no mods"),
                _translate(translate, "import_notice_native_collection_mods_missing_detail",
                           "The native collection.json contains no mod entries. Vortex Collection import requires at least one mod record."),
                code="native_collection_mods_missing",
            ))

    if mods:
        archive_refs = 0
        missing_archive_refs = 0
        nexus_missing = 0
        for record in mods:
            if not isinstance(record, dict):
                continue
            archive = _mapping(record.get("archive"))
            extensions = _mapping(record.get("extensions"))
            vortex = _mapping(extensions.get("vortex"))
            download_meta = _mapping(vortex.get("downloadMetadata"))
            info = _mapping(download_meta.get("modInfo"))
            meta = _mapping(info.get("meta"))
            archive_name = (
                archive.get("fileName") or record.get("archiveName")
                or meta.get("fileName") or record.get("archiveFileName")
            )
            if archive_name:
                archive_refs += 1
            else:
                missing_archive_refs += 1
            ids = _mapping(record.get("identifiers"))
            if native_json:
                native_source = _mapping(record.get("source"))
                has_nexus_id = bool(
                    native_source.get("modId") or native_source.get("fileId")
                    or record.get("modId") or record.get("fileId")
                )
            else:
                has_nexus_id = bool(ids.get("nexusModId") or ids.get("nexusFileId"))
            if not has_nexus_id:
                nexus_missing += 1

        if archive_refs and not native_json:
            title = _translate(translate, "import_notice_package_archives_not_included_title",
                               "Original downloaded archives are not included")
            detail = _translate(
                translate, "import_notice_package_archives_not_included_detail",
                "The package contains archive references for {count} mod(s), but not the original downloaded archive files. The optional .mods.zip sidecar contains installed mod folders, not the original download archives.",
                count=archive_refs,
            )
            notices.append(_notice("info", title, detail, code="package_original_archives_not_embedded"))
        if missing_archive_refs and not native_json:
            title = _translate(translate, "import_notice_archive_reference_missing_title",
                               "Some mod records have no archive filename")
            detail = _translate(
                translate, "import_notice_archive_reference_missing_detail",
                "{count} of {total} mod record(s) do not include an original archive filename. Matching may need to rely on mod names or other identifiers.",
                count=missing_archive_refs, total=len(mods),
            )
            notices.append(_notice("info", title, detail, code="package_archive_reference_missing"))
        if nexus_missing:
            title = _translate(translate, "import_notice_nexus_ids_missing_title", "Nexus identifiers are not available")
            detail = _translate(
                translate, "import_notice_nexus_ids_missing_detail",
                "{count} mod record(s) have no Nexus Mod ID or File ID. They may still be matched by other metadata, but Nexus-specific lookup is unavailable.",
                count=nexus_missing,
            )
            notices.append(_notice("info", title, detail, code="package_nexus_identifiers_missing"))
    elif not native_json:
        notices.append(_notice(
            "warning",
            _translate(translate, "import_notice_no_mod_records_title", "No mod records found"),
            _translate(translate, "import_notice_no_mod_records_detail",
                       "The selected package manifest contains no mod records. The import worker will perform full package validation before any destination changes."),
            code="package_mod_records_empty",
        ))

    if not profiles and not native_json:
        notices.append(_notice(
            "info",
            _translate(translate, "import_notice_profile_membership_missing_title", "Profile membership data is not included"),
            _translate(translate, "import_notice_profile_membership_missing_detail",
                       "No profile membership list was found in the previewed manifest. The import may use Collection rules or the available mod records instead."),
            code="package_profile_membership_missing",
        ))

    sidecar = Path(sidecar_path) if sidecar_path else None
    has_sidecar = bool(sidecar and sidecar.is_file())
    if include_mod_files and not has_sidecar:
        notices.append(_notice(
            "warning",
            _translate(translate, "import_notice_mod_sidecar_missing_title", "Installed mod-files sidecar is missing"),
            _translate(translate, "import_notice_mod_sidecar_missing_detail",
                       "'Include mod files' is enabled, but the selected .mods.zip sidecar was not found. The installed mod folders cannot be restored from this package selection."),
            code="package_mod_files_sidecar_missing",
        ))
    elif has_sidecar:
        notices.append(_notice(
            "info",
            _translate(translate, "import_notice_mod_sidecar_available_title", "Installed mod-files sidecar is available"),
            _translate(translate, "import_notice_mod_sidecar_available_detail",
                       "The .mods.zip sidecar is available. It contains installed mod folders and is separate from original downloaded archive files."),
            code="package_mod_files_sidecar_available",
        ))
    elif mods and not native_json:
        notices.append(_notice(
            "info",
            _translate(translate, "import_notice_mod_sidecar_not_selected_title", "Installed mod files are not included") ,
            _translate(translate, "import_notice_mod_sidecar_not_selected_detail",
                       "No .mods.zip sidecar is selected or available. Profile membership and metadata can still be imported; installed mod folders must already exist at the destination or be installed separately."),
            code="package_mod_files_sidecar_not_selected",
        ))

    return normalize_import_notices(notices)


def build_transfer_result_notices(
    result: dict[str, Any], log_dir: str | Path | None = None,
    translate: Translate | None = None,
) -> list[dict[str, str]]:
    """Convert transfer counters and finalized log records into import notices."""
    notices: list[dict[str, str]] = []
    counters = (
        ("archiveDownloadRowsQueued", "info", "import_notice_queued_placeholders_title",
         "Queued archive placeholders created: {count}", "Queued Vortex archive placeholders: {count}"),
        ("archiveFilesMissingOrUnverified", "info", "import_notice_archives_unverified_title",
         "Archives missing or not verified: {count}", "Archives missing or not verified: {count}"),
        ("archiveDownloadRowsInvalid", "warning", "import_notice_invalid_download_rows_title",
         "Existing incomplete/invalid download records handled: {count}",
         "Existing incomplete/invalid download records handled: {count}"),
    )
    for key, severity, title_key, fallback, detail_fallback in counters:
        try:
            count = max(0, int(result.get(key, 0) or 0))
        except (TypeError, ValueError, OverflowError):
            count = 0
        if count:
            title = _translate(translate, title_key, fallback.split(":")[0])
            details = _translate(translate, title_key + "_detail", detail_fallback, count=count)
            notices.append(_notice(severity, title, details, code=key))

    def add_message(severity: str, message: Any, *, code: str = "log") -> None:
        text = redact_sensitive_text(str(message or "").strip())
        if not text:
            return
        lower = text.casefold()
        # These are technical WARNING log lines, but they describe a usable
        # import with optional archive bytes missing; surface them as INFO.
        if any(token in lower for token in (
            "created a queued vortex download placeholder",
            "no verified archive bytes are available",
            "matched mods without a verified archive",
            "queued vortex archive placeholders created",
            "existing vortex download rows found incomplete/invalid and handled",
            "existing incomplete/invalid download records handled",
        )):
            # Stable, localized counters below summarize these cases without
            # exposing duplicate low-level log messages in the UI panel.
            return
        if "incomplete/invalid" in lower or "invalid download row" in lower:
            severity = "warning"
        notices.append(_notice(severity, text[:180], text, code=code))

    add_message("info", result.get("profileOrderEnforcementNotice"), code="profileOrderEnforcementNotice")
    for key in ("transferWarningMessages", "warnings"):
        raw = result.get(key)
        values = raw if isinstance(raw, (list, tuple, set)) else ([raw] if isinstance(raw, str) else [])
        for item in values:
            add_message("warning", item, code=key)
    for key in ("errors", "errorMessages", "transferErrors"):
        raw = result.get(key)
        values = raw if isinstance(raw, (list, tuple, set)) else ([raw] if isinstance(raw, str) else [])
        for item in values:
            add_message("error", item, code=key)

    summary_path = Path(log_dir) / "summary.log" if log_dir else None
    if summary_path and summary_path.is_file():
        pattern = re.compile(r"^\S+\s+(WARNING|ERROR|CRITICAL)\s+\[[^]]+\]\s+\[part=[^]]+\]\s+(.*)$")
        try:
            lines = summary_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for line in lines:
            match = pattern.match(line.strip())
            if match:
                level, message = match.groups()
                add_message("error" if level in {"ERROR", "CRITICAL"} else "warning", message,
                            code=f"summary_{level.casefold()}")
    return normalize_import_notices(notices)


class ImportNoticePanel:
    """Small reusable Tk panel with INFO/WARNING/ERROR groups and counts."""

    def __init__(self, parent: Any, translate: Translate, *, height: int = 5,
                 empty_key: str = "import_notice_empty") -> None:
        import tkinter as tk
        from tkinter import ttk

        self._tk = tk
        self._ttk = ttk
        self._translate = translate
        self._empty_key = empty_key
        self.notices: list[dict[str, str]] = []
        self.frame = ttk.LabelFrame(parent, text=self._t("import_notice_title"), padding=8)
        self.summary = ttk.Label(self.frame, text="", anchor="w")
        self.summary.pack(fill="x", pady=(0, 4))
        text_host = ttk.Frame(self.frame)
        text_host.pack(fill="both", expand=True)
        self.text = tk.Text(text_host, height=height, wrap="word", borderwidth=0, state="disabled")
        scrollbar = ttk.Scrollbar(text_host, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=scrollbar.set)
        self.text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.text.tag_configure("info", foreground="#21618c")
        self.text.tag_configure("warning", foreground="#9a6500")
        self.text.tag_configure("error", foreground="#b00020")
        self._loading = False
        self.set_notices([])

    def _t(self, key: str, **values: Any) -> str:
        try:
            return str(self._translate(key, **values))
        except (TypeError, ValueError, KeyError):
            return key

    def pack(self, *args: Any, **kwargs: Any) -> Any:
        return self.frame.pack(*args, **kwargs)

    def set_translator(self, translate: Translate) -> None:
        self._translate = translate
        self.frame.configure(text=self._t("import_notice_title"))
        self._render()

    def set_loading(self, loading: bool = True) -> None:
        self._loading = bool(loading)
        self._render()

    def set_notices(self, notices: Any, *, empty_text: str | None = None) -> None:
        self.notices = normalize_import_notices(notices)
        self._loading = False
        self._empty_text = empty_text
        self._render()

    def _render(self) -> None:
        counts = {key: sum(1 for item in self.notices if item["severity"] == key)
                  for key in ("info", "warning", "error")}
        self.summary.configure(text=self._t(
            "import_notice_counts", info=counts["info"], warning=counts["warning"], error=counts["error"],
        ))
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        if self._loading:
            self.text.insert("end", self._t("import_notice_loading") + "\n")
        elif not self.notices:
            self.text.insert("end", self._empty_text or self._t(self._empty_key))
        else:
            labels = {
                "info": self._t("import_notice_info_label"),
                "warning": self._t("import_notice_warning_label"),
                "error": self._t("import_notice_error_label"),
            }
            for item in self.notices:
                severity = item["severity"]
                self.text.insert("end", f"[{labels[severity]}] ", severity)
                title = item["title"]
                details = item["details"]
                self.text.insert("end", title + (f" — {details}" if details else "") + "\n")
        self.text.configure(state="disabled")
