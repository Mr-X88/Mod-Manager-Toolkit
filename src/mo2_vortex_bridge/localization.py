# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import hashlib
import re
import threading
from typing import Any

_LOCK = threading.RLock()
_CATALOGS: dict[str, dict[str, str]] = {"en": {}}
_LANGUAGE = "en"


def configure_localization(languages: dict[str, Any] | None = None, language_code: str = "en") -> None:
    """Install the loaded language catalogs for module-level worker messages."""
    global _CATALOGS, _LANGUAGE
    prepared: dict[str, dict[str, str]] = {"en": {}}
    for code, payload in (languages or {}).items():
        translations = payload.get("translations", {}) if isinstance(payload, dict) else {}
        if isinstance(translations, dict):
            prepared[str(code).casefold()] = {
                str(key): str(value) for key, value in translations.items()
            }
    with _LOCK:
        _CATALOGS = prepared
        _LANGUAGE = str(language_code or "en").casefold()


def set_language(language_code: str) -> None:
    """Change the active language used by worker and utility modules."""
    global _LANGUAGE
    with _LOCK:
        code = str(language_code or "en").casefold()
        _LANGUAGE = code if code in _CATALOGS else "en"


def refresh_status_if_default(status_var: Any, previous_default: str, translated_default: str) -> str:
    """Refresh a status variable only while it still displays its idle/default text.

    Language changes must update text initialized before the user selected a
    language, but must not replace an active scan, transfer, backup, or cleanup
    status. The returned value becomes the new default marker for later changes.
    """
    try:
        if str(status_var.get()) == str(previous_default):
            status_var.set(str(translated_default))
    except Exception:
        # A destroyed Tk variable must not interrupt a language switch.
        pass
    return str(translated_default)


def _source_translation_template(source_template: str) -> str:
    """Look up a content-addressed source template without formatting it."""
    source = str(source_template)
    key = "legacy_source_" + hashlib.sha1(source.encode("utf-8")).hexdigest()[:20]
    with _LOCK:
        fallback = _CATALOGS.get("en", {})
        current = _CATALOGS.get(_LANGUAGE, {})
        return str(current.get(key, fallback.get(key, source)))


def translate_key(key: str) -> str | None:
    """Return the text of a language key, or None when no catalog contains it."""
    with _LOCK:
        text = _CATALOGS.get(_LANGUAGE, {}).get(key, _CATALOGS.get("en", {}).get(key))
    return None if text is None else str(text)


def translate_source_text(source_template: str, **values: Any) -> str:
    """Translate a legacy source-text template through the language catalogs.

    Keys are content-addressed so translating existing UI/worker messages does
    not require changing their runtime call signatures. English is the fallback
    for every language; German retains the original German source template.
    """
    template = _source_translation_template(source_template)
    if values:
        try:
            return template.format(**values)
        except (KeyError, ValueError, IndexError):
            return template
    return template


_PROGRESS_DYNAMIC_TEMPLATES: tuple[tuple[str, str], ...] = (
    (r"^Moved mod folder: (?P<folder>.+)$", "Moved mod folder: {folder}"),
    (r"^Scanned Vortex mod: (?P<name>.+)$", "Scanned Vortex mod: {name}"),
    (
        r"^Copying bundled Collection files: (?P<filename>.+)$",
        "Copying bundled Collection files: {filename}",
    ),
    (
        r"^Copying bundled mod (?P<name>.+): (?P<filename>.+)$",
        "Copying bundled mod {name}: {filename}",
    ),
    (r"^Copying bundled mod (?P<name>.+)$", "Copying bundled mod {name}"),
    (r"^Preparing mod (?P<index>\d+)/(?P<total>\d+): (?P<name>.+)$", "Preparing mod {index}/{total}: {name}"),
    (r"^Staging (?P<mod>.+): (?P<file_label>.+)$", "Staging {mod}: {file_label}"),
    (r"^Creating installed mod-files ZIP archive: (?P<filename>.+)$", "Creating installed mod-files ZIP archive: {filename}"),
    (r"^Extracting from installed mod-files ZIP archive: (?P<filename>.+)$", "Extracting from installed mod-files ZIP archive: {filename}"),
    (r"^Creating installed mod-files ZIP archive \((?P<threads>\d+) threads\)$", "Creating installed mod-files ZIP archive ({threads} threads)"),
    (r"^Extracting installed mod-files ZIP archive \((?P<threads>\d+) threads\)$", "Extracting installed mod-files ZIP archive ({threads} threads)"),
    (r"^Copying MO2 mod file: (?P<filename>.+)$", "Copying MO2 mod file: {filename}"),
    (r"^Copied MO2 mod file: (?P<filename>.+)$", "Copied MO2 mod file: {filename}"),
    (r"^Copying (?P<mod>.+): (?P<file_label>.+)$", "Copying {mod}: {file_label}"),
    (
        r"^MO2 native archive installation: (?P<current>\d+)/(?P<total>\d+)(?: (?P<mod>.*))?$",
        "MO2 native archive installation: {current}/{total} {mod}",
    ),
)


