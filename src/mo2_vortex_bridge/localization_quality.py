"""Validation helpers for language JSON catalogs and live UI translation coverage."""
from __future__ import annotations

import ast
import hashlib
import json
import re
from pathlib import Path
from string import Formatter
from typing import Any

from .localization import progress_translation_sources


LONG_TEXT_PLACEHOLDER_PATTERN = re.compile(r"^\[\[LONGTEXT_\d{3,}_[A-Z0-9_]+\]\]$")
UI_TEXT_PLACEHOLDER_PATTERN = re.compile(r"^\[\[UITEXT_\d{4,}_[A-Z0-9_]+\]\]$")
NON_TRANSLATABLE_PRODUCT_BRAND_KEYS = {"window_title", "app_title", "error_title"}
# DLC listings and manager/source identifiers. They may stay in English in every
# locale without counting as untranslated. TRANSLATABLE_DISPLAY_NAME_TERMS below
# lists the entries that may be translated as well.
NON_TRANSLATABLE_DISPLAY_NAME_KEYS = {
    "info_dlc_morrowind", "info_dlc_oblivion", "info_dlc_skyrim", "info_dlc_teso",
    "info_dlc_fallout3", "info_dlc_falloutnv", "info_dlc_fallout4",
    "info_dlc_fallout4vr", "info_dlc_starfield", "info_dlc_cyberpunk",
    "info_dlc_dragonage", "info_dlc_darkestdungeon", "info_dlc_darksouls",
    "info_dlc_divinity", "info_dlc_kerbal", "info_dlc_kingdomcome",
    "info_dlc_bannerlord", "info_dlc_nomanssky", "info_dlc_stardew",
    "info_dlc_witcher", "info_dlc_valheim",
    "transfer_direction_vortex_to_mo2", "transfer_direction_mo2_to_vortex",
    "transfer_direction_vortex_to_vortex", "transfer_direction_mo2_to_mo2",
    "collection_source_mo2_profile", "collection_source_vortex_profile",
    "collection_source_vortex_collection",
}
# English and a translation are both fine for these entries. The manager names
# listed here must stay in a translation; DLC titles may be translated freely.
TRANSLATABLE_DISPLAY_NAME_TERMS = {
    **{key: () for key in NON_TRANSLATABLE_DISPLAY_NAME_KEYS if key.startswith("info_dlc_")},
    "collection_source_mo2_profile": ("MO2",),
    "collection_source_vortex_profile": ("Vortex",),
    "collection_source_vortex_collection": ("Vortex",),
}


def display_name_is_valid(key: str, value: object, english: str) -> bool:
    if value == english:
        return True
    terms = TRANSLATABLE_DISPLAY_NAME_TERMS.get(key)
    return (terms is not None and isinstance(value, str) and bool(value.strip())
            and not value.startswith("[[") and all(term in value for term in terms))


