from __future__ import annotations

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

from mo2_vortex_bridge import vortex_files
from mo2_vortex_bridge.import_notices import (
    analyze_collection_import_package,
    analyze_mo2_profile_source,
    analyze_vortex_profile_source,
    build_transfer_result_notices,
    normalize_import_notices,
    read_collection_manifest_preview,
)


def _severity(notices: list[dict[str, str]], code: str) -> str | None:
    return next((item["severity"] for item in notices if item["code"] == code), None)


def test_vortex_missing_original_archive_is_an_info_notice(tmp_path: Path, monkeypatch) -> None:
    state = {
        "persistent": {
            "mods": {"skyrimse": {
                "mod-one": {
                    "archiveId": "archive-one",
                    "attributes": {"modName": "BodyLanguage", "fileName": "BodyLanguage.zip"},
                },
            }},
            "downloads": {"files": {"archive-one": {"localPath": "BodyLanguage.zip"}}},
            "profiles": {"profile-one": {
                "id": "profile-one", "gameId": "skyrimse",
                "modState": {"mod-one": {"enabled": True}},
            }},
        },
        "settings": {"downloads": {"path": str(tmp_path / "Downloads")}},
    }

    monkeypatch.setattr(
        vortex_files, "_resolve_vortex_download_archive",
        lambda *_args, **_kwargs: (None, {"archiveName": "BodyLanguage.zip"}),
    )
    notices = analyze_vortex_profile_source(state, SimpleNamespace(root=tmp_path), "skyrimse", "profile-one")

    assert _severity(notices, "vortex_archive_file_missing") == "info"
    assert all(item["severity"] != "error" for item in notices)
    assert any("BodyLanguage.zip" in item["details"] for item in notices)


def test_vortex_missing_download_row_is_visible_but_non_blocking(tmp_path: Path) -> None:
    state = {
        "persistent": {
            "mods": {"skyrimse": {
                "mod-one": {
                    "archiveId": "missing-row",
                    "attributes": {"modName": "Missing Download", "fileName": "missing.7z"},
                },
            }},
            "downloads": {"files": {}},
            "profiles": {"profile-one": {
                "id": "profile-one", "gameId": "skyrimse",
                "modState": {"mod-one": True},
            }},
        },
    }
    notices = analyze_vortex_profile_source(state, SimpleNamespace(root=tmp_path), "skyrimse", "profile-one")
    assert _severity(notices, "vortex_download_row_missing") == "info"


def test_mo2_missing_archive_and_optional_meta_are_information(tmp_path: Path) -> None:
    profile = tmp_path / "Profiles" / "Default"
    mod = tmp_path / "Mods" / "Example Mod"
    downloads = tmp_path / "Downloads"
    profile.mkdir(parents=True)
    mod.mkdir(parents=True)
    downloads.mkdir(parents=True)
    (profile / "modlist.txt").write_text("+Example Mod\n", encoding="utf-8")
    (mod / "meta.ini").write_text("[General]\ninstallationFile=Example-Mod-1.0.zip\n", encoding="utf-8")
    notices = analyze_mo2_profile_source({
        "profiles": [{"name": "Default", "path": str(profile)}],
        "modsDir": str(tmp_path / "Mods"),
        "downloadsDir": str(downloads),
    }, "Default")
    assert _severity(notices, "mo2_original_archives_missing") == "info"
    assert all(item["severity"] != "error" for item in notices)


def test_collection_package_explains_original_archives_are_not_embedded(tmp_path: Path) -> None:
    package = tmp_path / "Test.mvtb"
    manifest = {
        "mods": [
            {"name": "BodyLanguage", "archive": {"fileName": "BodyLanguage.zip"},
             "identifiers": {"nexusModId": 123}},
            {"name": "Example", "archive": {}, "identifiers": {}},
        ],
        "profiles": [],
    }
    notices = analyze_collection_import_package(manifest, False, package, None, False)
    assert _severity(notices, "package_original_archives_not_embedded") == "info"
    assert _severity(notices, "package_archive_reference_missing") == "info"
    assert _severity(notices, "package_nexus_identifiers_missing") == "info"
    assert _severity(notices, "package_profile_membership_missing") == "info"
    assert _severity(notices, "package_mod_files_sidecar_not_selected") == "info"


def test_collection_missing_selected_mod_sidecar_is_a_warning(tmp_path: Path) -> None:
    package = tmp_path / "Test.mvtb"
    manifest = {"mods": [{"archive": {"fileName": "file.zip"}}], "profiles": [{"name": "Default"}]}
    notices = analyze_collection_import_package(manifest, False, package, None, True)
    assert _severity(notices, "package_mod_files_sidecar_missing") == "warning"


def test_collection_package_preview_reads_only_manifest_entry(tmp_path: Path) -> None:
    package = tmp_path / "Test.mvtb"
    manifest = {"mods": [{"name": "Example"}], "profiles": [{"name": "Default"}]}
    with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("payload/example.bin", b"payload data")
    loaded, native_json = read_collection_manifest_preview(package)
    assert loaded == manifest
    assert native_json is False


