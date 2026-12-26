from __future__ import annotations

import logging

from mo2_vortex_bridge.mod_matching import ModMatchingContext
from mo2_vortex_bridge.selection import DEFAULT_SELECTION, apply_export_selection, normalize_selection
from mo2_vortex_bridge.vortex_files import (
    build_vortex_archive_hash_inventory, build_vortex_archive_size_inventory,
)
from mo2_vortex_bridge.wabbajack import xxhash64_base64, xxhash64_file_base64


LOGGER = logging.getLogger("test.archive-file-hash-matching")
LOGGER.addHandler(logging.NullHandler())


def test_streamed_archive_hash_matches_wabbajack_bytes_hash(tmp_path):
    payload = (bytes(range(256)) * 5000) + b"end"
    archive = tmp_path / "large-archive.zip"
    archive.write_bytes(payload)

    expected = xxhash64_base64(payload)
    assert xxhash64_file_base64(archive) == expected
    assert xxhash64_file_base64(archive, chunk_size=137) == expected


def test_archive_hash_is_an_exact_mod_matching_identity():
    expected_hash = xxhash64_base64(b"archive-content-A")
    different_hash = xxhash64_base64(b"archive-content-B")
    context = ModMatchingContext([["archive_hash"]], LOGGER, game_id="skyrimse")
    context.add_target('same-archive', {'kind': 'target'}, name_aliases=['Different target name'], archive_hash=expected_hash, game_id='skyrimse', archive_file_metadata={'fileName': None, 'format': None, 'sizeBytes': None})
    context.add_target('different-archive', {'kind': 'wrong'}, name_aliases=['Another name'], archive_hash=different_hash, game_id='skyrimse', archive_file_metadata={'fileName': None, 'format': None, 'sizeBytes': None})
    source = {
        "id": "source-mod", "name": "Source name",
        "archive": {"fileName": "renamed-source.zip", "hash": expected_hash},
        "identifiers": {"other": {"gameId": "skyrimse"}},
    }

    matches = context.find_candidates_across_rows(source)

    assert [key for key, _payload in matches] == ["same-archive"]
    diagnostic = context.last_source_matching_fields["archive_hash"]
    assert diagnostic["format"] == "xxHash64 / Base64"
    assert diagnostic["usedForMatching"] is True


def test_vortex_target_hash_inventory_includes_installed_and_unlinked_downloads(tmp_path):
    downloads_root = tmp_path / "Vortex Downloads"
    downloads_root.mkdir()
    linked_archive = downloads_root / "linked.zip"
    unlinked_archive = downloads_root / "unlinked.7z"
    linked_payload = b"linked archive payload"
    unlinked_payload = b"unlinked archive payload"
    linked_archive.write_bytes(linked_payload)
    unlinked_archive.write_bytes(unlinked_payload)
    state = {"settings": {"downloads": {"path": str(downloads_root)}}}
    mods = {
        "installed-mod-key": {"archiveId": "download-linked", "attributes": {}},
    }
    downloads = {
        "download-linked": {
            "localPath": linked_archive.name,
            "installed": {"modId": "installed-mod-key"},
        },
        "download-unlinked": {"localPath": unlinked_archive.name, "installed": {}},
    }

    inventory = build_vortex_archive_hash_inventory(
        state, mods, downloads, "skyrimse", tmp_path / "Vortex Data", LOGGER,
    )

    assert inventory == {
        "installed-mod-key": xxhash64_base64(linked_payload),
        "mvtb-download:download-unlinked": xxhash64_base64(unlinked_payload),
    }


def test_archive_hash_is_opt_in_but_archive_size_calculation_is_enabled_by_default():
    assert DEFAULT_SELECTION["calculate_archive_file_hash"] is False
    assert normalize_selection(None)["calculate_archive_file_hash"] is False
    assert normalize_selection({"calculate_archive_file_hash": "off"})["calculate_archive_file_hash"] is False
    assert DEFAULT_SELECTION["calculate_archive_file_size"] is True
    assert normalize_selection(None)["calculate_archive_file_size"] is True
    assert normalize_selection({"calculate_archive_file_size": "off"})["calculate_archive_file_size"] is False