# Fully translated runtime messages can be kept as ordinary locale strings rather
# than placeholder worklist items. This set is intentionally small and explicit.
NON_PLACEHOLDER_TRANSLATED_KEYS = {"legacy_source_a1c69cb06f016252125c"}
# Preserve this already-established German hpatchz phase caption. It is consumed
# by an existing runtime progress test and is intentionally not part of the
# deferred general-purpose locale translation pass.
PRESERVE_EXISTING_LOCALE_TRANSLATIONS = {
    "de": {"legacy_source_f5e1af946a7a2e34224b"},
}
# These exact values are correct in the target locale: product names, standard
# protocol/feature acronyms, or words spelled identically in that language.
NON_TRANSLATABLE_EXACT_KEYS_BY_LOCALE = {
    "de": {"import_notice_info_label", "wj_size_gib", "skyrim_vm_ref_sdm", "skyrim_vm_source_bobw",
           "skyrim_vm_source_sdm", "skyrim_vm_source_sdt", "transfer_warning_close",
           "legacy_source_0576fc3ae8a0b0de4774", "legacy_source_0e5b68f0729d2be60c57"},
    "arz": {"skyrim_vm_ref_sdm", "skyrim_vm_source_sdm", "skyrim_vm_source_sdt",
            "legacy_source_0576fc3ae8a0b0de4774", "legacy_source_0e5b68f0729d2be60c57"},
    "es": {"launch_manager_no", "no", "skyrim_vm_ref_sdm", "skyrim_vm_source_bobw",
           "skyrim_vm_source_sdm", "skyrim_vm_source_sdt", "wj_value_no",
           "legacy_source_0576fc3ae8a0b0de4774", "legacy_source_0e5b68f0729d2be60c57"},
    "fr": {"legacy_source_3fc66ee357145c86940b", "skyrim_vm_source_bobw", "skyrim_vm_source_sdm", "skyrim_vm_source_sdt",
           "tab_collection_transfer", "transfer_target_group", "transfer_warning_close",
           "legacy_source_0576fc3ae8a0b0de4774", "legacy_source_0e5b68f0729d2be60c57"},
    "pt": {"skyrim_vm_ref_sdm", "skyrim_vm_source_bobw", "skyrim_vm_source_sdm",
           "skyrim_vm_source_sdt", "transfer_warning_close",
           "legacy_source_0576fc3ae8a0b0de4774", "legacy_source_0e5b68f0729d2be60c57"},
    # Single words that these languages use in their English form:
    # 3fc6 mods, 4c24 metadata, 8912 backup, a1f1 files, ff3a rollback, ffa9 scan.
    "ha": {"legacy_source_3fc66ee357145c86940b", "legacy_source_4c24b2612e94e2ae622e"},
    "id": {"legacy_source_4c24b2612e94e2ae622e"},
    "sw": {"legacy_source_4c24b2612e94e2ae622e"},
    "pcm": {"transfer_matching_and", "transfer_matching_or",
            "legacy_source_3fc66ee357145c86940b", "legacy_source_4c24b2612e94e2ae622e",
            "legacy_source_89121dc99c7db9ce2553", "legacy_source_a1f13b3bc20a296e08c2",
            "legacy_source_ff3a6f3b41f1c1e00b77", "legacy_source_ffa9c24c6823e27f40d9"},
}
# The column "Collection Modification Packs" may keep its English name or be translated.
for _locale in ("ar", "arz", "bn", "de", "es", "fr", "ha", "hi", "id", "ja", "mr", "pcm", "pt", "ru", "sw", "te", "ur", "vi", "zh"):
    NON_TRANSLATABLE_EXACT_KEYS_BY_LOCALE.setdefault(_locale, set()).add("wj_column_pack_mods")


# Official mod/tool titles and established technical acronyms are proper names,
# not untranslated UI prose. Keep their source spelling consistently in every
# locale; explanatory labels and surrounding descriptions remain localized.
_NON_TRANSLATABLE_SHARED_TERMS = {
    "legacy_source_0576fc3ae8a0b0de4774",  # FOMOD
    "legacy_source_0e5b68f0729d2be60c57",  # Vortex Engine Injector feature label
    "legacy_source_f0fee5e4ad3e4dd448c0",  # Skyrim Downgrade Tool
    "legacy_source_8f991e06b4eb13209da3",  # Best of Both Worlds Patcher
    "legacy_source_4544a9cfe1c2aef17a9c",  # SSE Version Swapper Suite
    "legacy_source_cc593d759dfd32f501c6",  # Skyrim Downgrade Manager
    "skyrim_vm_ref_sdm",
    "skyrim_vm_source_bobw",
    "skyrim_vm_source_sdt",
    "skyrim_vm_source_sdm",
    "skyrim_vm_source_ssevss",
    "skyrim_vm_reference_sdt",
    "skyrim_vm_reference_bobw",
    "skyrim_vm_reference_ssevss",
    "wj_size_gib",  # Standardized quantity plus IEC storage unit; identical in every locale.
    "wj_dialog_title",  # Official Wabbajack product name.
    "skyrim_vm_log_reliquary_action",  # Official Reliquary product name used as a log prefix.
}
for _locale_code in (
    "ar", "arz", "bn", "de", "es", "fr", "ha", "hi", "id", "ja",
    "mr", "pcm", "pt", "ru", "sw", "te", "ur", "vi", "zh",
):
    NON_TRANSLATABLE_EXACT_KEYS_BY_LOCALE.setdefault(_locale_code, set()).update(
        _NON_TRANSLATABLE_SHARED_TERMS | NON_TRANSLATABLE_DISPLAY_NAME_KEYS
    )