def test_queued_placeholders_are_information_and_invalid_rows_are_warnings(tmp_path: Path) -> None:
    summary = tmp_path / "summary.log"
    summary.write_text(
        "2026-12-14T19:45:12+0100 WARNING [mvtb.run] [part=bridge] Created a queued Vortex download placeholder without an archive file\n"
        "2026-12-14T19:46:17+0100 WARNING [mvtb.run] [part=bridge] Existing Vortex download rows found incomplete/invalid and handled: 1\n",
        encoding="utf-8",
    )
    notices = build_transfer_result_notices({
        "archiveDownloadRowsQueued": 2,
        "archiveDownloadRowsInvalid": 1,
    }, tmp_path)
    assert _severity(notices, "archiveDownloadRowsQueued") == "info"
    assert _severity(notices, "archiveDownloadRowsInvalid") == "warning"
    assert sum(1 for item in notices if item["code"] == "archiveDownloadRowsInvalid") == 1
    assert not any(item["severity"] == "error" for item in notices)


def test_notice_normalization_deduplicates_and_keeps_strongest_severity() -> None:
    notices = normalize_import_notices([
        {"severity": "info", "title": "Missing archive", "details": "file.zip", "code": "archive"},
        {"severity": "warning", "title": "Missing archive", "details": "file.zip", "code": "archive"},
    ])
    assert len(notices) == 1
    assert notices[0]["severity"] == "warning"


def test_native_vortex_collection_zip_is_previewed_as_native_json(tmp_path: Path) -> None:
    package = tmp_path / "Native.zip"
    native = {
        "info": {"name": "Native Test", "domainName": "skyrimse"},
        "mods": [{"name": "Example", "source": {"type": "nexus", "modId": 12, "fileId": 34}}],
    }
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("nested/collection.json", json.dumps(native))
    manifest, native_json = read_collection_manifest_preview(package)
    notices = analyze_collection_import_package(manifest, native_json, package, None, False)
    assert native_json is True
    assert manifest["info"]["domainName"] == "skyrimse"
    assert _severity(notices, "native_collection_metadata_only") == "info"
    assert _severity(notices, "package_profile_membership_missing") is None
    assert _severity(notices, "package_archive_reference_missing") is None
    assert _severity(notices, "package_nexus_identifiers_missing") is None


def test_standalone_profile_manifest_json_is_not_mislabeled_as_native_collection(tmp_path: Path) -> None:
    source = tmp_path / "Profile.json"
    manifest = {"schemaVersion": 1, "mods": [], "profiles": []}
    source.write_text(json.dumps(manifest), encoding="utf-8")
    loaded, native_json = read_collection_manifest_preview(source)
    assert loaded == manifest
    assert native_json is False


def test_import_notice_text_is_translated_in_english_and_german() -> None:
    import json

    root = Path(__file__).resolve().parents[1]
    required = {
        "import_notice_title", "import_notice_counts", "import_notice_info_label",
        "import_notice_warning_label", "import_notice_error_label", "import_notice_loading",
        "import_notice_transfer_empty", "import_notice_collection_empty",
        "import_notice_archive_missing_title", "import_notice_archive_missing_detail",
        "import_notice_operation_failed_title", "import_notice_queued_placeholders_title_detail",
    }
    for language in ("en", "de"):
        data = json.loads((root / "languages" / f"{language}.json").read_text(encoding="utf-8"))
        translations = data["translations"]
        assert required <= translations.keys()
        assert all("{" not in translations[key] or "}" in translations[key] for key in required)


def test_native_collection_json_preview_accepts_bom_and_leading_whitespace(tmp_path: Path) -> None:
    source = tmp_path / "collection.json"
    native = {"info": {"name": "Collection", "domainName": "skyrimse"}, "mods": []}
    source.write_text("\ufeff  \n" + json.dumps(native), encoding="utf-8")
    loaded, native_json = read_collection_manifest_preview(source)
    assert loaded == native
    assert native_json is True


def test_invalid_native_collection_required_fields_are_errors(tmp_path: Path) -> None:
    package = tmp_path / "Broken.json"
    native = {"info": {"name": "Incomplete"}, "mods": []}
    notices = analyze_collection_import_package(native, True, package, None, False)
    assert _severity(notices, "native_collection_game_missing") == "error"
    assert _severity(notices, "native_collection_mods_missing") == "error"


def test_duplicate_log_and_summary_notices_are_deduplicated() -> None:
    notices = normalize_import_notices([
        {"severity": "warning", "title": "Problem", "details": "Same detail", "code": "warnings"},
        {"severity": "warning", "title": "Problem", "details": "Same detail", "code": "summary_warning"},
    ])
    assert len(notices) == 1