def test_vortex_profile_export_calculates_archive_hash_when_enabled(tmp_path):
    from mo2_vortex_bridge.vortex_files import vortex_state_to_export

    downloads_root = tmp_path / "downloads"
    downloads_root.mkdir()
    archive_path = downloads_root / "profile-mod.zip"
    archive_payload = b"Vortex profile source archive" * 37
    archive_path.write_bytes(archive_payload)
    state = {
        "persistent": {
            "mods": {"skyrimse": {
                "mod-key": {"archiveId": "download-id", "attributes": {
                    "customFileName": "Profile Mod", "fileName": archive_path.name,
                }},
            }},
            "downloads": {"files": {
                "download-id": {"localPath": archive_path.name, "modInfo": {
                    "meta": {"fileName": archive_path.name},
                }},
            }},
            "profiles": {"profile-id": {
                "name": "Test Profile", "gameId": "skyrimse",
                "modState": {"mod-key": {"enabled": True}},
            }},
        },
        "settings": {
            "gameMode": {"current": "skyrimse"},
            "profiles": {"activeProfileId": "profile-id"},
            "downloads": {"path": str(downloads_root)},
        },
    }

    exported = vortex_state_to_export(
        state, LOGGER, "skyrimse", "profile-id", None,
        include_fomod=False, include_dependencies=False, include_mod_rules=False,
        calculate_archive_file_hash=True,
    )

    assert exported["mods"][0]["archiveHash"] == xxhash64_base64(archive_payload)
    assert exported["mods"][0]["archiveHashAlgorithm"] == "xxHash64"
    assert exported["mods"][0]["archiveSizeBytes"] == len(archive_payload)


def test_vortex_profile_export_omits_archive_size_when_size_calculation_is_disabled(tmp_path):
    from mo2_vortex_bridge.vortex_files import vortex_state_to_export

    downloads_root = tmp_path / "downloads"
    downloads_root.mkdir()
    archive_path = downloads_root / "profile-mod.zip"
    archive_path.write_bytes(b"Vortex archive size disabled")
    state = {
        "persistent": {
            "mods": {"skyrimse": {"mod-key": {"archiveId": "download-id", "attributes": {
                "customFileName": "Profile Mod", "fileName": archive_path.name,
            }}}},
            "downloads": {"files": {"download-id": {"localPath": archive_path.name, "modInfo": {
                "meta": {"fileName": archive_path.name},
            }}}},
            "profiles": {"profile-id": {"name": "Test Profile", "gameId": "skyrimse",
                "modState": {"mod-key": {"enabled": True}}}},
        },
        "settings": {"gameMode": {"current": "skyrimse"},
            "profiles": {"activeProfileId": "profile-id"},
            "downloads": {"path": str(downloads_root)}},
    }

    exported = vortex_state_to_export(
        state, LOGGER, "skyrimse", "profile-id", None,
        include_fomod=False, include_dependencies=False, include_mod_rules=False,
        calculate_archive_file_size=False,
    )

    assert exported["mods"][0]["archiveSizeBytes"] is None


