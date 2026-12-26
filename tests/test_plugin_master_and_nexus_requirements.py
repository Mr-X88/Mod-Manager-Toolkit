# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import re
import json
import logging
import os
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge import APP_VERSION
from mo2_vortex_bridge.nexus_mod_requirements import fetch_nexus_mod_page_requirements
from mo2_vortex_bridge.plugin_dependencies import (
    annotate_plugin_master_targets,
    parse_tes4_plugin_masters,
    scan_mod_plugin_masters,
)
from mo2_vortex_bridge.vortex_files import (
    VortexStateFile, vortex_state_to_export, _dependencies,
    _vortex_rule_dependencies, _safe_rules, _vortex_dependency_field_records,
)
from mo2_vortex_bridge.selection import apply_manifest_selection
from mo2_vortex_bridge.companion import (
    EXPORT_FORMAT, apply_to_mo2, export_mo2, _manifest_base,
    _read_manifest_and_members, vortex_export_to_manifest,
    _parse_installed_files_section, _match_nexus_file_id_from_page_archive,
    _convert_dependency, _vortex_rule_dependency_summaries,
)
from mo2_vortex_bridge.bundle import create_bundle, read_bundle_contents
from mo2_vortex_bridge.collection_transfer import (
    attach_collection_mod_files_archive, collection_mod_archive_for_bundle,
)
from mo2_vortex_bridge.vortex_direct import (
    _mod_attributes, _parse_mo2_enabled_plugin_names, _profile_member_mod_state_keys,
    _apply_resolved_requirement_edges,
)

LOGGER = logging.getLogger("test.plugin-master-nexus")
LOGGER.addHandler(logging.NullHandler())


class _FakeResponse:
    """Minimal context-managed JSON HTTP response for GraphQL tests."""

    def __init__(self, payload):
        self._payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size=-1):
        return self._payload if size is None or size < 0 else self._payload[:size]



def _subrecord(signature: bytes, payload: bytes) -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