class DuplicateLanguageKeyError(ValueError):
    """Raised when a language JSON object contains a duplicate key."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateLanguageKeyError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def load_language_json(path: Path) -> dict[str, Any]:
    """Load a UTF-8 language JSON file and reject duplicate keys."""
    data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_object)
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: the JSON root must be an object")
    return data


def format_fields(template: Any) -> set[str]:
    """Return the named format fields used by a translation template."""
    fields: set[str] = set()
    try:
        for _literal, field_name, _format_spec, _conversion in Formatter().parse(str(template)):
            if field_name:
                fields.add(field_name.split(".", 1)[0].split("[", 1)[0])
    except ValueError:
        return {"<invalid-format-string>"}
    return fields



def _constant_strings(node: ast.AST, constants: dict[str, str]) -> list[str]:
    """Resolve literal strings, simple concatenations, conditionals and constants."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Name):
        value = constants.get(node.id)
        return [value] if value is not None else []
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _constant_strings(node.left, constants)
        right = _constant_strings(node.right, constants)
        if left and right:
            return [a + b for a in left for b in right]
    if isinstance(node, ast.IfExp):
        return list(dict.fromkeys(
            _constant_strings(node.body, constants) + _constant_strings(node.orelse, constants)
        ))
    return []


def discover_active_translation_keys(project_root: Path) -> dict[str, Any]:
    """Discover literal UI keys and legacy dynamic messages referenced by source.

    `_t("key")` calls contribute their literal key. `_tr_source("message")`
    calls are converted to the content-addressed key used at runtime. Simple
    concatenations and module-level string constants are resolved as well.
    """
    source_dir = project_root / "src"
    static_keys: set[str] = set()
    dynamic_keys: set[str] = set()
    dynamic_sites: list[dict[str, Any]] = []
    parse_errors: dict[str, str] = {}
    if not source_dir.is_dir():
        return {
            "keys": set(), "static_keys": set(), "dynamic_keys": set(),
            "dynamic_calls": 0, "dynamic_sites": [],
            "parse_errors": {str(source_dir): "source directory not found"},
        }

    for path in sorted(source_dir.rglob("*.py")):
        try:
            source_text = path.read_text(encoding="utf-8")
            tree = ast.parse(source_text, filename=str(path))
        except (OSError, UnicodeError, SyntaxError) as exc:
            parse_errors[str(path.relative_to(project_root))] = str(exc)
            continue
        constants: dict[str, str] = {}
        for statement in tree.body:
            if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                value_node = statement.value
                targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                values = _constant_strings(value_node, constants) if value_node is not None else []
                if len(values) == 1:
                    for target in targets:
                        if isinstance(target, ast.Name):
                            constants[target.id] = values[0]
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            name = function.attr if isinstance(function, ast.Attribute) else function.id if isinstance(function, ast.Name) else ""
            if name in {"_t", "tr", "translate"} and node.args:
                values = _constant_strings(node.args[0], constants)
                if values:
                    static_keys.update(values)
            elif name in {"_tr_source", "translate_source_text"} and node.args:
                source_messages = _constant_strings(node.args[0], constants)
                if source_messages:
                    for source_message in source_messages:
                        key = "legacy_source_" + hashlib.sha1(source_message.encode("utf-8")).hexdigest()[:20]
                        dynamic_keys.add(key)
                else:
                    dynamic_sites.append({
                        "file": str(path.relative_to(project_root)),
                        "line": node.lineno,
                        "expression": ast.unparse(node.args[0]),
                    })
    # ProgressDisplay uses the content-addressed runtime translator rather than
    # calling _tr_source() at every site. Register its canonical fixed labels,
    # parameterized templates and visible phase suffixes explicitly so the
    # English and deferred-locale audits cannot miss them.
    for source_message in progress_translation_sources():
        key = "legacy_source_" + hashlib.sha1(source_message.encode("utf-8")).hexdigest()[:20]
        dynamic_keys.add(key)
    return {
        "keys": static_keys | dynamic_keys,
        "static_keys": static_keys,
        "dynamic_keys": dynamic_keys,
        "dynamic_calls": len(dynamic_sites),
        "dynamic_sites": dynamic_sites,
        "parse_errors": parse_errors,
    }