def test_mo2_profile_export_calculates_archive_hash_only_when_enabled(tmp_path):
    import json
    import zipfile
    from mo2_vortex_bridge.companion import export_mo2

    mods_root = tmp_path / "mods"
    mod_folder = mods_root / "Profile Mod"
    profile_folder = tmp_path / "profiles" / "Test Profile"
    downloads_root = tmp_path / "downloads"
    mod_folder.mkdir(parents=True)
    profile_folder.mkdir(parents=True)
    downloads_root.mkdir()
    archive_payload = b"MO2 original source archive" * 29
    (downloads_root / "profile-mod.zip").write_bytes(archive_payload)
    (mod_folder / "meta.ini").write_text(
        "[General]\ninstallationFile=profile-mod.zip\nmodid=123\nversion=1.0\n",
        encoding="utf-8",
    )
    (profile_folder / "modlist.txt").write_text("+Profile Mod\n", encoding="utf-8")

    for enabled in (False, True):
        output = tmp_path / ("mo2-hash-on.mvtb" if enabled else "mo2-hash-off.mvtb")
        export_mo2(
            mods_root, profile_folder, "skyrimse", "Test Profile", downloads_root, output, LOGGER,
            selection={
                "dependencies": False, "fomod": False,
                "calculate_archive_file_hash": enabled,
            },
        )
        with zipfile.ZipFile(output, "r") as bundle:
            manifest = json.loads(bundle.read("manifest.json").decode("utf-8"))
        archive = manifest["interchangeSchema"]["mods"][0]["archive"]
        if enabled:
            assert archive["hash"] == xxhash64_base64(archive_payload)
            assert archive["hashAlgorithm"] == "xxHash64"
        else:
            assert "hash" not in archive


def test_mo2_profile_export_saves_exact_archive_size_only_when_selected(tmp_path):
    import json
    import zipfile
    from mo2_vortex_bridge.companion import export_mo2

    mods_root = tmp_path / "mods"
    mod_folder = mods_root / "Profile Mod"
    profile_folder = tmp_path / "profiles" / "Test Profile"
    downloads_root = tmp_path / "downloads"
    mod_folder.mkdir(parents=True)
    profile_folder.mkdir(parents=True)
    downloads_root.mkdir()
    payload = b"MO2 original source archive with an exact byte length" * 13
    (downloads_root / "profile-mod.zip").write_bytes(payload)
    (mod_folder / "meta.ini").write_text(
        "[General]\ninstallationFile=profile-mod.zip\nmodid=123\nversion=1.0\n", encoding="utf-8",
    )
    (profile_folder / "modlist.txt").write_text("+Profile Mod\n", encoding="utf-8")

    for enabled in (False, True):
        output = tmp_path / ("mo2-size-on.mvtb" if enabled else "mo2-size-off.mvtb")
        export_mo2(
            mods_root, profile_folder, "skyrimse", "Test Profile", downloads_root, output, LOGGER,
            selection={
                "dependencies": False, "fomod": False,
                "calculate_archive_file_size": enabled,
            },
        )
        with zipfile.ZipFile(output, "r") as bundle:
            manifest = json.loads(bundle.read("manifest.json").decode("utf-8"))
        archive = manifest["interchangeSchema"]["mods"][0]["archive"]
        if enabled:
            assert archive["sizeBytes"] == len(payload)
        else:
            assert "sizeBytes" not in archive


def test_archive_hash_metadata_is_removed_when_archive_metadata_is_unchecked():
    from mo2_vortex_bridge.selection import apply_export_selection

    archive_hash = xxhash64_base64(b"archive whose metadata is excluded")
    source_export = {
        "format": "mvtb-vortex-export",
        "mods": [{
            "id": "source-mod",
            "name": "Source Mod",
            "archiveName": "source-mod.zip",
            "archiveHash": archive_hash,
            "archiveHashAlgorithm": "xxHash64",
            "vortexAttributes": {
                "fileName": "source-mod.zip",
                "archiveHash": archive_hash,
                "archiveHashAlgorithm": "xxHash64",
            },
            "vortexDownloadMetadata": {
                "localPath": "source-mod.zip",
                "modInfo": {"meta": {"archiveHash": archive_hash}},
            },
            "extensions": {"vortex": {
                "archiveHash": archive_hash,
                "archiveHashAlgorithm": "xxHash64",
                "modAttributes": {"archiveHash": archive_hash},
                "downloadMetadata": {
                    "localPath": "source-mod.zip",
                    "modInfo": {"meta": {"archiveHash": archive_hash}},
                },
            }},
        }],
    }

    filtered = apply_export_selection(
        source_export, {"archive": False}, LOGGER, preserve_matching_identity=True,
    )
    mod = filtered["mods"][0]
    assert mod.get("archiveHash") is None
    assert mod.get("archiveHashAlgorithm") is None
    assert "archiveHash" not in mod["vortexAttributes"]
    assert "archiveHashAlgorithm" not in mod["vortexAttributes"]
    assert mod["vortexDownloadMetadata"] == {}
    vortex = mod["extensions"]["vortex"]
    assert "archiveHash" not in vortex
    assert "archiveHashAlgorithm" not in vortex
    assert "archiveHash" not in vortex["modAttributes"]
    assert vortex["downloadMetadata"] == {}
    assert "archive_hash" not in mod["_mvtbMatchingIdentity"]


