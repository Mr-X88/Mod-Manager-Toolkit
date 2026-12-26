#!/usr/bin/env python3
"""Reserve one unique stable translation token for every non-English UI catalog entry.

English remains the canonical source. Existing localized strings are copied into
LOCALIZATION_UI_TEXT_WORKLIST.json before their catalog value is replaced.
Long-text entries already registered in LOCALIZATION_LONG_TEXT_WORKLIST.json keep
their existing LONGTEXT token and are not duplicated here.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mo2_vortex_bridge.localization_quality import (  # noqa: E402
    NON_PLACEHOLDER_TRANSLATED_KEYS, NON_TRANSLATABLE_DISPLAY_NAME_KEYS,
    PRESERVE_EXISTING_LOCALE_TRANSLATIONS, load_language_json,
)


def catalog_payload(data: dict[str, object]) -> dict[str, str]:
    """Return the canonical translation mapping from a language catalog."""
    translations = data.get("translations")
    if not isinstance(translations, dict):
        raise ValueError("language catalog must contain a translations object")
    return {str(key): str(value) for key, value in translations.items()}


def _write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    language_dir = ROOT / "languages"
    en_data = load_language_json(language_dir / "en.json")
    english = catalog_payload(en_data)
    long_worklist_path = ROOT / "localization" / "worklists" / "LOCALIZATION_LONG_TEXT_WORKLIST.json"
    long_worklist = load_language_json(long_worklist_path)
    long_entries = long_worklist.get("entries", [])
    long_by_key = {entry["key"]: entry for entry in long_entries}
    missing_long = set(long_by_key) - set(english)
    if missing_long:
        raise SystemExit(f"Long-text worklist contains unknown English keys: {sorted(missing_long)}")

    locale_paths = sorted(p for p in language_dir.glob("*.json") if p.stem.casefold() != "en")
    locale_data = {p.stem: load_language_json(p) for p in locale_paths}
    locale_maps = {code: catalog_payload(data) for code, data in locale_data.items()}

    # Product identity is a brand, not a translatable UI phrase. Keep these
    # three values intact in every locale; every other catalog key is reserved.
    brand_keys = {"window_title", "app_title", "error_title"}
    unknown_brand_keys = brand_keys - set(english)
    if unknown_brand_keys:
        raise SystemExit(f"Expected product-brand keys missing from English catalog: {sorted(unknown_brand_keys)}")
    ui_worklist_path = ROOT / "localization" / "worklists" / "LOCALIZATION_UI_TEXT_WORKLIST.json"
    existing_by_key: dict[str, dict[str, object]] = {}
    archived_display_by_key: dict[str, dict[str, object]] = {}
    if ui_worklist_path.is_file():
        existing_worklist = load_language_json(ui_worklist_path)
        for old_entry in existing_worklist.get("entries", []):
            if isinstance(old_entry, dict) and isinstance(old_entry.get("key"), str):
                existing_by_key[old_entry["key"]] = old_entry
        for old_entry in existing_worklist.get("non_translatable_display_name_entries", []):
            if isinstance(old_entry, dict) and isinstance(old_entry.get("key"), str):
                archived_display_by_key[old_entry["key"]] = old_entry

    # Keep retired worklist entries (including their original locale values) as
    # an audit trail, but do not expose them as translation work items.
    display_name_entries: list[dict[str, object]] = []
    for key in sorted(NON_TRANSLATABLE_DISPLAY_NAME_KEYS):
        old_entry = existing_by_key.get(key) or archived_display_by_key.get(key)
        if old_entry is None:
            raise SystemExit(f"Protected display-name key has no preserved worklist record: {key}")
        if old_entry.get("source_en") != english.get(key):
            raise SystemExit(f"English source changed for protected display-name key {key}; review the worklist manually")
        display_name_entries.append(old_entry)

    from mo2_vortex_bridge.localization_quality import format_fields
    ui_keys = sorted(
        set(english) - set(long_by_key) - brand_keys - NON_TRANSLATABLE_DISPLAY_NAME_KEYS
        - NON_PLACEHOLDER_TRANSLATED_KEYS
    )
    entries: list[dict[str, object]] = []
    existing_numbers = []
    for old_entry in [*existing_by_key.values(), *archived_display_by_key.values()]:
        match = re.fullmatch(r"UITEXT_(\d{4,})", str(old_entry.get("id", "")))
        if match:
            existing_numbers.append(int(match.group(1)))
    next_number = max(existing_numbers, default=0) + 1
    for key in ui_keys:
        old_entry = existing_by_key.get(key)
        if old_entry:
            if old_entry.get("source_en") != english[key]:
                raise SystemExit(f"English source changed for already reserved key {key}; review the worklist manually")
            placeholder = str(old_entry.get("placeholder", ""))
            if not re.fullmatch(r"\[\[UITEXT_\d{4,}_[A-Z0-9_]+\]\]", placeholder):
                raise SystemExit(f"Existing UI placeholder is invalid for {key}: {placeholder}")
            entries.append(old_entry)
            continue

        number = next_number
        next_number += 1
        slug = re.sub(r"[^A-Z0-9]+", "_", key.upper()).strip("_") or "TEXT"
        placeholder = f"[[UITEXT_{number:04d}_{slug}]]"
        previous_values: dict[str, str] = {}
        previously_missing: list[str] = []
        for code, translations in locale_maps.items():
            old_value = translations.get(key)
            if isinstance(old_value, str) and not old_value.startswith(("[[UITEXT_", "[[LONGTEXT_")):
                previous_values[code] = old_value
            elif old_value is None:
                previously_missing.append(code)
            else:
                raise SystemExit(
                    f"{key} already contains a placeholder in {code}, but no matching worklist entry exists; "
                    "restore the original catalog or worklist before regenerating"
                )
        entries.append({
            "id": f"UITEXT_{number:04d}",
            "key": key,
            "placeholder": placeholder,
            "source_language": "en",
            "source_en": english[key],
            "source_character_count": len(english[key]),
            "format_fields": sorted(format_fields(english[key])),
            "previous_values": previous_values,
            "previously_missing_locales": previously_missing,
        })

    worklist = {
        "schema_version": 1,
        "purpose": "Unique placeholder reservation for every canonical English catalog key not already reserved as a long text.",
        "policy": {
            "one_token_per_translation_key": True,
            "same_token_across_all_non_english_locales": True,
            "english_catalog_unchanged": True,
            "previous_localized_values_preserved": True,
            "long_text_tokens_preserved_in_separate_worklist": True,
            "product_brand_keys_kept_unchanged": sorted(brand_keys),
            "display_names_and_manager_identifiers_kept_unchanged": sorted(NON_TRANSLATABLE_DISPLAY_NAME_KEYS),
            "fully_translated_non_placeholder_keys": sorted(NON_PLACEHOLDER_TRANSLATED_KEYS),
        },
        "english_catalog_key_count": len(english),
        "existing_long_text_key_count": len(long_by_key),
        "non_translatable_product_brand_keys": sorted(brand_keys),
        "non_translatable_display_name_keys": sorted(NON_TRANSLATABLE_DISPLAY_NAME_KEYS),
        "non_translatable_display_name_entries": display_name_entries,
        "ui_text_placeholder_count": len(entries),
        "locales": sorted(locale_maps),
        "entries": entries,
    }
    _write_json(ui_worklist_path, worklist)

    placeholder_by_key = {entry["key"]: entry["placeholder"] for entry in entries}
    for path in locale_paths:
        data = locale_data[path.stem]
        translations = data.get("translations")
        if not isinstance(translations, dict):
            translations = {}
        for key in english:
            if key in long_by_key:
                translations[key] = long_by_key[key]["placeholder"]
            elif key in brand_keys or key in NON_TRANSLATABLE_DISPLAY_NAME_KEYS:
                # Product/DLC names and manager/source identifiers are proper
                # names; keep the canonical source spelling in every locale.
                translations[key] = english[key]
            elif key in NON_PLACEHOLDER_TRANSLATED_KEYS:
                # Preserve the already-reviewed locale text for the explicitly
                # exempt fully translated keys; these do not receive UITEXT tokens.
                old_entry = existing_by_key.get(key, {})
                previous = old_entry.get("previous_values", {}) if isinstance(old_entry, dict) else {}
                saved_value = previous.get(path.stem) if isinstance(previous, dict) else None
                current_value = locale_maps.get(path.stem, {}).get(key)
                candidate = saved_value or current_value
                if isinstance(candidate, str) and not candidate.startswith(("[[UITEXT_", "[[LONGTEXT_")):
                    translations[key] = candidate
                else:
                    translations[key] = english[key]
            elif key in PRESERVE_EXISTING_LOCALE_TRANSLATIONS.get(path.stem, set()):
                old_entry = existing_by_key.get(key, {})
                previous = old_entry.get("previous_values", {}) if isinstance(old_entry, dict) else {}
                saved_value = previous.get(path.stem) if isinstance(previous, dict) else None
                if isinstance(saved_value, str) and not saved_value.startswith(("[[UITEXT_", "[[LONGTEXT_")):
                    translations[key] = saved_value
                else:
                    translations[key] = placeholder_by_key[key]
            else:
                translations[key] = placeholder_by_key[key]
        data["translations"] = translations
        _write_json(path, data)

    print(f"English catalog keys: {len(english)}")
    print(f"Existing long-text placeholders retained: {len(long_by_key)}")
    print(f"New unique UI-text placeholders: {len(entries)}")
    print(f"Protected brand keys kept in English: {len(brand_keys)}")
    print(f"Protected display-name/identifier keys kept in English: {len(NON_TRANSLATABLE_DISPLAY_NAME_KEYS)}")
    print(f"Non-English locales updated: {len(locale_paths)}")
    total_placeholders_per_locale = len(long_by_key) + len(entries)
    print(f"Total reserved placeholder keys per locale: {total_placeholders_per_locale}")
    print(f"Total placeholder values across locales: {total_placeholders_per_locale * len(locale_paths)}")
    print(f"Previous values saved: {sum(len(e['previous_values']) for e in entries)}")
    print(f"Previously missing locale values recorded: {sum(len(e['previously_missing_locales']) for e in entries)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
