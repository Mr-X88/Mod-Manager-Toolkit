#!/usr/bin/env python3
"""Audit localization coverage, formatting and JSON structure across every locale."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mo2_vortex_bridge.localization_quality import audit_language_directory  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true", help="fail when any active UI translation is missing or unchanged English")
    parser.add_argument("--json", action="store_true", help="print the full audit report as JSON")
    parser.add_argument("--locales", help="comma-separated locale codes to enforce (English is always included), e.g. de,arz,es,fr,pt")
    parser.add_argument("--full-catalog", action="store_true", help="also require stale/unused catalog entries in every language")
    parser.add_argument(
        "--allow-reserved-placeholders", "--allow-reserved-long-text",
        dest="allow_reserved_placeholders", action="store_true",
        help="accept registered LONGTEXT and UITEXT placeholders as an intentional translation-pending stage",
    )
    args = parser.parse_args()

    report = audit_language_directory(ROOT / "languages", ROOT)
    selected_locales = None
    if args.locales:
        selected_locales = {item.strip().casefold() for item in args.locales.split(",") if item.strip()}
        selected_locales.add("en")
        unknown = selected_locales - set(report["languages"])
        if unknown:
            parser.error("unknown locale code(s): " + ", ".join(sorted(unknown)))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"Language catalogs: {report['language_count']}")
        print(f"English catalog keys: {report['english_key_count']}")
        print(f"Reserved long-text templates: {report.get('long_text_placeholder_count', 0)}")
        print(f"Reserved UI-text templates: {report.get('ui_text_placeholder_count', 0)}")
        print(f"Total reserved UI keys: {report.get('total_registered_placeholder_count', 0)}")
        if report.get("unreserved_english_catalog_keys"):
            print(f"English catalog keys without a placeholder: {len(report['unreserved_english_catalog_keys'])}")
        print(
            f"Active source-referenced UI keys: {report['active_key_count']} "
            f"(static={report['active_static_key_count']}, dynamic={report['active_dynamic_key_count']})"
        )
        if report["dynamic_source_calls_not_static"]:
            print(f"Dynamic source-text calls require manual review: {report['dynamic_source_calls_not_static']}")
            for site in report["dynamic_source_call_sites"]:
                print(f"       {site['file']}:{site['line']} -> {site['expression']}")
        if report["active_keys_missing_from_english"]:
            print("Active keys missing from English:", ", ".join(report["active_keys_missing_from_english"]))
        if report["errors"]:
            print("Invalid files:")
            for code, error in sorted(report["errors"].items()):
                print(f"  {code}: {error}")
        for code, item in sorted(report["languages"].items()):
            if code == "en" or (selected_locales is not None and code not in selected_locales):
                continue
            print(
                f"{code:>4} | active-missing={len(item['missing_keys']):>3}"
                f" | unchanged-English={len(item['untranslated_english']):>3}"
                f" | placeholder-mismatch={len(item['placeholder_mismatches']):>3}"
                f" | long-text-pending={len(item.get('reserved_long_text_placeholders', [])):>3}"
                f" | ui-text-pending={len(item.get('reserved_ui_text_placeholders', [])):>4}"
                f" | protected-name-mismatch={len(item.get('non_translatable_display_name_mismatches', [])):>2}"
                f" | invalid-format={len(item['invalid_format_strings']):>2}"
                f" | root-level={len(item['root_level_translation_keys']):>2}"
            )
            if item["missing_keys"]:
                print("       missing sample: " + ", ".join(item["missing_keys"][:8]))
            if item["untranslated_english"]:
                print("       unchanged-English sample: " + ", ".join(item["untranslated_english"][:8]))
            if item["placeholder_mismatches"]:
                print("       placeholder sample: " + ", ".join(item["placeholder_mismatches"][:8]))
        print("\nTechnical product names and identifiers may legitimately remain English; all other unchanged-English entries require review.")

    scoped_errors = report["errors"] if selected_locales is None else {k: v for k, v in report["errors"].items() if k in selected_locales}
    failures = bool(
        scoped_errors
        or report["source_parse_errors"]
        or report["active_keys_missing_from_english"]
        or report["dynamic_source_calls_not_static"]
        or report.get("long_text_worklist_error")
        or report.get("ui_text_worklist_error")
        or report.get("unreserved_english_catalog_keys")
    )
    for code, item in report["languages"].items():
        if code == "en" or (selected_locales is not None and code not in selected_locales):
            continue
        failures = failures or bool(
            item["missing_keys"]
            or item["untranslated_english"]
            or item["placeholder_mismatches"]
            or item["invalid_format_strings"]
            or item["root_level_translation_keys"]
            or item.get("long_text_placeholder_mismatches")
            or item.get("unregistered_long_text_placeholders")
            or item.get("ui_text_placeholder_mismatches")
            or item.get("unregistered_ui_text_placeholders")
            or item.get("brand_value_mismatches")
            or item.get("non_translatable_display_name_mismatches")
        )
        if not args.allow_reserved_placeholders:
            failures = failures or bool(
                item.get("reserved_long_text_placeholders") or item.get("reserved_ui_text_placeholders")
            )
        if args.full_catalog:
            failures = failures or bool(item["inactive_catalog_keys"])
    return 1 if args.strict and failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