def test_vortex_target_size_inventory_includes_installed_and_unlinked_downloads(tmp_path):
    downloads_root = tmp_path / "Vortex Downloads"
    downloads_root.mkdir()
    linked_archive = downloads_root / "linked.zip"
    unlinked_archive = downloads_root / "unlinked.7z"
    linked_payload = b"linked archive payload"
    unlinked_payload = b"unlinked archive payload"
    linked_archive.write_bytes(linked_payload)
    unlinked_archive.write_bytes(unlinked_payload)
    state = {"settings": {"downloads": {"path": str(downloads_root)}}}
    mods = {"installed-mod-key": {"archiveId": "download-linked", "attributes": {}}}
    downloads = {
        "download-linked": {"localPath": linked_archive.name, "installed": {"modId": "installed-mod-key"}},
        "download-unlinked": {"localPath": unlinked_archive.name, "installed": {}},
    }

    inventory = build_vortex_archive_size_inventory(
        state, mods, downloads, "skyrimse", tmp_path / "Vortex Data", LOGGER,
    )

    assert inventory == {
        "installed-mod-key": len(linked_payload),
        "mvtb-download:download-unlinked": len(unlinked_payload),
    }


def test_mo2_archive_size_matching_finds_unique_nested_archive_and_rejects_duplicate_names(tmp_path):
    from mo2_vortex_bridge.transfer import _matching_archive_size_for_mo2
    from mo2_vortex_bridge.mod_matching import ModMatchingContext

    root = tmp_path / "downloads"
    nested = root / "Nexus" / "mod" / "archive.zip"
    nested.parent.mkdir(parents=True)
    nested.write_bytes(b"nested archive content")
    context = ModMatchingContext([["archive_filename", "archive_file_size"]], LOGGER)
    assert _matching_archive_size_for_mo2("archive.zip", root, context=context) == len(b"nested archive content")

    duplicate = root / "Another" / "archive.zip"
    duplicate.parent.mkdir(parents=True)
    duplicate.write_bytes(b"another archive")
    duplicate_context = ModMatchingContext([["archive_filename", "archive_file_size"]], LOGGER)
    assert _matching_archive_size_for_mo2("archive.zip", root, context=duplicate_context) is None


def test_profile_transfer_source_matching_uses_canonical_archive_hash_only():
    expected_hash = xxhash64_base64(b"wabbajack archive source")
    context = ModMatchingContext([["archive_hash"]], LOGGER, game_id="skyrimse")
    canonical = {"id": "canonical", "name": "WJ source",
                 "archive": {"fileName": "source.7z", "hash": expected_hash}}
    identifier_alias = {"id": "old-id", "name": "Old identifier",
                        "archive": {"fileName": "old-id.7z"},
                        "identifiers": {"other": {"wabbajackArchiveHash": expected_hash}}}
    extension_alias = {"id": "old-ext", "name": "Old extension",
                       "archive": {"fileName": "old-ext.7z"},
                       "extensions": {"wabbajack": {"archiveHash": expected_hash}}}

    assert context._source_matching_values(canonical)["archive_hash"] == expected_hash
    assert "archive_hash" not in context._source_matching_values(identifier_alias)
    assert "archive_hash" not in context._source_matching_values(extension_alias)