def audit_language_directory(folder: Path, project_root: Path | None = None) -> dict[str, Any]:
    """Audit all locale files against the set of translation keys used by source.

    The report includes both active UI coverage and full-catalog coverage. Strict
    mode consumers should fail on active missing keys, untranslated normal UI
    strings, invalid/mismatched placeholders, duplicate JSON keys, and root-level
    translation entries. Stale catalog-only keys are reported separately.
    """
    files = sorted(folder.glob("*.json"), key=lambda path: path.name.casefold())
    parsed: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    root_entries: dict[str, list[str]] = {}
    for path in files:
        try:
            data = load_language_json(path)
            parsed[path.stem.casefold()] = data
            raw_translations = data.get("translations")
            if not isinstance(raw_translations, dict):
                errors[path.stem.casefold()] = "translations must be a JSON object"
            extra = [
                key for key, value in data.items()
                if key not in {"language_name", "locale", "fallback_language", "translations"}
                and isinstance(value, str)
            ]
            root_entries[path.stem.casefold()] = sorted(extra)
        except Exception as exc:
            errors[path.stem.casefold()] = str(exc)

    english_data = parsed.get("en", {})
    english = {str(key): str(value) for key, value in english_data.get("translations", {}).items()}
    full_baseline = set(english)
    root = project_root or folder.parent
    worklist_path = root / "localization" / "worklists" / "LOCALIZATION_LONG_TEXT_WORKLIST.json"
    long_text_placeholders: dict[str, str] = {}
    worklist_error: str | None = None
    if worklist_path.is_file():
        try:
            worklist = load_language_json(worklist_path)
            entries = worklist.get("entries", [])
            if not isinstance(entries, list):
                raise ValueError("entries must be a JSON array")
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("key"), str) or not isinstance(entry.get("placeholder"), str):
                    raise ValueError("each worklist entry must contain key and placeholder strings")
                key = entry["key"]
                token = entry["placeholder"]
                if not LONG_TEXT_PLACEHOLDER_PATTERN.fullmatch(token):
                    raise ValueError(f"invalid long-text placeholder for {key}: {token}")
                if key in long_text_placeholders:
                    raise ValueError(f"duplicate long-text worklist key: {key}")
                if token in long_text_placeholders.values():
                    raise ValueError(f"duplicate long-text placeholder token: {token}")
                if key not in english or entry.get("source_en") != english.get(key):
                    raise ValueError(f"worklist source text does not match English catalog for {key}")
                long_text_placeholders[key] = token
        except Exception as exc:
            worklist_error = str(exc)
    ui_worklist_path = root / "localization" / "worklists" / "LOCALIZATION_UI_TEXT_WORKLIST.json"
    ui_text_placeholders: dict[str, str] = {}
    ui_worklist_error: str | None = None
    if ui_worklist_path.is_file():
        try:
            ui_worklist = load_language_json(ui_worklist_path)
            declared_display_keys = set(ui_worklist.get("non_translatable_display_name_keys", []))
            if declared_display_keys != NON_TRANSLATABLE_DISPLAY_NAME_KEYS:
                raise ValueError(
                    "non_translatable_display_name_keys does not match the project policy "
                    f"(missing={sorted(NON_TRANSLATABLE_DISPLAY_NAME_KEYS - declared_display_keys)}, "
                    f"extra={sorted(declared_display_keys - NON_TRANSLATABLE_DISPLAY_NAME_KEYS)})"
                )
            archived_display_entries = ui_worklist.get("non_translatable_display_name_entries", [])
            if not isinstance(archived_display_entries, list):
                raise ValueError("non_translatable_display_name_entries must be a JSON array")
            archived_display_keys: set[str] = set()
            for entry in archived_display_entries:
                if (not isinstance(entry, dict) or not isinstance(entry.get("key"), str)
                        or not isinstance(entry.get("placeholder"), str)):
                    raise ValueError("each archived display-name entry must contain key and placeholder strings")
                key = entry["key"]
                if key in archived_display_keys:
                    raise ValueError(f"duplicate archived display-name entry: {key}")
                if key not in NON_TRANSLATABLE_DISPLAY_NAME_KEYS:
                    raise ValueError(f"unexpected archived display-name entry: {key}")
                if key not in english or entry.get("source_en") != english.get(key):
                    raise ValueError(f"archived display-name source text does not match English catalog for {key}")
                if not UI_TEXT_PLACEHOLDER_PATTERN.fullmatch(entry["placeholder"]):
                    raise ValueError(f"invalid archived UI-text placeholder for {key}: {entry['placeholder']}")
                archived_display_keys.add(key)
            if archived_display_keys != NON_TRANSLATABLE_DISPLAY_NAME_KEYS:
                raise ValueError(
                    "archived display-name entries do not cover the protected key set "
                    f"(missing={sorted(NON_TRANSLATABLE_DISPLAY_NAME_KEYS - archived_display_keys)})"
                )
            entries = ui_worklist.get("entries", [])
            if not isinstance(entries, list):
                raise ValueError("entries must be a JSON array")
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("key"), str) or not isinstance(entry.get("placeholder"), str):
                    raise ValueError("each UI worklist entry must contain key and placeholder strings")
                key = entry["key"]
                token = entry["placeholder"]
                if not UI_TEXT_PLACEHOLDER_PATTERN.fullmatch(token):
                    raise ValueError(f"invalid UI-text placeholder for {key}: {token}")
                if key in ui_text_placeholders or key in long_text_placeholders:
                    raise ValueError(f"duplicate UI placeholder worklist key: {key}")
                if token in ui_text_placeholders.values() or token in long_text_placeholders.values():
                    raise ValueError(f"duplicate UI placeholder token: {token}")
                if key not in english or entry.get("source_en") != english.get(key):
                    raise ValueError(f"UI worklist source text does not match English catalog for {key}")
                ui_text_placeholders[key] = token
        except Exception as exc:
            ui_worklist_error = str(exc)
    if ui_worklist_path.is_file():
        expected_ui_keys = (
            full_baseline
            - set(long_text_placeholders)
            - NON_TRANSLATABLE_PRODUCT_BRAND_KEYS
            - NON_TRANSLATABLE_DISPLAY_NAME_KEYS
            - NON_PLACEHOLDER_TRANSLATED_KEYS
        )
        if set(ui_text_placeholders) != expected_ui_keys:
            missing_ui_worklist = sorted(expected_ui_keys - set(ui_text_placeholders))
            extra_ui_worklist = sorted(set(ui_text_placeholders) - expected_ui_keys)
            ui_worklist_error = (
                f"UI worklist does not cover the full catalog (missing={missing_ui_worklist[:10]}, "
                f"extra={extra_ui_worklist[:10]})"
            )
    active = discover_active_translation_keys(root)
    active_keys = set(active["keys"]) if active["keys"] else set(full_baseline)
    missing_from_english = sorted(active_keys - set(english))
    active_keys &= set(english)

    languages: dict[str, Any] = {}
    for code, data in parsed.items():
        current = {str(key): str(value) for key, value in data.get("translations", {}).items()}
        missing = sorted(active_keys - set(current)) if code != "en" else []
        extra = sorted(set(current) - full_baseline) if code != "en" else []
        reserved_long_texts = sorted(
            key for key, token in long_text_placeholders.items()
            if code != "en" and current.get(key) == token
        )
        reserved_ui_texts = sorted(
            key for key, token in ui_text_placeholders.items()
            if code != "en" and current.get(key) == token
        )
        ui_text_placeholder_mismatches = sorted(
            key for key, token in ui_text_placeholders.items()
            if code != "en" and isinstance(current.get(key), str)
            and current.get(key, "").startswith("[[UITEXT_")
            and current.get(key) != token
        )
        unregistered_ui_text_placeholders = sorted(
            key for key, value in current.items()
            if code != "en" and isinstance(value, str)
            and value.startswith("[[UITEXT_")
            and key not in ui_text_placeholders
        )
        long_text_placeholder_mismatches = sorted(
            key for key, token in long_text_placeholders.items()
            if code != "en" and isinstance(current.get(key), str)
            and current.get(key, "").startswith("[[LONGTEXT_")
            and current.get(key) != token
        )
        unregistered_long_text_placeholders = sorted(
            key for key, value in current.items()
            if code != "en" and isinstance(value, str)
            and value.startswith("[[LONGTEXT_")
            and key not in long_text_placeholders
        )
        reserved_keys = set(reserved_long_texts) | set(reserved_ui_texts)
        brand_value_mismatches = sorted(
            key for key in NON_TRANSLATABLE_PRODUCT_BRAND_KEYS
            if code != "en" and key in english and current.get(key) != english[key]
        )
        non_translatable_display_name_mismatches = sorted(
            key for key in NON_TRANSLATABLE_DISPLAY_NAME_KEYS
            if code != "en" and key in english and not display_name_is_valid(key, current.get(key), english[key])
        )
        untranslated = sorted(
            key for key in (active_keys & set(current))
            if code != "en" and key not in reserved_keys
            and key not in NON_TRANSLATABLE_PRODUCT_BRAND_KEYS
            and key not in NON_TRANSLATABLE_EXACT_KEYS_BY_LOCALE.get(code, set())
            and current[key] == english[key]
        )
        placeholder_mismatches = sorted(
            key for key in (active_keys & set(current))
            if code != "en" and key not in reserved_keys
            and format_fields(current[key]) != format_fields(english[key])
        )
        invalid_placeholders = sorted(
            key for key, value in current.items()
            if format_fields(value) == {"<invalid-format-string>"}
        )
        languages[code] = {
            "name": str(data.get("language_name") or code),
            "key_count": len(current),
            "active_key_count": len(active_keys),
            "missing_keys": missing,
            "extra_keys": extra,
            "untranslated_english": untranslated,
            "placeholder_mismatches": placeholder_mismatches,
            "reserved_long_text_placeholders": reserved_long_texts,
            "long_text_placeholder_mismatches": long_text_placeholder_mismatches,
            "unregistered_long_text_placeholders": unregistered_long_text_placeholders,
            "reserved_ui_text_placeholders": reserved_ui_texts,
            "ui_text_placeholder_mismatches": ui_text_placeholder_mismatches,
            "unregistered_ui_text_placeholders": unregistered_ui_text_placeholders,
            "brand_value_mismatches": brand_value_mismatches,
            "non_translatable_display_name_mismatches": non_translatable_display_name_mismatches,
            "invalid_format_strings": invalid_placeholders,
            "root_level_translation_keys": root_entries.get(code, []),
            "inactive_catalog_keys": sorted(set(current) - active_keys),
        }

    return {
        "language_count": len(parsed),
        "english_key_count": len(full_baseline),
        "active_key_count": len(active_keys),
        "active_static_key_count": len(active["static_keys"]),
        "active_dynamic_key_count": len(active["dynamic_keys"]),
        "dynamic_source_calls_not_static": active["dynamic_calls"],
        "dynamic_source_call_sites": active["dynamic_sites"],
        "active_keys_missing_from_english": missing_from_english,
        "source_parse_errors": active["parse_errors"],
        "long_text_worklist_error": worklist_error,
        "long_text_placeholder_count": len(long_text_placeholders),
        "ui_text_worklist_error": ui_worklist_error,
        "ui_text_placeholder_count": len(ui_text_placeholders),
        "total_registered_placeholder_count": len(long_text_placeholders) + len(ui_text_placeholders),
        "non_translatable_product_brand_keys": sorted(NON_TRANSLATABLE_PRODUCT_BRAND_KEYS & full_baseline),
        "non_translatable_display_name_keys": sorted(NON_TRANSLATABLE_DISPLAY_NAME_KEYS & full_baseline),
        "unreserved_english_catalog_keys": sorted(
            full_baseline - set(long_text_placeholders) - set(ui_text_placeholders)
            - NON_TRANSLATABLE_PRODUCT_BRAND_KEYS - NON_TRANSLATABLE_DISPLAY_NAME_KEYS
            - NON_PLACEHOLDER_TRANSLATED_KEYS
        ),
        "languages": languages,
        "errors": errors,
    }