# For path-/identity-oriented progress messages, keep runtime values visible
# even while the target locale still contains a deferred translation token.
_PROGRESS_PRESERVE_DETAILS_TEMPLATES = {
    "Moved mod folder: {folder}",
    "Scanned Vortex mod: {name}",
    "Copying bundled Collection files: {filename}",
    "Copying bundled mod {name}",
    "Copying bundled mod {name}: {filename}",
    "Preparing mod {index}/{total}: {name}",
    "Staging {mod}: {file_label}",
    "Creating installed mod-files ZIP archive: {filename}",
    "Extracting from installed mod-files ZIP archive: {filename}",
    "Copying MO2 mod file: {filename}",
    "Copied MO2 mod file: {filename}",
    "Copying {mod}: {file_label}",
    "MO2 native archive installation: {current}/{total} {mod}",
}

# Canonical source strings used by progress widgets. Keeping these here makes
# the English catalogue and the localization audit share one authoritative list.
_PROGRESS_STATIC_SOURCES: tuple[str, ...] = (
    "Scanning MO2 source profile",
    "Preparing MO2 profile copy",
    "No additional profile files to copy",
    "Starting",
    "Starting handoff",
    "Preparing installed mod files",
    "Mod-file archive verified",
    "Verifying installed mod-files archive",
    "Installed mod-files archive verified",
    "Inspecting and matching Collection rules",
    "Vortex Collection verified",
    "Installed mod files inventoried",
    "Matching existing Vortex downloads",
    "Creating pre-write safety backup",
    "Pre-write rollback snapshot ready",
    "Writing native Vortex Collection metadata",
    "Collection metadata written; verifying Vortex read-back",
    "Verifying packed mod-file archive",
    "Linking transferred Vortex mods",
    "Creating pre-transfer backup",
    "Preparing source scan",
    "Transfer complete",
    "Pre-transfer backup complete",
    "Source scan complete",
    "Transferring target mods",
    "Transferring profile data",
    "Profile data phase complete",
    "Mod transfer phase complete",
    "Quick manifest structure check",
    "Manifest structure check complete",
    "Close Vortex to continue with metadata transfer and final verification.",
    "Close MO2 to continue with metadata transfer and final verification.",
    "Copying bundled Collection files",
)

# These units are appended to Profile Transfer's visible progress caption. The
# other Collection worker unit values are internal phase/counter identifiers and
# are deliberately not listed as caption translations.
_PROGRESS_VISIBLE_UNIT_SOURCES: tuple[str, ...] = (
    "scan", "files", "metadata", "backup", "rollback", "mods",
    "mod_file_copy", "mod_file_move", "archive_create", "archive_extract",
    "bundle_copy", "fomod_archive_check", "transfer", "profile_data",
    "manifest", "metadata_apply", "archive_install", "archive_install_close",
    "complete",
)


def progress_translation_sources() -> tuple[str, ...]:
    """Return every fixed, dynamic-template and visible-unit progress source."""
    dynamic_templates = tuple(template for _pattern, template in _PROGRESS_DYNAMIC_TEMPLATES)
    return tuple(dict.fromkeys((
        *_PROGRESS_STATIC_SOURCES,
        *_PROGRESS_VISIBLE_UNIT_SOURCES,
        *dynamic_templates,
    )))


def _translate_progress_segment(segment: str) -> str:
    """Translate one fixed or parameterized progress-caption segment."""
    source = str(segment or "")
    direct_template = _source_translation_template(source)
    if direct_template != source:
        return direct_template
    for pattern, template in _PROGRESS_DYNAMIC_TEMPLATES:
        match = re.fullmatch(pattern, source)
        if match:
            translated_template = _source_translation_template(template)
            values = {key: (value if value is not None else "") for key, value in match.groupdict().items()}
            try:
                rendered = translated_template.format(**values)
                if translated_template.startswith("[[UITEXT_") and template in _PROGRESS_PRESERVE_DETAILS_TEMPLATES:
                    detail_values = [str(value) for value in values.values() if value not in (None, "")]
                    if detail_values:
                        rendered = f"{rendered} — {' · '.join(detail_values)}"
                # MO2 emits no trailing mod name when the native installer has
                # not yet reported the active job; preserve that valid caption.
                return rendered.rstrip() if template.startswith("MO2 native archive installation:") else rendered
            except (KeyError, ValueError, IndexError):
                return translated_template
    # Some copy helpers add a filename to a dynamically selected, but otherwise
    # fixed, label (for example "Copying bundled mod X: file.nif"). Translate
    # the label and preserve the filename even when the whole string has no
    # dedicated regex template.
    if ": " in source:
        label, detail = source.split(": ", 1)
        translated_label = _translate_progress_segment(label)
        if translated_label != label:
            return f"{translated_label}: {detail}"
    return source


def translate_progress_text(status: str) -> str:
    """Translate progress captions shared by all categories without translating filenames.

    Fixed phase names are looked up directly. Common dynamic captions are matched
    against registered templates, while filenames, mod names, counts and byte sizes
    are retained verbatim. Existing already-localized captions pass through intact.
    """
    text = str(status or "")
    if not text:
        return text
    # Profile Transfer appends the unit as a trailing parenthesized label.
    units = set(_PROGRESS_VISIBLE_UNIT_SOURCES)
    match = re.fullmatch(r"(?P<label>.+) \((?P<unit>[A-Za-z0-9_]+)\)", text)
    if match and match.group("unit") in units:
        label = translate_progress_text(match.group("label"))
        unit = _translate_progress_segment(match.group("unit"))
        return f"{label} ({unit})"
    # Collection archive captions combine several independently useful fragments.
    if " · " in text:
        return " · ".join(_translate_progress_segment(part) for part in text.split(" · "))
    return _translate_progress_segment(text)