def test_wabbajack_hash_is_imported_as_canonical_vortex_manifest_target_matching_id():
    expected_hash = xxhash64_base64(b"wabbajack archive target")
    context = ModMatchingContext([["archive_hash"]], LOGGER, game_id="skyrimse")
    context.add_vortex_manifest_targets({
        "wj-target": {
            "id": "wj-target", "name": "Wabbajack Target",
            "archive": {"fileName": "wj-target.7z", "hash": expected_hash},
        },
    })

    source = {"id": "source", "name": "Source", "archive": {"hash": expected_hash}}
    matches = context.find_candidates_across_rows(source)

    assert [key for key, _payload in matches] == ["wj-target"]


def test_native_rule_descriptor_reads_only_canonical_archive_hash():
    expected = xxhash64_base64(b"wabbajack descriptor archive")
    context = ModMatchingContext([["archive_hash"]], LOGGER)
    descriptor, state = context.rule_descriptor({
        "rule": {"reference": {"mvtbTargetDescriptor": {
            "name": "Example Mod", "archive": {"fileName": "example.7z", "hash": expected},
        }}}
    })
    assert state == "rule_fields_extracted"
    assert descriptor["archive"]["hash"] == expected


def test_mo2_nested_download_resolves_one_shared_file_for_archive_hash_and_size(tmp_path):
    from mo2_vortex_bridge.transfer import (
        _matching_archive_hash_for_mo2, _matching_archive_size_for_mo2,
    )

    downloads = tmp_path / "downloads"
    nested = downloads / "Nexus" / "mod-id"
    nested.mkdir(parents=True)
    payload = b"nested MO2 download archive" * 23
    archive = nested / "same-name.7z"
    archive.write_bytes(payload)
    context = ModMatchingContext([["archive_hash"]], LOGGER)

    assert _matching_archive_size_for_mo2("same-name.7z", downloads, context=context) == len(payload)
    assert _matching_archive_hash_for_mo2("same-name.7z", downloads, context=context) == xxhash64_base64(payload)
    assert context._mvtb_archive_path_index["same-name.7z"] == [archive]


def test_mo2_nested_download_hash_and_size_reject_ambiguous_duplicate_basenames(tmp_path):
    from mo2_vortex_bridge.transfer import (
        _matching_archive_hash_for_mo2, _matching_archive_size_for_mo2,
    )

    downloads = tmp_path / "downloads"
    first = downloads / "Nexus" / "first" / "same-name.7z"
    second = downloads / "Nexus" / "second" / "same-name.7z"
    first.parent.mkdir(parents=True)
    second.parent.mkdir(parents=True)
    first.write_bytes(b"first archive")
    second.write_bytes(b"second archive")
    context = ModMatchingContext([["archive_hash"]], LOGGER)

    assert _matching_archive_size_for_mo2("same-name.7z", downloads, context=context) is None
    assert _matching_archive_hash_for_mo2("same-name.7z", downloads, context=context) is None