def _write_tes4(path: Path, masters: list[str], *, compressed: bool = False,
                extended: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _subrecord(b"HEDR", b"\x00" * 12)
    for master in masters:
        value = master.encode("utf-8") + b"\x00"
        if extended and len(value) > 0xFFFF:
            payload += b"XXXX" + struct.pack("<H", 4) + struct.pack("<I", len(value))
            payload += b"MAST" + struct.pack("<H", 0) + value
        else:
            payload += _subrecord(b"MAST", value)
            payload += _subrecord(b"DATA", b"\x00" * 8)
    flags = 0
    if compressed:
        flags |= 0x00040000
        payload = struct.pack("<I", len(payload)) + zlib.compress(payload)
    record_header = b"TES4" + struct.pack("<I", len(payload)) + struct.pack("<I", flags)
    record_header += b"\x00" * 12
    path.write_bytes(record_header + payload)


class PluginMasterParserTests(unittest.TestCase):
    def test_reads_master_subrecords_from_uncompressed_header(self):
        with tempfile.TemporaryDirectory() as temp:
            plugin = Path(temp) / "patch.esp"
            _write_tes4(plugin, ["Skyrim.esm", "Main.esm"])
            self.assertEqual(parse_tes4_plugin_masters(plugin), ["Skyrim.esm", "Main.esm"])

    def test_reads_master_subrecords_from_compressed_header(self):
        with tempfile.TemporaryDirectory() as temp:
            plugin = Path(temp) / "patch.esp"
            _write_tes4(plugin, ["Skyrim.esm", "Main.esm"], compressed=True)
            self.assertEqual(parse_tes4_plugin_masters(plugin), ["Skyrim.esm", "Main.esm"])

    def test_non_tes4_file_is_not_guessed_as_plugin_master_data(self):
        with tempfile.TemporaryDirectory() as temp:
            plugin = Path(temp) / "custom.esp"
            plugin.write_bytes(b"not a TES4 plugin")
            self.assertIsNone(parse_tes4_plugin_masters(plugin))

    def test_scan_collects_plugin_files_and_maps_unique_master_owner(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            main = root / "Main Mod"
            patch = root / "Patch Mod"
            _write_tes4(main / "Data" / "Main.esm", ["Skyrim.esm"])
            _write_tes4(patch / "Data" / "Patch.esp", ["Skyrim.esm", "Main.esm"])
            main_scan = scan_mod_plugin_masters(main, LOGGER)
            patch_scan = scan_mod_plugin_masters(patch, LOGGER)
            records = [
                {"id": "main-ref", "name": "Main Mod", **main_scan},
                {"id": "patch-ref", "name": "Patch Mod", **patch_scan},
            ]
            annotate_plugin_master_targets(records, LOGGER, game_id="skyrimse")
            resolved = records[1]["pluginMasterDependencies"][0]["resolvedMasters"]
            by_plugin = {entry["plugin"]: entry for entry in resolved}
            self.assertEqual(by_plugin["Main.esm"]["targetModRef"], "main-ref")
            self.assertEqual(by_plugin["Skyrim.esm"]["targetStatus"], "game_master")

    def test_game_master_diagnostics_recognize_skyrim_base_and_creation_club_plugins(self):
        records = [{
            "id": "patch", "name": "Patch", "pluginFiles": ["Patch.esp"],
            "pluginMasterDependencies": [{
                "pluginFile": "Patch.esp",
                "masters": ["Skyrim.esm", "Update.esm", "ccbgssse001-fish.esm", "MissingMaster.esm"],
            }],
        }]

        annotate_plugin_master_targets(records, LOGGER, game_id="Skyrim Special Edition")

        statuses = {
            item["plugin"]: item["targetStatus"]
            for item in records[0]["pluginMasterDependencies"][0]["resolvedMasters"]
        }
        self.assertEqual(statuses["Skyrim.esm"], "game_master")
        self.assertEqual(statuses["Update.esm"], "game_master")
        self.assertEqual(statuses["ccbgssse001-fish.esm"], "game_master")
        self.assertEqual(statuses["MissingMaster.esm"], "not_in_selected_source_mods_or_game_master")

    def test_ambiguous_master_owner_is_not_guessed(self):
        records = [
            {"id": "one", "name": "One", "pluginFiles": ["Data/Foo.esm"]},
            {"id": "two", "name": "Two", "pluginFiles": ["Foo.esm"]},
            {"id": "patch", "name": "Patch", "pluginFiles": ["Patch.esp"],
             "pluginMasterDependencies": [{"pluginFile": "Patch.esp", "masters": ["Foo.esm"]}]},
        ]
        annotate_plugin_master_targets(records, LOGGER)
        master = records[2]["pluginMasterDependencies"][0]["resolvedMasters"][0]
        self.assertEqual(master["targetStatus"], "ambiguous_source_mod")
        self.assertEqual(set(master["targetModRefs"]), {"one", "two"})

    def test_master_file_provided_by_same_mod_is_marked_internal_even_if_duplicated(self):
        records = [
            {"id": "dd-ng", "name": "Devious Devices NG",
             "pluginFiles": ["Devious Devices - Assets.esm", "Devious Devices - Contraptions.esm"],
             "pluginMasterDependencies": [{"pluginFile": "Devious Devices - Contraptions.esm",
                                           "masters": ["Devious Devices - Assets.esm"]}]},
            {"id": "dd-se", "name": "Devious Devices SE-AE-VR",
             "pluginFiles": ["Devious Devices - Assets.esm", "Devious Devices - Contraptions.esm"]},
        ]
        annotate_plugin_master_targets(records, LOGGER)
        master = records[0]["pluginMasterDependencies"][0]["resolvedMasters"][0]
        self.assertEqual(master["targetStatus"], "provided_within_same_mod")
        self.assertEqual(master["targetModRef"], "dd-ng")

    def test_vortex_export_scans_actual_selected_profile_staging_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp) / "Vortex"
            plugin_folder = user_data / "skyrimse" / "mods" / "mod-patch" / "Data"
            _write_tes4(plugin_folder / "Patch.esp", ["Skyrim.esm", "Main.esm"])
            state = {
                "persistent": {
                    "mods": {"skyrimse": {
                        "patch-key": {"installationPath": "mod-patch",
                                      "attributes": {"customFileName": "Patch Mod"},
                                      "rules": [
                                          {"type": "requires", "reference": {"id": "core-key", "customFileName": "Core Mod"}},
                                          {"type": "incompatible", "reference": {"id": "old-key", "customFileName": "Old Mod"}},
                                          {"type": "after", "reference": {"id": "late-key"}},
                                      ]}
                    }},
                    "profiles": {"profile": {
                        "name": "Test", "gameId": "skyrimse",
                        "modState": {"patch-key": {"enabled": True}},
                    }},
                },
                "settings": {
                    "gameMode": {"current": "skyrimse"},
                    "profiles": {"activeProfileId": "profile"},
                    "mods": {"installPath": {"skyrimse": "{USERDATA}/{GAME}/mods"}},
                },
                "session": {"gameInfo": {"skyrimse": {
                    "domainName": "skyrimspecialedition", "name": "Skyrim Special Edition"
                }}},
            }
            snapshot = VortexStateFile(
                path=user_data / "state.json", root=user_data, kind="test",
                modified_at=__import__("datetime").datetime.now().astimezone(), age_seconds=0,
            )
            exported = vortex_state_to_export(
                state, LOGGER, "skyrimse", "profile", snapshot,
                include_fomod=False, include_dependencies=True, include_mod_rules=True,
            )
            mod = exported["mods"][0]
            self.assertIn("Data/Patch.esp", mod["pluginFiles"])
            self.assertEqual(mod["pluginMasterDependencies"][0]["masters"], ["Skyrim.esm", "Main.esm"])
            self.assertEqual([item["type"] for item in mod["vortexRuleDependencies"]], ["required", "incompatible"])


class ManagerExportIntegrationTests(unittest.TestCase):
    def test_mo2_profile_export_reads_master_headers_from_active_mod_folders(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods = root / "mods"
            profile = root / "profiles" / "Test Profile"
            mod_folder = mods / "Patch Mod" / "Data"
            _write_tes4(mod_folder / "Patch.esp", ["Skyrim.esm", "Core.esm"])
            profile.mkdir(parents=True)
            (profile / "modlist.txt").write_text("+Patch Mod\n", encoding="utf-8")
            output = root / "mo2-export.mvtb"
            export_mo2(mods, profile, "skyrimspecialedition", "Test Profile", None,
                       output, LOGGER, selection={"dependencies": True, "fomod": False})
            import zipfile
            with zipfile.ZipFile(output, "r") as archive:
                manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            mod = manifest["interchangeSchema"]["mods"][0]
            self.assertEqual(mod["pluginMasterDependencies"][0]["masters"], ["Skyrim.esm", "Core.esm"])

    def test_collection_mod_file_sidecar_enriches_plugin_master_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mod_folder = root / "mods" / "Patch Mod" / "Data"
            _write_tes4(mod_folder / "Patch.esp", ["Skyrim.esm", "Core.esm"])
            manifest = _manifest_base(
                "skyrimspecialedition", "Skyrim Special Edition", "mo2", "Test Profile", "Test package"
            )
            manifest["mods"] = [{
                "id": "patch", "name": "Patch Mod", "pluginFiles": [],
                "pluginMasterDependencies": [],
                "extensions": {"mo2": {"sourceFolderName": "Patch Mod"}},
            }]
            manifest["profiles"] = [{"id": "profile", "name": "Test Profile", "manager": "mo2",
                                     "gameDomain": "skyrimspecialedition",
                                     "mods": [{"modRef": "patch", "enabled": True}], "pluginOrder": []}]
            manifest["extensions"] = {"transferSelection": {"dependencies": True}}
            bundle = root / "collection.mvtb"
            create_bundle(bundle, manifest, logger=LOGGER)
            attach_collection_mod_files_archive(bundle, "mo2_profile", root, None,
                                                "skyrimspecialedition", LOGGER)
            import zipfile
            with zipfile.ZipFile(bundle, "r") as archive:
                updated = json.loads(archive.read("manifest.json").decode("utf-8"))
            self.assertEqual(updated["interchangeSchema"]["mods"][0]["pluginMasterDependencies"][0]["masters"],
                             ["Skyrim.esm", "Core.esm"])

    def test_collection_mod_file_sidecar_uses_user_selected_filename_and_location(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mod_folder = root / "mods" / "Patch Mod"
            mod_folder.mkdir(parents=True)
            (mod_folder / "example.txt").write_text("payload", encoding="utf-8")
            manifest = _manifest_base(
                "skyrimspecialedition", "Skyrim Special Edition", "mo2", "Test Profile", "Test package"
            )
            manifest["mods"] = [{
                "id": "patch", "name": "Patch Mod",
                "extensions": {"mo2": {"sourceFolderName": "Patch Mod"}},
            }]
            manifest["profiles"] = [{
                "id": "profile", "name": "Test Profile", "manager": "mo2",
                "gameDomain": "skyrimspecialedition",
                "mods": [{"modRef": "patch", "enabled": True}], "pluginOrder": [],
            }]
            bundle = root / "Profile_Data.json"
            create_bundle(bundle, manifest, logger=LOGGER)
            custom_archive = root / "Chosen folder" / "My Installed Mods.zip"
            result = attach_collection_mod_files_archive(
                bundle, "mo2_profile", root, None, "skyrimspecialedition", LOGGER,
                archive_output_path=custom_archive,
            )
            self.assertTrue(custom_archive.is_file())
            self.assertEqual(Path(result["modFilesArchive"]), custom_archive.resolve())
            updated, _members = read_bundle_contents(bundle)
            metadata = updated["extensions"]["collectionModFiles"]
            self.assertEqual(metadata["fileName"], custom_archive.name)
            self.assertEqual(metadata["sizeBytes"], custom_archive.stat().st_size)
            # The manifest deliberately stores no absolute local path. A sidecar
            # outside the package folder can be selected manually during import.
            self.assertEqual(collection_mod_archive_for_bundle(bundle), bundle.with_name(custom_archive.name))


class NexusModPageRequirementsTests(unittest.TestCase):
    def test_fetches_public_graphql_mod_page_requirements_without_rest_api_key(self):
        responses = [
            {"data": {"legacyModsByDomain": {"nodes": [{
                "id": "global-mod-123", "modId": 123, "name": "Dependent Mod", "version": "2.0",
                "gameId": "1",
                "legacyModRequirementsEnabled": True,
                "modRequirements": {
                    "nexusRequirements": {"nodes": [{
                        "id": "req-1", "gameId": "1", "modId": "456", "modName": "Required Mod",
                        "externalRequirement": False, "notes": "Install first", "url": "https://www.nexusmods.com/skyrimspecialedition/mods/456",
                    }], "nodesCount": 1, "totalCount": 1},
                    "dlcRequirements": [{"notes": "DLC required", "gameExpansion": {"id": "2", "gameId": "1", "name": "Dawnguard"}}],
                },
            }], "nodesCount": 1, "totalCount": 1}}},
        ]
        seen = []

        def opener(request, timeout=0):
            seen.append((request.full_url, request.get_method(), request.headers, json.loads(request.data.decode("utf-8")), timeout))
            return _FakeResponse(responses.pop(0))

        result = fetch_nexus_mod_page_requirements(
            "skyrimspecialedition", [123, "123", None, "bad"], LOGGER, opener=opener,
        )
        self.assertEqual(set(result), {"123"})
        self.assertEqual(result["123"]["status"], "fetched")
        self.assertEqual(result["123"]["nexusRequirements"][0]["modId"], "456")
        self.assertEqual(result["123"]["dlcRequirements"][0]["gameExpansion"]["name"], "Dawnguard")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], "https://api.nexusmods.com/v2/graphql")
        self.assertEqual(seen[0][1], "POST")
        self.assertNotIn("Apikey", seen[0][2])
        self.assertIn('legacyModsByDomain(ids: [{ gameDomain: "skyrimspecialedition", modId: 123 }]', seen[0][3]["query"])
        self.assertIn('modRequirements(skipDisabledRequirements: true)', seen[0][3]["query"])

    def test_fetches_full_file_identity_metadata_for_requested_mod_pages(self):
        responses = [
            {"data": {"legacyModsByDomain": {"nodes": [{
                "id": "global-198", "modId": 198, "gameId": "1",
                "name": "CBBE", "version": "2.0.3",
                "legacyModRequirementsEnabled": True,
                "modRequirements": {
                    "nexusRequirements": {"nodes": [], "nodesCount": 0, "totalCount": 0},
                    "dlcRequirements": [],
                },
            }], "nodesCount": 1, "totalCount": 1}}},
            {"data": {"files_0": [
                {"fileId": 489053, "modUid": "8589934790", "uid": "file-489053",
                 "name": "CBBE Main File.7z", "primary": 1, "category": "MAIN", "version": "2.0.3"},
                {"fileId": 489055, "modUid": "8589934790", "uid": "file-489055",
                 "name": "CBBE Optional Patch.7z", "primary": 0, "category": "OPTIONAL", "version": "2.0.3"},
            ]}},
        ]
        seen_queries = []

        def opener(request, timeout=0):
            seen_queries.append(json.loads(request.data.decode("utf-8"))["query"])
            return _FakeResponse(responses.pop(0))

        result = fetch_nexus_mod_page_requirements(
            "skyrimspecialedition", [198], LOGGER, opener=opener,
            primary_file_lookup_mod_ids=[198],
        )
        self.assertEqual(result["198"]["status"], "fetched")
        self.assertEqual(result["198"]["gameId"], "1")
        self.assertEqual(result["198"]["primaryFileIds"], ["489053"])
        self.assertEqual(result["198"]["primaryFileLookupStatus"], "fetched")
        self.assertEqual(result["198"]["modUid"], "8589934790")
        self.assertEqual(result["198"]["nexusModFiles"][0]["name"], "CBBE Main File.7z")
        self.assertEqual(result["198"]["nexusModFiles"][1]["category"], "OPTIONAL")
        self.assertEqual(len(seen_queries), 2)
        self.assertIn("modFiles(modId: 198, gameId: 1)", seen_queries[1])
        self.assertIn("fileId modUid uid name primary version date category categoryId", seen_queries[1])

    def test_required_page_identity_is_enriched_with_mod_uid_and_name(self):
        responses = [
            {"data": {"legacyModsByDomain": {"nodes": [
                {"id": "global-198", "modId": 198, "gameId": "1", "name": "Owner Mod", "version": "1",
                 "legacyModRequirementsEnabled": True,
                 "modRequirements": {"nexusRequirements": {"nodes": [{
                     "id": "req-1", "gameId": "1", "modId": "456", "modName": "Required Mod",
                     "externalRequirement": False,
                 }], "nodesCount": 1, "totalCount": 1}, "dlcRequirements": []}},
                {"id": "global-456", "modId": 456, "gameId": "1", "name": "Required Mod", "version": "2",
                 "legacyModRequirementsEnabled": True,
                 "modRequirements": {"nexusRequirements": {"nodes": [], "nodesCount": 0, "totalCount": 0},
                                     "dlcRequirements": []}},
            ], "nodesCount": 2, "totalCount": 2}}},
            {"data": {
                "files_0": [{"fileId": 1001, "modUid": "8589934790", "name": "Owner Main.7z", "primary": 1,
                             "category": "MAIN"}],
                "files_1": [{"fileId": 2001, "modUid": "8589935048", "name": "Required Main.7z", "primary": 1,
                             "category": "MAIN"}],
            }},
        ]

        def opener(request, timeout=0):
            return _FakeResponse(responses.pop(0))

        result = fetch_nexus_mod_page_requirements(
            "skyrimspecialedition", [198, 456], LOGGER, opener=opener,
            primary_file_lookup_mod_ids=[198, 456],
        )
        requirement = result["198"]["nexusRequirements"][0]
        self.assertEqual(requirement["modId"], "456")
        self.assertEqual(requirement["modUid"], "8589935048")
        self.assertEqual(requirement["name"], "Required Mod")
        self.assertEqual(requirement["fileMetadataStatus"], "fetched")

    def test_migrated_mod_ignores_disabled_legacy_page_requirements(self):
        responses = [
            {"data": {"legacyModsByDomain": {"nodes": [{
                "id": "global-123", "modId": 123, "name": "Owner", "version": "1",
                "gameId": "1",
                "legacyModRequirementsEnabled": False,
                "modRequirements": {
                    "nexusRequirements": {"nodes": [{"id": "old", "gameId": "1", "modId": "456",
                        "modName": "Stale Required Mod", "externalRequirement": False,
                        "url": "https://www.nexusmods.com/skyrimspecialedition/mods/456"}],
                        "nodesCount": 1, "totalCount": 1},
                    "dlcRequirements": [{"notes": "stale DLC", "gameExpansion": {"id": "2", "gameId": "1", "name": "Dawnguard"}}],
                },
            }], "nodesCount": 1, "totalCount": 1}}},
        ]

        def opener(request, timeout=0):
            return _FakeResponse(responses.pop(0))

        result = fetch_nexus_mod_page_requirements("skyrimspecialedition", [123], LOGGER, opener=opener)
        self.assertEqual(result["123"]["status"], "fetched")
        self.assertEqual(result["123"]["requirementsMode"], "file_to_file")
        self.assertEqual(result["123"]["nexusRequirements"], [])
        self.assertEqual(result["123"]["dlcRequirements"], [])
        self.assertEqual(result["123"]["pagination"], {"totalCount": 0, "fetchedCount": 0})

    def test_mod_page_requirements_round_trip_through_mo2_meta_ini(self):
        page = {"status": "fetched", "source": "Nexus GraphQL API v2",
                "nexusRequirements": [{"modId": "456", "modName": "Required Mod"}],
                "dlcRequirements": []}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            target = mods_dir / "Target Mod"
            target.mkdir(parents=True)
            profile_dir = root / "profiles" / "Active"
            profile_dir.mkdir(parents=True)
            (profile_dir / "modlist.txt").write_text("+Target Mod\n", encoding="utf-8")
            manifest = _manifest_base(
                "skyrimspecialedition", "Skyrim Special Edition", "vortex", "Active", "test",
            )
            manifest["mods"] = [{
                "id": "source-mod", "name": "Target Mod",
                "archive": None, "identifiers": {"nexusModId": "123", "nexusFileId": "789", "other": {}},
                "version": "1.0", "source": {"kind": "nexus", "name": "nexus", "url": None},
                "dependencies": [], "nexusModPageRequirements": page,
                "extensions": {"vortex": {"dependenciesKnown": True, "modRules": []}},
            }]
            apply_to_mo2(
                root / "unused.mvtb", mods_dir, True, True, LOGGER,
                bundle_data=(manifest, {}), precomputed_target_by_mod_ref={"source-mod": target},
            )
            ini_text = (target / "meta.ini").read_text(encoding="utf-8")
            self.assertIn("nexusModPageRequirementsJson", ini_text)
            roundtrip_bundle = root / "roundtrip.mvtb"
            export_mo2(
                mods_dir, profile_dir, "skyrimspecialedition", "Active", None,
                roundtrip_bundle, LOGGER,
            )
            reexported, _members = _read_manifest_and_members(roundtrip_bundle, LOGGER)
            self.assertEqual(reexported["mods"][0]["nexusModPageRequirements"], page)

    def test_paginates_all_mod_page_requirement_nodes(self):
        first_page = [{"id": f"r{i}", "gameId": "1", "modId": str(1000 + i),
                       "modName": f"Required {i}", "externalRequirement": False, "url": "https://example.invalid"}
                      for i in range(100)]
        responses = [
            {"data": {"legacyModsByDomain": {"nodes": [{"id": "global-123", "modId": 123, "name": "Owner", "version": "1",
                "gameId": "1",
                "legacyModRequirementsEnabled": True, "modRequirements": {
                    "nexusRequirements": {"nodes": first_page, "nodesCount": 100, "totalCount": 101},
                    "dlcRequirements": []}}], "nodesCount": 1, "totalCount": 1}}},
            {"data": {"legacyModsByDomain": {"nodes": [{"id": "global-123", "modId": 123, "name": "Owner", "version": "1",
                "gameId": "1",
                "legacyModRequirementsEnabled": True, "modRequirements": {
                    "nexusRequirements": {"nodes": [{"id": "r100", "gameId": "1", "modId": "1100",
                        "modName": "Required 100", "externalRequirement": False, "url": "https://example.invalid"}],
                        "nodesCount": 1, "totalCount": 101}, "dlcRequirements": []}}], "nodesCount": 1, "totalCount": 1}}},
        ]
        queries = []

        def opener(request, timeout=0):
            queries.append(json.loads(request.data.decode("utf-8"))["query"])
            return _FakeResponse(responses.pop(0))

        result = fetch_nexus_mod_page_requirements("skyrimspecialedition", [123], LOGGER, opener=opener)
        self.assertEqual(result["123"]["status"], "fetched")
        self.assertEqual(result["123"]["pagination"], {"totalCount": 101, "fetchedCount": 101})
        self.assertEqual(len(result["123"]["nexusRequirements"]), 101)
        self.assertIn("nexusRequirements(offset: 100", queries[1])

    def test_bulk_mod_lookup_keeps_valid_mod_when_another_requested_id_is_missing(self):
        response = {"data": {"legacyModsByDomain": {"nodes": [{
            "id": "global-123", "modId": 123, "gameId": "1", "name": "Valid Mod", "version": "1",
            "legacyModRequirementsEnabled": True,
            "modRequirements": {
                "nexusRequirements": {"nodes": [], "nodesCount": 0, "totalCount": 0},
                "dlcRequirements": [],
            },
        }], "nodesCount": 1, "totalCount": 1}}}

        def opener(request, timeout=0):
            query = json.loads(request.data.decode("utf-8"))["query"]
            self.assertIn("legacyModsByDomain", query)
            return _FakeResponse(response)

        result = fetch_nexus_mod_page_requirements(
            "skyrimspecialedition", [123, 456], LOGGER, opener=opener,
        )
        self.assertEqual(result["123"]["status"], "fetched")
        self.assertEqual(result["123"]["mod"]["name"], "Valid Mod")
        self.assertEqual(result["456"]["status"], "not_found")
        self.assertNotIn("errors", result["456"])

    def test_query_too_complex_splits_batches_and_retries_each_group(self):
        def mod_node(mod_id):
            return {
                "id": f"global-{mod_id}", "modId": mod_id, "gameId": "1",
                "name": f"Mod {mod_id}", "version": "1",
                "legacyModRequirementsEnabled": True,
                "modRequirements": {
                    "nexusRequirements": {"nodes": [], "nodesCount": 0, "totalCount": 0},
                    "dlcRequirements": [],
                },
            }

        complexity_error = {"errors": [{
            "message": "Query has complexity of 20320, which exceeds max complexity of 10000",
            "extensions": {"code": "QUERY_TOO_COMPLEX"},
        }]}
        responses = [
            complexity_error,
            {"data": {"legacyModsByDomain": {"nodes": [mod_node(123), mod_node(456)]}}},
            {"data": {"legacyModsByDomain": {"nodes": [mod_node(789), mod_node(1011)]}}},
        ]
        seen_ids = []

        def opener(request, timeout=0):
            query = json.loads(request.data.decode("utf-8"))["query"]
            ids = [int(value) for value in re.findall(r"modId: (\d+)", query)]
            seen_ids.append(ids)
            return _FakeResponse(responses.pop(0))

        result = fetch_nexus_mod_page_requirements(
            "skyrimspecialedition", [123, 456, 789, 1011], LOGGER, opener=opener,
        )
        self.assertEqual(seen_ids[0], [123, 456, 789, 1011])
        self.assertEqual(seen_ids[1], [123, 456])
        self.assertEqual(seen_ids[2], [789, 1011])
        self.assertEqual(len(seen_ids), 3)
        self.assertEqual(set(result), {"123", "456", "789", "1011"})
        self.assertTrue(all(item["status"] == "fetched" for item in result.values()))
        self.assertTrue(all("errors" not in item for item in result.values()))

    def test_single_mod_query_complexity_failure_is_reported_for_that_mod_only(self):
        response = {"errors": [{
            "message": "Query has complexity of 20320, which exceeds max complexity of 10000",
            "extensions": {"code": "QUERY_TOO_COMPLEX"},
        }]}

        def opener(request, timeout=0):
            return _FakeResponse(response)

        result = fetch_nexus_mod_page_requirements(
            "skyrimspecialedition", [123], LOGGER, opener=opener,
        )
        self.assertEqual(result["123"]["status"], "lookup_failed")
        self.assertIn("QUERY_TOO_COMPLEX", result["123"]["errors"][0])

    def _state(self):
        return {
            "persistent": {
                "mods": {"skyrimspecialedition": {
                    "vortex-nexus": {"id": "vortex-nexus", "attributes": {
                        "customFileName": "Nexus Mod", "modName": "Nexus Mod",
                        "modId": 123, "fileId": 456, "source": "nexus",
                    }},
                }},
                "profiles": {"profile": {"name": "Active", "gameId": "skyrimspecialedition",
                    "modState": {"vortex-nexus": {"enabled": True}}}},
            },
            "settings": {"gameMode": {"current": "skyrimspecialedition"},
                         "profiles": {"activeProfileId": "profile"}},
            "session": {"gameInfo": {"skyrimspecialedition": {
                "domainName": "skyrimspecialedition", "name": "Skyrim Special Edition",
            }}},
        }

    def test_legacy_call_without_explicit_graphql_opt_in_keeps_previous_skip_behavior(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            snapshot = VortexStateFile(
                path=root / "state.json", root=root, kind="test",
                modified_at=__import__("datetime").datetime.now().astimezone(), age_seconds=0,
            )
            with patch("mo2_vortex_bridge.vortex_files.fetch_nexus_mod_page_requirements",
                       side_effect=AssertionError("GraphQL must not run in direct DB mode")) as lookup:
                exported = vortex_state_to_export(
                    self._state(), LOGGER, "skyrimspecialedition", "profile", snapshot,
                    include_fomod=False, include_dependencies=True, include_mod_rules=True,
                    vortex_cli_active=False,
                )
            lookup.assert_not_called()
            self.assertNotIn("nexusModPageRequirements", exported["mods"][0])
            self.assertNotIn("nexusModPageRequirementsLookup", exported)

    def test_direct_leveldb_mode_can_fetch_mod_page_requirements_without_cli(self):
        page = {
            "status": "fetched", "source": "Nexus GraphQL API v2", "nexusModId": "123",
            "gameId": "1", "nexusRequirements": [{
                "modId": "456", "modName": "Required Mod", "gameId": "1",
                "externalRequirement": False,
            }], "dlcRequirements": [],
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            snapshot = VortexStateFile(
                path=root / "state.v2", root=root, kind="live-leveldb",
                modified_at=__import__("datetime").datetime.now().astimezone(), age_seconds=0,
            )
            state = self._state()
            state["app"] = {"appVersion": "1.12.0"}
            with patch("mo2_vortex_bridge.vortex_files.fetch_nexus_mod_page_requirements",
                       return_value={"123": page}) as lookup:
                exported = vortex_state_to_export(
                    state, LOGGER, "skyrimspecialedition", "profile", snapshot,
                    include_fomod=False, include_dependencies=True, include_mod_rules=True,
                    vortex_cli_active=False,
                    include_nexus_mod_page_requirements=True,
                )
            lookup.assert_called_once_with(
                "skyrimspecialedition", ["123"], LOGGER,
                primary_file_lookup_mod_ids=["123"],
            )
            self.assertEqual(exported["mods"][0]["nexusModPageRequirements"], page)
            self.assertEqual(exported["nexusModPageRequirementsLookup"]["fetched"], 1)
            self.assertEqual(exported["vortexVersion"], "1.12.0")
            self.assertIn("state.v2 LevelDB", " ".join(exported["notes"]))
            # The public GraphQL data does not silently enable the separate
            # API-key-protected REST v3 file requirement lookup.
            self.assertNotIn("nexusFileRequirements", exported["mods"][0])

    def test_direct_database_mode_does_not_create_placeholder_in_companion_manifest(self):
        manifest, _members = vortex_export_to_manifest({
            "format": EXPORT_FORMAT,
            "game": {"id": "skyrimspecialedition", "name": "Skyrim Special Edition"},
            "profile": {"id": "profile", "name": "Active"},
            "activeOnly": True,
            "mods": [{"id": "vortex-nexus", "name": "Nexus Mod", "enabled": True,
                      "source": "nexus", "nexusModId": 123, "nexusFileId": 456}],
        }, LOGGER)
        self.assertNotIn("nexusModPageRequirements", manifest["mods"][0])

    def test_cli_snapshot_mode_does_not_fetch_by_default_even_with_dependencies_selected(self):
        state = self._state()
        local_page = {
            "status": "fetched", "source": "MMT local Vortex metadata",
            "nexusModId": "123", "gameId": "1",
            "nexusRequirements": [{"modId": "456", "modName": "Locally Saved Required Mod",
                                   "gameId": "1", "externalRequirement": False}],
            "dlcRequirements": [],
        }
        owner = state["persistent"]["mods"]["skyrimspecialedition"]["vortex-nexus"]
        owner["attributes"]["mvtbNexusModPageRequirements"] = local_page
        owner["attributes"]["requirements"] = [{"name": "Local Attribute Requirement", "type": "required"}]
        owner["rules"] = [{"type": "requires", "reference": {"id": "local-required-key"}}]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            snapshot = VortexStateFile(
                path=root / "state.json", root=root, kind="test",
                modified_at=__import__("datetime").datetime.now().astimezone(), age_seconds=0,
            )
            with patch("mo2_vortex_bridge.vortex_files.fetch_nexus_mod_page_requirements",
                       side_effect=AssertionError("normal profile export must remain offline")) as lookup:
                exported = vortex_state_to_export(
                    state, LOGGER, "skyrimspecialedition", "profile", snapshot,
                    include_fomod=False, include_dependencies=True, include_mod_rules=True,
                    vortex_cli_active=True,
                )
            lookup.assert_not_called()
            self.assertEqual(exported["mods"][0]["nexusModPageRequirements"], local_page)
            self.assertTrue(exported["mods"][0]["dependenciesKnown"])
            self.assertIn("requirements", exported["mods"][0]["dependenciesSourceField"])
            self.assertTrue(any(rule.get("type") == "requires" for rule in exported["mods"][0]["modRules"]))
            self.assertNotIn("nexusModPageRequirementsLookup", exported)

    def test_failed_online_lookup_does_not_replace_saved_local_mmt_page_requirements(self):
        saved_page = {
            "status": "fetched", "source": "MMT local Vortex metadata",
            "nexusModId": "123", "gameId": "1",
            "nexusRequirements": [{"modId": "456", "modName": "Saved Required Mod",
                                   "gameId": "1", "externalRequirement": False}],
            "dlcRequirements": [],
        }
        failed_page = {
            "status": "lookup_failed", "source": "Nexus GraphQL API v2",
            "nexusModId": "123", "gameDomain": "skyrimspecialedition",
            "nexusRequirements": [], "dlcRequirements": [],
            "errors": ["HTTPError: HTTP Error 429: Too Many Requests"],
        }
        state = self._state()
        state["persistent"]["mods"]["skyrimspecialedition"]["vortex-nexus"]["attributes"][
            "mvtbNexusModPageRequirements"
        ] = saved_page
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            snapshot = VortexStateFile(
                path=root / "state.v2", root=root, kind="live-leveldb",
                modified_at=__import__("datetime").datetime.now().astimezone(), age_seconds=0,
            )
            with patch("mo2_vortex_bridge.vortex_files.fetch_nexus_mod_page_requirements",
                       return_value={"123": failed_page}) as lookup:
                exported = vortex_state_to_export(
                    state, LOGGER, "skyrimspecialedition", "profile", snapshot,
                    include_fomod=False, include_dependencies=True, include_mod_rules=True,
                    include_nexus_mod_page_requirements=True,
                )
            lookup.assert_called_once()
        self.assertEqual(exported["mods"][0]["nexusModPageRequirements"], saved_page)

    def test_cli_snapshot_mode_fetches_only_when_explicitly_enabled(self):
        page = {"status": "fetched", "source": "Nexus GraphQL API v2", "nexusModId": "123",
                "gameId": "1", "nexusRequirements": [{"modId": "456", "modName": "Required Mod",
                    "gameId": "1", "externalRequirement": False}], "dlcRequirements": []}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            snapshot = VortexStateFile(
                path=root / "state.json", root=root, kind="test",
                modified_at=__import__("datetime").datetime.now().astimezone(), age_seconds=0,
            )
            with patch("mo2_vortex_bridge.vortex_files.fetch_nexus_mod_page_requirements",
                       return_value={"123": page}) as lookup:
                exported = vortex_state_to_export(
                    self._state(), LOGGER, "skyrimspecialedition", "profile", snapshot,
                    include_fomod=False, include_dependencies=True, include_mod_rules=True,
                    vortex_cli_active=True, include_nexus_mod_page_requirements=True,
                )
            lookup.assert_called_once_with(
                "skyrimspecialedition", ["123"], LOGGER,
                primary_file_lookup_mod_ids=["123"],
            )
            self.assertEqual(exported["mods"][0]["nexusModPageRequirements"], page)
            self.assertEqual(exported["nexusModPageRequirementsLookup"]["fetched"], 1)
            manifest, _members = vortex_export_to_manifest({
                "format": EXPORT_FORMAT,
                "game": {"id": "skyrimspecialedition", "name": "Skyrim Special Edition"},
                "profile": {"id": "profile", "name": "Active"},
                "activeOnly": True,
                "mods": exported["mods"],
            }, LOGGER)
            self.assertEqual(manifest["mods"][0]["nexusModPageRequirements"], page)



class Mo2NativeDependencyMetadataTests(unittest.TestCase):
    def test_skyrim_mo2_plugins_txt_plain_lines_are_active(self):
        enabled = _parse_mo2_enabled_plugin_names(
            "# generated by MO2\nSkyrim.esm\nCore.esm\n-Patch.esp\n",
            "skyrimspecialedition",
        )
        self.assertEqual(enabled, {"Skyrim.esm", "Core.esm"})

    def test_starfield_mo2_plugins_txt_uses_star_activation_marker(self):
        enabled = _parse_mo2_enabled_plugin_names(
            "# generated by MO2\n*Starfield.esm\nDisabled.esm\n",
            "starfield",
        )
        self.assertEqual(enabled, {"Starfield.esm"})

    def test_profile_dependency_membership_includes_disabled_modstate_entries(self):
        self.assertEqual(
            _profile_member_mod_state_keys({
                "enabled-key": {"enabled": True},
                "disabled-key": {"enabled": False},
                "unknown-key": {},
            }),
            {"enabled-key", "disabled-key", "unknown-key"},
        )

    def test_mo2_installed_files_indexed_key_value_rows_are_parsed(self):
        import configparser
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string("[installedFiles]\nsize=2\n1\\modid=53390\n1\\fileid=123456\n2\\modid=53390\n2\\fileid=789012\n")
        self.assertEqual(
            _parse_installed_files_section(parser),
            [
                {"modid": "53390", "fileid": "123456"},
                {"modid": "53390", "fileid": "789012"},
            ],
        )

    def test_nexus_file_id_is_derived_only_from_unique_exact_archive_match(self):
        page = {"nexusModFiles": [
            {"fileId": "456", "name": "ExampleMod-123-456.zip"},
            {"fileId": "789", "name": "Other-123-789.7z"},
        ]}
        self.assertEqual(
            _match_nexus_file_id_from_page_archive("D:/TestData/Downloads/ExampleMod-123-456.zip", page),
            ("456", "exact_archive_filename_match", [{"fileId": "456", "name": "ExampleMod-123-456.zip"}]),
        )
        ambiguous = {"nexusModFiles": [
            {"fileId": "456", "name": "same.7z"},
            {"fileId": "789", "name": "same.7z"},
        ]}
        file_id, status, candidates = _match_nexus_file_id_from_page_archive("same.7z", ambiguous)
        self.assertIsNone(file_id)
        self.assertEqual(status, "ambiguous_exact_archive_filename_match")
        self.assertEqual(len(candidates), 2)

    def test_resolved_plugin_master_edge_becomes_native_vortex_requires_rule(self):
        new_mods = {
            "core-key": {"attributes": {"customFileName": "Core Mod", "version": "1.0"}, "rules": []},
            "patch-key": {"attributes": {"customFileName": "Patch Mod"}, "rules": []},
        }
        report = _apply_resolved_requirement_edges(
            [{"source": "plugin_master", "requiredModRef": "core", "requiringModRef": "patch",
              "identity": "plugin=Patch.esp;master=Core.esm"}],
            {"core": "core-key", "patch": "patch-key"}, new_mods, {}, LOGGER,
        )
        self.assertEqual(report["rulesCreated"], 1)
        self.assertEqual(new_mods["patch-key"]["rules"], [{
            "type": "requires",
            "reference": {"id": "core-key", "customFileName": "Core Mod", "version": "1.0"},
        }])

    def test_resolved_recommendation_edge_becomes_native_vortex_recommends_rule(self):
        new_mods = {
            "core-key": {"attributes": {"customFileName": "Core Mod", "version": "1.0"}, "rules": []},
            "patch-key": {"attributes": {"customFileName": "Patch Mod"}, "rules": []},
        }
        report = _apply_resolved_requirement_edges(
            [{"source": "companion_dependency_metadata", "requiredModRef": "core", "requiringModRef": "patch",
              "identity": "recommended=Core Mod", "relationshipType": "recommends"}],
            {"core": "core-key", "patch": "patch-key"}, new_mods, {}, LOGGER,
        )
        self.assertEqual(report["rulesCreated"], 1)
        self.assertEqual(report["requiresCreated"], 0)
        self.assertEqual(report["recommendsCreated"], 1)
        self.assertEqual(new_mods["patch-key"]["rules"], [{
            "type": "recommends",
            "reference": {"id": "core-key", "customFileName": "Core Mod", "version": "1.0"},
        }])

    def test_resolved_requirement_edge_that_would_create_cycle_is_skipped(self):
        new_mods = {
            "core-key": {"attributes": {"customFileName": "Core Mod"},
                          "rules": [{"type": "requires", "reference": {"id": "patch-key"}}]},
            "patch-key": {"attributes": {"customFileName": "Patch Mod"}, "rules": []},
        }
        report = _apply_resolved_requirement_edges(
            [{"source": "nexus_file", "requiredModRef": "core", "requiringModRef": "patch"}],
            {"core": "core-key", "patch": "patch-key"}, new_mods, {}, LOGGER,
        )
        self.assertEqual(report["rulesCreated"], 0)
        self.assertEqual(report["rulesSkippedCycle"], 1)
        self.assertEqual(new_mods["patch-key"]["rules"], [])

    def test_mo2_export_derives_missing_file_id_from_graphql_exact_filename_match(self):
        page_payload = {
            "status": "fetched", "gameId": "1", "nexusModId": "123",
            "nexusRequirements": [], "dlcRequirements": [],
            "nexusModFiles": [{"fileId": "456", "name": "ExampleMod-123-456.zip", "primary": True}],
            "primaryFileIds": ["456"], "primaryFileLookupStatus": "fetched",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            mod_dir = mods_dir / "Example Mod"
            mod_dir.mkdir(parents=True)
            (mod_dir / "meta.ini").write_text(
                "[General]\ngameName=SkyrimSE\nmodid=123\nrepository=Nexus\n"
                "installationFile=ExampleMod-123-456.zip\n\n"
                "[installedFiles]\nsize=1\n1\\modid=0\n1\\fileid=0\n",
                encoding="utf-8",
            )
            profile_dir = root / "profiles" / "Active"
            profile_dir.mkdir(parents=True)
            (profile_dir / "modlist.txt").write_text("+Example Mod\n", encoding="utf-8")
            downloads_dir = root / "downloads"
            downloads_dir.mkdir()
            (downloads_dir / "ExampleMod-123-456.zip").write_bytes(b"archive")
            output = root / "export.mvtb"
            with patch("mo2_vortex_bridge.companion.fetch_nexus_mod_page_requirements", return_value={"123": page_payload}) as page_fetch:
                export_mo2(
                    mods_dir, profile_dir, "skyrimspecialedition", "Active", downloads_dir, output, LOGGER, selection={"dependencies": True, "fomod": False},
                )
            page_fetch.assert_called_once()
            manifest, _members = _read_manifest_and_members(output, LOGGER)
            record = manifest["interchangeSchema"]["mods"][0]
            self.assertEqual(record["identifiers"]["nexusFileId"], "456")
            self.assertEqual(record["metadata"]["fileId"], "456")
            self.assertIsNone(record.get("nexusFileRequirements"))
            self.assertEqual(
                record["extensions"]["mo2"]["nexusFileIdentityLookup"]["status"],
                "exact_archive_filename_match",
            )
            self.assertEqual(manifest["extensions"]["nexusModPageRequirementsLookup"]["fetched"], 1)


class ManagerDependencySemanticsTests(unittest.TestCase):
    def test_vortex_dependency_alias_arrays_are_combined_without_losing_kind(self):
        known, fields, deps = _dependencies([{
            "dependencies": [],
            "requirements": [{"name": "Core Library"}],
            "recommendedMods": ["Optional UI"],
            "incompatibleMods": [{"modId": 99, "name": "Old Patch"}],
        }])
        self.assertTrue(known)
        self.assertEqual(fields, "dependencies,requirements,recommendedMods,incompatibleMods")
        self.assertEqual([item["type"] for item in deps], ["required", "recommended", "incompatible"])
        self.assertEqual(deps[0]["sourceField"], "requirements")
        self.assertEqual(deps[1]["sourceField"], "recommendedMods")

    def test_dependency_extraction_preserves_conditions_notes_and_explicit_optional_flags(self):
        known, _fields, dependencies = _dependencies([{
            "dependencies": [
                {"fileId": 456, "type": "required", "condition": {"game": "skyrimse"},
                 "notes": "Only required when using the optional patch"},
                {"modId": 123, "optional": True},
                {"modId": 124, "required": False},
                {"modId": 125, "recommended": True},
            ],
        }])
        self.assertTrue(known)
        self.assertEqual([item["type"] for item in dependencies],
                         ["required", "optional", "optional", "recommended"])
        self.assertEqual(dependencies[0]["condition"], {"game": "skyrimse"})
        self.assertEqual(dependencies[0]["notes"], "Only required when using the optional patch")
        converted = _convert_dependency(dependencies[0])
        self.assertEqual(converted["condition"], {"game": "skyrimse"})
        self.assertEqual(converted["notes"], "Only required when using the optional patch")

    def test_conflicting_explicit_dependency_type_and_flags_are_marked_ambiguous(self):
        known, _fields, dependencies = _dependencies([{
            "dependencies": [{"modId": 124, "type": "required", "optional": True}],
        }])
        self.assertTrue(known)
        self.assertEqual(len(dependencies), 1)
        self.assertEqual(dependencies[0]["type"], "ambiguous")

    def test_dependency_conversion_preserves_exact_target_field_provenance(self):
        dependency = _convert_dependency({
            "fileId": 456, "modId": 123, "name": "Core Main", "type": "required",
            "sourceField": "dependencies", "sourceFieldPath": "attributes.dependencies[0]",
        })
        self.assertEqual(dependency["targetReferenceField"], "fileId")
        self.assertEqual(dependency["targetReferenceValue"], "456")
        self.assertEqual(dependency["targetFileId"], "456")
        self.assertEqual(dependency["targetModId"], "123")
        self.assertEqual(dependency["targetName"], "Core Main")
        self.assertEqual(dependency["sourceField"], "dependencies")
        self.assertEqual(dependency["sourceFieldPath"], "attributes.dependencies[0]")

    def test_safe_rules_merges_both_vortex_rule_locations_without_duplicates(self):
        top = {"type": "after", "reference": {"id": "top"}, "versionMatch": {"version": "1.*"}}
        attr = {"type": "requires", "reference": {"id": "attr"}, "condition": {"game": "skyrimse"}}
        duplicate = {"type": "after", "reference": {"id": "top"}, "versionMatch": {"version": "1.*"}}
        result = _safe_rules({"rules": [top, duplicate], "attributes": {"rules": [attr, duplicate]}})
        self.assertEqual(result, [top, attr])
        self.assertEqual(result[0]["versionMatch"], {"version": "1.*"})
        self.assertEqual(result[1]["condition"], {"game": "skyrimse"})

    def test_nested_vortex_dependency_fields_keep_original_grouping_and_source_path(self):
        state_mod = {
            "attributes": {
                "dependencies": [{"modId": 123, "versionRange": {"min": "2.0", "max": "3.0"}}],
                "modInfo": {"requirements": {"definitions": [
                    {"alternatives": [{"modId": 456}, {"modId": 789}]}
                ]}},
                "optionalDependencies": [{"modId": 999, "optional": True}],
            },
        }
        known, fields, dependencies = _dependencies([state_mod, state_mod["attributes"]])
        self.assertTrue(known)
        self.assertIn("dependencies", fields)
        self.assertIn("requirements", fields)
        self.assertIn("optionalDependencies", fields)
        # Grouped `definitions/alternatives` metadata is preserved in the raw
        # sidecar; it must not become a phantom dependency with no target ID.
        self.assertEqual([item["type"] for item in dependencies], ["required", "optional"])
        self.assertTrue(all(item.get("modId") or item.get("fileId") or item.get("name")
                            for item in dependencies))

    def test_vortex_export_preserves_complete_dependency_sidecar_and_merges_rules(self):
        state = {
            "persistent": {
                "mods": {"skyrimse": {
                    "active": {
                        "attributes": {
                            "customFileName": "Combined Mod",
                            "dependencies": [{"modId": 111, "fileId": 222,
                                              "versionRange": {"min": "1.0", "max": "2.0"}}],
                            "rules": [{"type": "requires", "reference": {"id": "required"}}],
                            "modInfo": {"requirements": {"groups": [
                                {"alternatives": [{"modId": 333}, {"modId": 444}]}
                            ]}},
                        },
                        "rules": [{"type": "after", "reference": {"id": "ordered"}}],
                    },
                }},
                "profiles": {"profile": {"name": "Test", "gameId": "skyrimse",
                    "modState": {"active": {"enabled": True}}}},
            },
            "settings": {"gameMode": {"current": "skyrimse"},
                         "profiles": {"activeProfileId": "profile"}},
        }
        exported = vortex_state_to_export(
            state, LOGGER, "skyrimse", "profile", None,
            include_fomod=False, include_dependencies=True, include_mod_rules=True,
        )
        item = exported["mods"][0]
        self.assertEqual([rule["type"] for rule in item["modRules"]], ["after", "requires"])
        metadata = item["vortexDependencyMetadata"]
        self.assertIsInstance(metadata, dict)
        fields = {entry["field"] for entry in metadata["fields"]}
        self.assertIn("dependencies", fields)
        self.assertIn("requirements", fields)
        nested_requirements = next(entry for entry in metadata["fields"] if entry["field"] == "requirements")
        self.assertEqual(len(nested_requirements["value"]["groups"][0]["alternatives"]), 2)
        self.assertEqual(item["vortexAttributes"]["mvtbVortexDependencyMetadata"], metadata)

    def test_vortex_import_restores_raw_dependency_fields_from_sidecar(self):
        sidecar = {
            "schemaVersion": 1,
            "fields": [
                {"field": "requirements", "type": "required", "sourceFieldPath": "mod.attributes.requirements",
                 "value": [{"modId": 333, "versionRange": {"min": "1.2", "max": "2.0"}}]},
                {"field": "optionalDependencies", "type": "optional", "sourceFieldPath": "mod.attributes.optionalDependencies",
                 "value": [{"modId": 444, "optional": True}]},
            ],
        }
        record = {
            "id": "mod-ref", "name": "Source Mod",
            "archive": {"fileName": "source-123-456-1-0.zip"},
            "identifiers": {"nexusModId": "123", "nexusFileId": "456"},
            "source": {"kind": "nexus", "name": "nexus", "url": "https://www.nexusmods.com/skyrimspecialedition/mods/123"},
            "extensions": {"vortex": {"dependencyMetadata": sidecar}},
        }
        attributes = _mod_attributes(
            record, "skyrimse", 1_700_000_000_000, 0, storage_key="source-123-456-1-0",
            transfer_selection={"dependencies": True},
        )
        self.assertEqual(attributes["mvtbVortexDependencyMetadata"], sidecar)
        self.assertEqual(attributes["requirements"], sidecar["fields"][0]["value"])
        self.assertEqual(attributes["optionalDependencies"], sidecar["fields"][1]["value"])

    def test_vortex_dependency_sidecar_restores_all_512_supported_entries_not_first_256(self):
        sidecar = {
            "schemaVersion": 1,
            "fields": [
                {"field": "dependencies", "type": "required",
                 "sourceFieldPath": "mod.attributes.dependencies",
                 "value": [{"modId": index + 1, "versionRange": {"min": str(index)}}]}
                for index in range(300)
            ],
        }
        records = _vortex_dependency_field_records([{
            "attributes": {"mvtbVortexDependencyMetadata": sidecar}
        }])
        self.assertEqual(len(records), 300)
        self.assertEqual(records[0]["value"][0]["modId"], 1)
        self.assertEqual(records[-1]["value"][0]["modId"], 300)

    def test_existing_vortex_dependency_sidecar_does_not_duplicate_on_reexport(self):
        sidecar = {
            "schemaVersion": 1,
            "fields": [{"field": "dependencies", "type": "required",
                        "sourceFieldPath": "mod.attributes.dependencies", "value": [{"modId": 12}]}],
        }
        attributes = {"mvtbVortexDependencyMetadata": sidecar, "dependencies": [{"modId": 12}]}
        from mo2_vortex_bridge.vortex_files import _vortex_dependency_field_records
        records = _vortex_dependency_field_records([{"attributes": attributes}, attributes])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["value"], [{"modId": 12}])

    def test_dependency_selection_removes_new_vortex_dependency_sidecar(self):
        manifest = {
            "source": {"manager": "vortex"},
            "mods": [{
                "id": "mod", "name": "Mod", "vortexDependencyMetadata": {"fields": []},
                "extensions": {"vortex": {
                    "dependencyMetadata": {"fields": []},
                    "modAttributes": {"mvtbVortexDependencyMetadata": {"fields": []},
                                    "optionalDependencies": [{"modId": 5}]},
                }},
            }],
            "profiles": [], "extensions": {},
        }
        filtered = apply_manifest_selection(manifest, {"dependencies": False}, LOGGER)
        mod = filtered["mods"][0]
        self.assertNotIn("vortexDependencyMetadata", mod)
        vortex = mod["extensions"]["vortex"]
        self.assertNotIn("dependencyMetadata", vortex)
        self.assertNotIn("mvtbVortexDependencyMetadata", vortex["modAttributes"])
        self.assertNotIn("optionalDependencies", vortex["modAttributes"])

    def test_vortex_native_relationship_rules_are_preserved_separately_from_sort_order(self):
        rules = [
            {"type": "requires", "reference": {"id": "req-key", "customFileName": "Core"}},
            {"type": "incompatible", "reference": {"id": "bad-key", "customFileName": "Old Patch"}},
            {"type": "recommends", "reference": {"id": "recommend-key", "customFileName": "Recommended"}},
            {"type": "provides", "reference": {"id": "provides-key", "customFileName": "Replacement"}},
            {"type": "after", "reference": {"id": "sort-key"}},
        ]
        result = _vortex_rule_dependencies(rules)
        self.assertEqual([item["type"] for item in result],
                         ["required", "incompatible", "recommended", "provides"])
        self.assertEqual(result[0]["targetVortexModId"], "req-key")
        self.assertEqual(result[1]["targetName"], "Old Patch")
        self.assertEqual(result[2]["targetVortexModId"], "recommend-key")
        self.assertEqual(result[3]["targetVortexModId"], "provides-key")
        summaries = _vortex_rule_dependency_summaries(rules)
        self.assertEqual([item["type"] for item in summaries],
                         ["required", "incompatible", "recommended", "provides"])
        self.assertEqual(summaries[2]["rawRule"], rules[2])
        self.assertEqual(summaries[3]["rawRule"], rules[3])

    def test_companion_conversion_keeps_recommends_and_provides_semantics(self):
        recommended = _convert_dependency({"modId": 10, "type": "recommends"})
        provided = _convert_dependency({"modId": 11, "type": "provides"})
        conflict = _convert_dependency({"modId": 12, "type": "conflicts"})
        self.assertEqual(recommended["type"], "recommended")
        self.assertEqual(provided["type"], "provides")
        self.assertEqual(conflict["type"], "incompatible")

    def test_dependency_selection_removes_dependency_metadata_and_legacy_loot_payload_but_keeps_mod_rules(self):
        dependency_fields = {
            "dependencies": [{"id": "a"}],
            "requirements": [{"id": "b"}],
            "modDependencies": [{"id": "c"}],
            "modRequirements": [{"id": "d"}],
            "requiredMods": [{"id": "e"}],
            "required": [{"id": "f"}],
            "recommendedMods": [{"id": "g"}],
            "recommended": [{"id": "h"}],
            "suggestedMods": [{"id": "i"}],
            "suggestedDependencies": [{"id": "j"}],
            "optionalMods": [{"id": "k"}],
            "optionalDependencies": [{"id": "l"}],
            "optional": [{"id": "m"}],
            "incompatibleMods": [{"id": "n"}],
            "conflictingMods": [{"id": "o"}],
            "incompatible": [{"id": "p"}],
            "conflicts": [{"id": "q"}],
            "fileDependencies": [{"id": "r"}],
            "fileRequirements": [{"id": "s"}],
            "fileDependencyRequirements": [{"id": "t"}],
            "nexusFileRequirements": {"status": "fetched"},
            "nexusModPageRequirements": {"status": "fetched"},
            "versionDependencies": [{"id": "u"}],
            "dlcDependencies": [{"id": "v"}],
            "dependencyDefinitions": [{"id": "w"}],
            "dlcDependencyDefinitions": [{"id": "x"}],
            "mvtbVortexDependencyMetadata": {"fields": []},
            "mvtbNexusFileRequirements": {"status": "fetched"},
        }
        manifest = {
            "source": {"manager": "vortex"},
            "mods": [{
                "id": "mod", "name": "Mod",
                "vortexDependencyMetadata": {"fields": []},
                "nexusFileRequirements": {"status": "fetched"},
                "pluginMasterDependencies": [{"pluginFile": "Patch.esp"}],
                "extensions": {"vortex": {
                    "dependencyMetadata": {"fields": []},
                    "nexusFileRequirements": {"status": "fetched"},
                    "modAttributes": {
                        **dependency_fields,
                        "nestedMetadata": {"fileRequirements": [{"id": "nested"}]},
                    },
                    "downloadMetadata": {"modInfo": {"meta": {
                        "details": {"fileDependencies": [{"id": "download"}]}
                    }}},
                    "modRules": [{"type": "requires", "reference": {"id": "required-mod"}}],
                }},
            }],
            "profiles": [],
            "extensions": {"loot": {"userlist": {
                "plugins": [{"name": "Patch.esp", "req": ["Core.esm"], "after": ["Core.esm"]}],
                "groups": [{"name": "Late", "after": ["Default"]}],
            }}},
        }
        filtered = apply_manifest_selection(
            manifest, {"dependencies": False, "requires_recommends": True}, LOGGER,
        )
        mod = filtered["mods"][0]
        vortex = mod["extensions"]["vortex"]
        self.assertNotIn("vortexDependencyMetadata", mod)
        self.assertNotIn("nexusFileRequirements", mod)
        self.assertNotIn("nexusModPageRequirements", mod)
        self.assertNotIn("pluginMasterDependencies", mod)
        self.assertNotIn("dependencyMetadata", vortex)
        self.assertNotIn("nexusFileRequirements", vortex)
        for key in dependency_fields:
            self.assertNotIn(key, vortex["modAttributes"], key)
        self.assertNotIn("fileRequirements", vortex["modAttributes"]["nestedMetadata"])
        self.assertNotIn("fileDependencies", vortex["downloadMetadata"]["modInfo"]["meta"]["details"])
        self.assertEqual(vortex["modRules"], [{"type": "requires", "reference": {"id": "required-mod"}}])
        self.assertNotIn("loot", filtered["extensions"])

    def test_dependency_selection_removes_master_and_nexus_metadata(self):
        manifest = {
            "source": {"manager": "vortex"},
            "mods": [{
                "id": "patch", "name": "Patch", "dependencies": [{"modRef": "core"}],
                "pluginMasterDependencies": [{"pluginFile": "Patch.esp", "masters": ["Core.esm"]}],
                "nexusFileRequirements": {"status": "fetched"},
                "extensions": {"vortex": {"vortexRuleDependencies": [{"type": "required"}],
                                               "modRules": [{"type": "requires"}]}},
            }],
            "profiles": [], "extensions": {},
        }
        filtered = apply_manifest_selection(
            manifest, {"dependencies": False, "requires_recommends": True}, LOGGER,
        )
        mod = filtered["mods"][0]
        self.assertNotIn("pluginMasterDependencies", mod)
        self.assertNotIn("nexusFileRequirements", mod)
        self.assertIn("vortexRuleDependencies", mod["extensions"]["vortex"])
        self.assertEqual(mod["extensions"]["vortex"]["modRules"], [{"type": "requires"}])

    def test_mod_rule_selection_keeps_all_native_relationships_but_removes_order_rules(self):
        native_rules = [
            {"type": "requires", "reference": {"id": "required-mod"}},
            {"type": "incompatible", "reference": {"id": "incompatible-mod"}},
            {"type": "recommends", "reference": {"id": "recommended-mod"}},
            {"type": "provides", "reference": {"id": "provided-mod"}},
        ]
        order_rule = {"type": "before", "reference": {"id": "other"}}
        summaries = [
            {"type": "required"}, {"type": "incompatible"},
            {"type": "recommended"}, {"type": "provides"},
        ]
        manifest = {
            "source": {"manager": "vortex"},
            "mods": [{
                "id": "patch", "name": "Patch", "pluginMasterDependencies": [{"pluginFile": "Patch.esp"}],
                "extensions": {"vortex": {
                    "vortexRuleDependencies": summaries + [{"type": "load_after"}],
                    "modRules": native_rules + [order_rule],
                }},
            }],
            "profiles": [], "extensions": {},
        }
        filtered = apply_manifest_selection(
            manifest, {"mod_rules": False, "requires_recommends": True}, LOGGER,
        )
        mod = filtered["mods"][0]
        vortex = mod["extensions"]["vortex"]
        self.assertIn("pluginMasterDependencies", mod)
        self.assertEqual(vortex["vortexRuleDependencies"], summaries)
        self.assertEqual(vortex["modRules"], native_rules)


if __name__ == "__main__":
    unittest.main()
