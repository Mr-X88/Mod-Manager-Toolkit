from __future__ import annotations

import gzip
import json
import logging
import zipfile
from pathlib import Path

import pytest

from mo2_vortex_bridge.bundle import inspect_bundle, read_bundle_contents
from mo2_vortex_bridge.collection_transfer import (
    CollectionTransferError,
    _wabbajack_hash_is_valid,
    export_wabbajack_modlist_as_collection_bundle,
    inspect_wabbajack_profile_snapshots,
)
from mo2_vortex_bridge.wabbajack import xxhash64_base64

LOGGER = logging.getLogger("test.wabbajack.sample-replay")
LOGGER.addHandler(logging.NullHandler())
FIXTURE = Path(__file__).parent / "fixtures" / "wabbajack" / "dragonborns_fate_v0147_replay.json.gz"
ARCHIVE_DIRECTIVE_TYPES = {"fromarchive", "patchedfromarchive", "transformedtexture"}


def _load_fixture() -> dict:
    with gzip.open(FIXTURE, "rt", encoding="utf-8") as handle:
        return json.load(handle)


def _build_reconstructed_wabbajack(fixture: dict, output_path: Path) -> dict:
    """Rebuild a replayable ModList ZIP from a transformed MMT export.

    This is deliberately not labelled as an original Wabbajack archive. The
    legacy sample preserves archive-level install directives and six profile
    text payloads, but not the original ModList ZIP/container or raw meta.ini
    InlineFile payloads. Invalid path-only records from the legacy global
    directive projection are retained in the fixture audit, not guessed here.
    """
    metadata = fixture["metadata"]
    document = dict(metadata.get("sourceFields") or {})
    document.update({
        "Name": metadata["name"],
        "Author": metadata["author"],
        "Description": metadata["description"],
        "GameType": metadata["gameType"],
        "Version": metadata["version"],
        "WabbajackVersion": metadata["wabbajackVersion"],
        "Readme": metadata.get("readme") or "",
        "Website": metadata.get("website") or "",
        "Community": metadata.get("community") or "",
        "IsNSFW": bool(metadata.get("isNsfw", False)),
        "OtherGames": metadata.get("otherGames") or [],
        "Image": metadata.get("image") or "",
    })

    archive_rows = []
    for archive in fixture["archives"]:
        archive_rows.append({
            "Name": archive.get("originalArchiveName") or archive.get("fileName"),
            "Hash": archive.get("archiveHash"),
            "Size": archive.get("sizeBytes"),
            "Meta": archive.get("rawMeta") or "",
            "State": archive.get("downloadState") or {},
        })
    document["Archives"] = archive_rows

    inline_payloads: dict[str, bytes] = {}
    profile_inline_directives: list[dict] = []
    for profile in fixture["profiles"]:
        inline_files = profile.get("inlineFiles") or {}
        for file_name, text_field in (
            ("plugins.txt", "pluginsTxt"),
            ("loadorder.txt", "loadorderTxt"),
            ("modlist.txt", "modlistTxt"),
        ):
            record = inline_files.get(file_name)
            if not isinstance(record, dict):
                continue
            payload = (profile.get(text_field) or "").encode("utf-8")
            assert len(payload) == record["sizeBytes"]
            assert xxhash64_base64(payload) == record["wabbajackHash"]
            source_id = record["sourceDataId"]
            assert source_id not in inline_payloads
            inline_payloads[source_id] = payload
            profile_inline_directives.append({
                "$type": "InlineFile",
                "Hash": record["wabbajackHash"],
                "Size": record["sizeBytes"],
                "SourceDataID": source_id,
                "To": str(record["target"]).replace("/", "\\"),
            })

    archive_directives = [
        directive
        for archive in fixture["archives"]
        for directive in (archive.get("installDirectives") or [])
        if str(directive.get("$type") or "").split(",", 1)[0].casefold() in ARCHIVE_DIRECTIVE_TYPES
    ]
    non_archive_directives = fixture.get("nonArchiveDirectives") or []
    document["Directives"] = archive_directives + non_archive_directives + profile_inline_directives

    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("modlist", json.dumps(document, ensure_ascii=False).encode("utf-8"))
        for source_id, payload in inline_payloads.items():
            archive.writestr(source_id, payload)

    return {
        "archiveCount": len(archive_rows),
        "archiveDirectiveCount": len(archive_directives),
        "nonArchiveDirectiveCount": len(non_archive_directives),
        "profileInlineDirectiveCount": len(profile_inline_directives),
        "inlinePayloads": inline_payloads,
    }