def test_archive_size_and_hash_follow_their_own_mod_metadata_checkboxes():
    import logging
    from mo2_vortex_bridge.selection import apply_manifest_selection

    source_hash = xxhash64_base64(b"archive child-checkbox gate")
    manifest = {
        "mods": [{
            "id": "mod-a", "name": "Archive Gate Test",
            "archive": {"fileName": "mod-a.zip", "sizeBytes": 1234,
                        "hash": source_hash, "hashAlgorithm": "xxHash64",
                        "hashEncoding": "base64", "sha256": "a" * 64},
            "extensions": {"transferBridge": {"matchingIdentity": {
                "archive_filename": "mod-a.zip", "archive_file_size": 1234,
                "archive_hash": source_hash,
            }}},
        }],
        "profiles": [{"id": "profile-a", "name": "Profile A",
                      "mods": [{"modRef": "mod-a", "enabled": True}]}],
    }

    hash_off = apply_manifest_selection(
        manifest, {"archive": True, "calculate_archive_file_hash": False,
                   "calculate_archive_file_size": True}, logging.getLogger("test.archive-gates"),
        preserve_matching_identity=True,
    )
    archive = hash_off["mods"][0]["archive"]
    assert archive["sizeBytes"] == 1234
    assert archive["hash"] == source_hash
    assert archive["hashAlgorithm"] == "xxHash64"
    identity = hash_off["mods"][0]["extensions"]["transferBridge"]["matchingIdentity"]
    assert identity == {"archive_filename": "mod-a.zip", "archive_hash": source_hash,
                        "archive_file_size": 1234}

    size_off = apply_manifest_selection(
        manifest, {"archive": True, "calculate_archive_file_hash": True,
                   "calculate_archive_file_size": False}, logging.getLogger("test.archive-gates"),
        preserve_matching_identity=True,
    )
    archive = size_off["mods"][0]["archive"]
    assert "sizeBytes" not in archive
    assert archive["hash"] == source_hash
    identity = size_off["mods"][0]["extensions"]["transferBridge"]["matchingIdentity"]
    assert identity["archive_hash"] == source_hash
    assert "archive_file_size" not in identity

    parent_off = apply_manifest_selection(
        manifest, {"archive": False, "calculate_archive_file_hash": True,
                   "calculate_archive_file_size": True}, logging.getLogger("test.archive-gates"),
        preserve_matching_identity=True,
    )
    assert parent_off["mods"][0]["archive"] is None
    identity = parent_off["mods"][0]["extensions"]["transferBridge"]["matchingIdentity"]
    assert not {"archive_hash", "archive_file_size", "archive_filename"} & set(identity)


def test_profile_transfer_hash_and_size_matching_obey_their_mod_metadata_child_switches():
    from mo2_vortex_bridge.selection import _matching_selection_snapshot

    context = ModMatchingContext([["archive_hash"]], LOGGER, game_id="skyrimse")
    source_hash = xxhash64_base64(b"checkbox-controlled archive hash")
    record = {
        "name": "Archive source",
        "archive": {"fileName": "archive.zip", "hash": source_hash, "sizeBytes": 1234},
        "extensions": {"transferBridge": {
            "matchingIdentity": {"archive_hash": source_hash, "archive_file_size": 1234},
            "matchingSelection": _matching_selection_snapshot({
                "archive": True, "calculate_archive_file_hash": False,
                "calculate_archive_file_size": True,
            }),
        }},
    }
    values = context._source_matching_values(record)
    # A previously stored hash remains usable; the Calculate checkbox only
    # controls whether a new archive hash pass is requested.
    assert values["archive_hash"] == source_hash
    assert values["archive_file_size"] == 1234

    record["extensions"]["transferBridge"]["matchingSelection"] = _matching_selection_snapshot({
        "archive": True, "calculate_archive_file_hash": True,
        "calculate_archive_file_size": False,
    })
    values = context._source_matching_values(record)
    assert values["archive_hash"] == source_hash
    assert "archive_file_size" not in values


def test_recursive_archive_hash_filter_does_not_remove_unrelated_generic_hashes():
    from mo2_vortex_bridge.selection import filter_vortex_metadata_payload

    attributes = {"archiveHash": "archive-hash", "hash": "unrelated-hash", "hashAlgorithm": "sha256"}
    downloads = {"modInfo": {"meta": {"archiveHash": "archive-hash", "hash": "unrelated-hash"}}}
    filtered_attributes, filtered_downloads = filter_vortex_metadata_payload(
        attributes, downloads, {"archive": True, "calculate_archive_file_hash": False},
    )
    assert filtered_attributes["archiveHash"] == "archive-hash"
    assert filtered_attributes["hash"] == "unrelated-hash"
    assert filtered_downloads["modInfo"]["meta"]["archiveHash"] == "archive-hash"
    assert filtered_downloads["modInfo"]["meta"]["hash"] == "unrelated-hash"