def test_dragonborns_fate_legacy_sample_replays_current_wabbajack_exporter(tmp_path: Path) -> None:
    fixture = _load_fixture()
    info = fixture["fixtureInfo"]
    assert info["kind"] == "legacy-transformed-profile-data-not-original-wabbajack"
    assert fixture["summary"]["archiveCount"] == 122
    assert fixture["summary"]["modCount"] == 115
    assert fixture["summary"]["profileMemberCount"] == 114
    assert fixture["summary"]["gameFileArchiveCount"] == 7
    assert fixture["summary"]["profileMemberStats"] == {
        "active": 110, "deactivated": 4, "unknown": 0, "separators": 17, "withoutArchive": 2,
    }
    assert fixture["summary"]["verifiedModMetaIniCount"] == 131
    assert fixture["fomodPlus"]["entryCount"] == 0
    assert fixture["fomodPlus"]["available"] is False

    # The old top-level export has two malformed/path-only archive references.
    # A same-destination archive-level record is preserved separately and gives
    # the exact unique source; this test never resolves by mod name or path alone.
    invalid_legacy = fixture["legacyInvalidPathOnlyDirectives"]
    assert len(invalid_legacy) == 2
    assert all("Simple Dual Sheath" in str(item.get("To") or "") for item in invalid_legacy)
    assert all(
        isinstance(item.get("ArchiveHashPath"), list)
        and len(item["ArchiveHashPath"]) == 1
        and not _wabbajack_hash_is_valid(item["ArchiveHashPath"][0])
        for item in invalid_legacy
    )
    matching_nested = [
        (archive, directive)
        for archive in fixture["archives"]
        for directive in (archive.get("installDirectives") or [])
        if directive.get("To") in {item.get("To") for item in invalid_legacy}
    ]
    assert len(matching_nested) == 2
    for archive_row, directive in matching_nested:
        archive_hash = directive["ArchiveHashPath"][0]
        assert _wabbajack_hash_is_valid(archive_hash)
        assert archive_hash == archive_row["archiveHash"]
        assert archive_row["archiveIndex"] == 102

    replay_path = tmp_path / "dragonborns_fate_reconstructed_replay.wabbajack"
    replay_info = _build_reconstructed_wabbajack(fixture, replay_path)
    assert replay_info["archiveCount"] == 122
    assert replay_info["archiveDirectiveCount"] == 15230
    assert replay_info["nonArchiveDirectiveCount"] == 4
    assert replay_info["profileInlineDirectiveCount"] == 6
    assert len(replay_info["inlinePayloads"]) == 6

    snapshots = inspect_wabbajack_profile_snapshots(replay_path, LOGGER)
    assert [item["name"] for item in snapshots] == [
        "A Dragonborn's Fate", "A Dragonborn's Fate Extended",
    ]
    assert snapshots[0]["activeMods"] == 26
    assert snapshots[0]["disabledMods"] == 21
    assert snapshots[0]["pluginEntries"] == 4
    assert snapshots[0]["pluginOrderEntries"] == 14
    assert snapshots[1]["activeMods"] == 110
    assert snapshots[1]["disabledMods"] == 21
    assert snapshots[1]["pluginEntries"] == 40
    assert snapshots[1]["pluginOrderEntries"] == 50

    no_selection_output = tmp_path / "must_not_be_written.json"
    with pytest.raises(CollectionTransferError, match="multiple embedded"):
        export_wabbajack_modlist_as_collection_bundle(
            replay_path, no_selection_output, LOGGER,
        )
    assert not no_selection_output.exists()

    output_path = tmp_path / "dragonborns_fate_profile_data.json"
    stats = export_wabbajack_modlist_as_collection_bundle(
        replay_path,
        output_path,
        LOGGER,
        selected_profile_name="A Dragonborn's Fate Extended",
    )
    assert output_path.is_file()
    assert stats["archives"] == 122
    assert stats["mods"] == 114
    assert stats["archiveRecords"] == 115
    assert stats["profileMembers"] == 114
    assert stats["profileActiveMods"] == 110
    assert stats["profileDeactivatedMods"] == 4
    assert stats["archiveHashExact"] == 15230
    assert stats["archiveHashUnresolved"] == 0
    assert stats["directives"] == 15240
    assert stats["profiles"] == 2
    assert stats["selectedProfileSnapshot"] == "A Dragonborn's Fate Extended"
    assert stats["fomodPlusEntries"] == 0
    assert stats["fomodPlusAvailable"] is False

    inspection = inspect_bundle(output_path, LOGGER)
    assert inspection["schemaVersion"] == "2.0.0"
    assert inspection["modCount"] == 229
    assert inspection["profileCount"] == 1
    manifest, _files = read_bundle_contents(output_path)
    assert len(manifest["mods"]) == 229
    assert len(manifest["profiles"]) == 1
    archive_records = [item for item in manifest["mods"] if item["id"].startswith("wabbajack-archive-")]
    profile_member_records = [item for item in manifest["mods"] if item["id"].startswith("wabbajack-profile-member-")]
    assert len(archive_records) == 115
    assert len(profile_member_records) == 114
    profile_member_by_id = {item["id"]: item for item in profile_member_records}
    archive_ref_distribution = {}
    for item in profile_member_records:
        refs = item.get("identifiers", {}).get("other", {}).get("wabbajackArchiveRefs") or []
        archive_ref_distribution[len(refs)] = archive_ref_distribution.get(len(refs), 0) + 1
    assert archive_ref_distribution == {0: 2, 1: 102, 2: 7, 3: 2, 4: 1}

    profile = manifest["profiles"][0]
    assert profile["name"] == "A Dragonborn's Fate Extended"
    assert len(profile["mods"]) == 114
    assert len(profile["pluginOrder"]) == 50
    assert sum(1 for item in profile["mods"] if item.get("enabled") is True) == 110
    assert sum(1 for item in profile["mods"] if item.get("enabled") is False) == 4
    assert all(item.get("modRef") in profile_member_by_id for item in profile["mods"])
    assert len(profile["extensions"]["wabbajack"]["sourceProfile"]["plugins"]) == 40

    wabbajack = manifest["extensions"]["wabbajack"]
    assert wabbajack["selectedProfileSnapshotName"] == "A Dragonborn's Fate Extended"
    assert len(wabbajack["profiles"]) == 2
    assert wabbajack["archiveHashResolution"]["exact"] == 15230
    assert wabbajack["archiveHashResolution"]["unresolved"] == 0
    assert wabbajack["profileMemberStats"] == fixture["summary"]["profileMemberStats"]

    mod_by_id = {item["id"]: item for item in manifest["mods"]}
    simple_dual_sheath_archive = mod_by_id["wabbajack-archive-0102"]
    assert simple_dual_sheath_archive["archive"]["hash"] == "/9Ovm8fRbzQ="
    simple_dual_sheath_member = next(
        item for item in profile_member_records
        if item.get("name") == "Simple Dual Sheath"
    )
    assert simple_dual_sheath_member["identifiers"]["other"]["wabbajackArchiveRefs"] == [
        "wabbajack-archive-0102",
    ]
    simple_dual_sheath_member_id = simple_dual_sheath_member["id"]
    assert any(item.get("modRef") == simple_dual_sheath_member_id for item in profile["mods"])
    cleaned_esms = next(item for item in profile_member_records if item.get("name") == "Cleaned ESMs")
    assert cleaned_esms["identifiers"]["other"]["wabbajackArchiveRefs"] == []
    assert cleaned_esms["identifiers"]["other"]["wabbajackArchiveIndexes"] == [60, 64, 70, 75, 79, 86, 98]
    archive_by_index = {item["archiveIndex"]: item for item in wabbajack["archives"]}
    assert all(archive_by_index[index]["isGameFile"] for index in cleaned_esms["identifiers"]["other"]["wabbajackArchiveIndexes"])

    # No FOMOD Plus selections in the supplied export is not proof that the
    # original installation had no FOMOD installer; raw meta.ini payloads are
    # absent from this replay fixture, so this path remains explicitly untested.
    assert wabbajack["fomodPlus"]["entries"] == []
    assert wabbajack["analysisOnly"] is True
    assert wabbajack["modArchivesDownloaded"] is False

    # The other snapshot is selectable too. Separator rows are preserved as
    # ordering metadata, not imported as real profile mod members.
    alternate_output = tmp_path / "dragonborns_fate_base_profile_data.json"
    alternate_stats = export_wabbajack_modlist_as_collection_bundle(
        replay_path,
        alternate_output,
        LOGGER,
        selected_profile_name="A Dragonborn's Fate",
    )
    assert alternate_stats["selectedProfileSnapshot"] == "A Dragonborn's Fate"
    assert alternate_stats["profileMembers"] == 30
    assert alternate_stats["profileActiveMods"] == 26
    assert alternate_stats["profileDeactivatedMods"] == 4
    alternate_manifest, _alternate_files = read_bundle_contents(alternate_output)
    alternate_profile = alternate_manifest["profiles"][0]
    assert alternate_profile["name"] == "A Dragonborn's Fate"
    assert len(alternate_profile["mods"]) == 30
    assert len(alternate_profile["pluginOrder"]) == 14
    assert alternate_profile["extensions"]["wabbajack"]["profileMemberStats"]["separators"] == 17
