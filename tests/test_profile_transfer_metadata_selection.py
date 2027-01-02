# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from copy import deepcopy
import configparser
import logging
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.companion import (
    EXPORT_FORMAT,
    _manifest_base,
    _native_fomod_plus_payload,
    _read_ini,
    _write_native_fomod_plus_meta_ini,
    apply_to_mo2,
    vortex_export_to_manifest,
)
from mo2_vortex_bridge.mod_matching import ModMatchingContext
from mo2_vortex_bridge.selection import apply_export_selection, apply_manifest_selection
from mo2_vortex_bridge.vortex_direct import (
    _prefilter_source_profile_entries_for_direct_transfer,
    _attach_download_metadata,
    _build_new_vortex_mod_record,
    _merge_selected_vortex_metadata,
)


LOGGER = logging.getLogger("test.profile-transfer-metadata-selection")
LOGGER.addHandler(logging.NullHandler())


class ProfileTransferMetadataSelectionTests(unittest.TestCase):
    def test_mo2_meta_ini_reader_uses_cp1252_fallback_and_preserves_partial_parse(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "meta.ini"
            path.write_bytes(
                b"[General]\nname=caf\xe9\n[Plugins]\nfomod%20plus\\fomod={\"steps\": []}\n"
                b"malformed trailing line without a section assignment\n"
            )
            parser = _read_ini(path)

            self.assertEqual(parser.get("General", "name"), "café")
            self.assertEqual(parser.get("Plugins", "fomod%20plus\\fomod"), '{"steps": []}')
            self.assertTrue(getattr(parser, "_mmt_parse_error", ""))

    def test_mmt_profile_relationship_features_roundtrip_and_selection_gate(self):
        relationship_feature = {
            "schemaVersion": 2,
            "collections": {
                "collection-42": {
                    "collectionId": "collection-42",
                    "collectionName": "Portable Collection",
                    "schemaVersion": 2,
                    "rules": [{
                        "type": "after", "variant": 1,
                        "sourceModRef": "portable-source-ref",
                        "targetModRef": "portable-target-ref",
                        "portableSourceReference": {"fileExpression": "Owner.7z", "version": "1.0"},
                        "portableTargetReference": {"fileExpression": "Target.7z", "version": "2.0"},
                    }],
                },
            },
        }
        raw_export = {
            "format": EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim Special Edition"},
            "profile": {
                "id": "vortex-profile-id", "name": "Portable Profile",
                "features": {
                    "mmtProfileRelationships": deepcopy(relationship_feature),
                    "local_saves": True,
                },
            },
            "activeOnly": True,
            "mods": [{
                "id": "vortex-owner", "name": "Owner", "enabled": True,
                "version": "1.0", "archiveName": "Owner.7z", "archiveFormat": "7z",
            }],
        }

        filtered_export = apply_export_selection(
            raw_export, {"mod_rules": False}, LOGGER,
        )
        self.assertNotIn(
            "mmtProfileRelationships", filtered_export["profile"]["features"],
        )
        self.assertTrue(filtered_export["profile"]["features"]["local_saves"])
        self.assertIn("mmtProfileRelationships", raw_export["profile"]["features"])

        selected_export = apply_export_selection(
            raw_export, {"mod_rules": True}, LOGGER,
        )
        manifest, _members = vortex_export_to_manifest(selected_export, LOGGER)
        profile_extension = manifest["profiles"][0]["extensions"]["vortex"]
        preserved_relationship_feature = profile_extension["features"]["mmtProfileRelationships"]
        preserved_rule = preserved_relationship_feature["collections"]["collection-42"]["rules"][0]
        self.assertEqual(preserved_relationship_feature["schemaVersion"], relationship_feature["schemaVersion"])
        self.assertEqual(preserved_rule["sourceModRef"], "portable-source-ref")
        self.assertEqual(preserved_rule["targetModRef"], "portable-target-ref")
        self.assertEqual(preserved_rule["portableTargetReference"]["fileExpression"], "Target.7z")
        self.assertEqual(preserved_rule["targetResolution"], "pending_mod_not_in_current_profile")
        self.assertEqual(preserved_relationship_feature["lastEndpointRebindSummary"]["pending"], 2)

        filtered_manifest = apply_manifest_selection(
            manifest, {"mod_rules": False}, LOGGER,
        )
        filtered_features = filtered_manifest["profiles"][0]["extensions"]["vortex"]["features"]
        self.assertNotIn("mmtProfileRelationships", filtered_features)
        self.assertTrue(filtered_features["local_saves"])

        selected_manifest = apply_manifest_selection(
            manifest, {"mod_rules": True}, LOGGER,
        )
        from mo2_vortex_bridge.interchange_schema import (
            ensure_interchange_schema_v2, project_interchange_schema_v2,
        )
        ensure_interchange_schema_v2(selected_manifest)
        projected = project_interchange_schema_v2(selected_manifest)
        projected_features = projected["profiles"][0]["extensions"]["vortex"]["features"]
        self.assertEqual(
            projected_features["mmtProfileRelationships"], preserved_relationship_feature,
        )
        self.assertTrue(projected_features["local_saves"])

    def test_mmt_profile_relationship_endpoints_rebind_by_unique_portable_file_identity(self):
        feature = {"mmtProfileRelationships": {
            "schemaVersion": 2,
            "collections": {"collection-1": {"rules": [{
                "type": "after", "sourceModRef": "old-source-ref", "targetModRef": "old-target-ref",
                "portableSourceReference": {
                    "fileExpression": "Owner-1", "fileMD5": "a" * 32,
                    "logicalFileName": "Owner-1.0.7z", "versionMatch": "1.0",
                },
                "portableTargetReference": {
                    "fileExpression": "Target-2", "fileMD5": "b" * 32,
                    "logicalFileName": "Target-2.0.7z", "versionMatch": "2.0",
                },
            }]}},
            "profileTransfers": {"transfer-1": {"rules": [{
                "type": "before", "sourceModRef": "old-source-ref", "targetModRef": "old-target-ref",
                "portableSourceReference": {
                    "fileExpression": "Owner-1", "fileMD5": "a" * 32,
                    "logicalFileName": "Owner-1.0.7z", "versionMatch": "1.0",
                },
                "portableTargetReference": {
                    "fileExpression": "Target-2", "fileMD5": "b" * 32,
                    "logicalFileName": "Target-2.0.7z", "versionMatch": "2.0",
                },
            }]}}
        }}
        exported, _members = vortex_export_to_manifest({
            "format": EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim"},
            "profile": {"id": "old-profile", "name": "Deferred Rules", "features": feature},
            "activeOnly": True,
            "mods": [
                {
                    "id": "source-owner", "name": "Owner", "enabled": True,
                    "version": "1.0", "archiveName": "Owner-1.0.7z", "archiveFormat": "7z",
                    "vortexAttributes": {
                        "fileName": "Owner-1.0.7z", "fileMD5": "a" * 32,
                        "logicalFileName": "Owner-1.0.7z", "version": "1.0",
                    },
                },
                {
                    "id": "target-owner", "name": "Target", "enabled": True,
                    "version": "2.0", "archiveName": "Target-2.0.7z", "archiveFormat": "7z",
                    "vortexAttributes": {
                        "fileName": "Target-2.0.7z", "fileMD5": "b" * 32,
                        "logicalFileName": "Target-2.0.7z", "version": "2.0",
                    },
                },
            ],
        }, LOGGER)
        profile_feature = exported["profiles"][0]["extensions"]["vortex"]["features"]["mmtProfileRelationships"]
        rule = profile_feature["collections"]["collection-1"]["rules"][0]
        exported_ids = {item["id"] for item in exported["mods"]}
        self.assertIn(rule["sourceModRef"], exported_ids)
        self.assertIn(rule["targetModRef"], exported_ids)
        self.assertEqual(rule["sourceResolution"], "rebound_by_exact_portable_reference")
        self.assertEqual(rule["targetResolution"], "rebound_by_exact_portable_reference")
        self.assertEqual(profile_feature["lastEndpointRebindSummary"]["rebound"], 4)
        transfer_rule = profile_feature["profileTransfers"]["transfer-1"]["rules"][0]
        self.assertEqual(transfer_rule["sourceModRef"], rule["sourceModRef"])
        self.assertEqual(transfer_rule["targetModRef"], rule["targetModRef"])
        self.assertEqual(transfer_rule["sourceResolution"], "rebound_by_exact_portable_reference")
        self.assertEqual(transfer_rule["targetResolution"], "rebound_by_exact_portable_reference")
        self.assertEqual(rule["portableTargetReference"]["fileMD5"], "b" * 32)

    def test_mmt_profile_relationship_endpoint_rebind_fails_closed_for_ambiguous_or_missing_targets(self):
        feature = {"mmtProfileRelationships": {
            "schemaVersion": 2,
            "collections": {"collection-1": {"rules": [{
                "type": "after", "sourceModRef": "old-source-ref", "targetModRef": "old-target-ref",
                "portableSourceReference": {"fileExpression": "Owner", "fileMD5": "a" * 32},
                "portableTargetReference": {"fileExpression": "Target", "fileMD5": "b" * 32},
            }, {
                "type": "before", "sourceModRef": "old-source-ref", "targetModRef": None,
                "portableSourceReference": {"fileExpression": "Owner", "fileMD5": "a" * 32},
                "portableTargetReference": {"fileExpression": "Missing", "fileMD5": "c" * 32},
            }]}}
        }}
        mods = [{
            "id": "source-current", "name": "Owner", "version": "1.0", "archive": {"fileName": "Owner.7z"},
            "extensions": {"vortex": {"modAttributes": {"fileName": "Owner.7z", "fileMD5": "a" * 32}}},
        }, {
            "id": "target-current-a", "name": "Target A", "version": "1.0", "archive": {"fileName": "Target.7z"},
            "extensions": {"vortex": {"modAttributes": {"fileName": "Target.7z", "fileMD5": "b" * 32}}},
        }, {
            "id": "target-current-b", "name": "Target B", "version": "1.0", "archive": {"fileName": "Target.7z"},
            "extensions": {"vortex": {"modAttributes": {"fileName": "Target.7z", "fileMD5": "b" * 32}}},
        }]
        from mo2_vortex_bridge.companion import _rebind_mmt_profile_relationship_endpoints
        rebound = _rebind_mmt_profile_relationship_endpoints(feature, mods, LOGGER)
        rules = rebound["mmtProfileRelationships"]["collections"]["collection-1"]["rules"]
        self.assertEqual(rules[0]["sourceModRef"], "source-current")
        self.assertEqual(rules[0]["targetModRef"], "old-target-ref")
        self.assertEqual(rules[0]["targetResolution"], "ambiguous_portable_reference")
        self.assertIsNone(rules[1]["targetModRef"])
        self.assertEqual(rules[1]["targetResolution"], "pending_mod_not_in_current_profile")
        self.assertEqual(rebound["mmtProfileRelationships"]["lastEndpointRebindSummary"]["ambiguous"], 1)
        self.assertEqual(rebound["mmtProfileRelationships"]["lastEndpointRebindSummary"]["pending"], 1)

    def test_requires_recommends_selection_filters_native_rules_in_manifest_and_collection(self):
        manifest = _manifest_base("skyrimse", "Skyrim", "vortex", "Source", "test")
        native_rules = [
            {"type": "requires", "source": {"fileExpression": "A"}, "reference": {"fileExpression": "B"}},
            {"type": "recommends", "source": {"fileExpression": "A"}, "reference": {"fileExpression": "C"}},
            {"type": "before", "source": {"fileExpression": "A"}, "reference": {"fileExpression": "D"}},
            {"type": "conflicts", "source": {"fileExpression": "A"}, "reference": {"fileExpression": "E"}},
        ]
        manifest["mods"] = [{
            "id": "a", "name": "A", "vortexRuleDependencies": [
                {"type": "required", "target": "B"},
                {"type": "recommended", "target": "C"},
                {"type": "provides", "target": "D"},
            ], "extensions": {"vortex": {
                "modRules": deepcopy(native_rules),
                "vortexRuleDependencies": [
                    {"type": "required", "target": "B"},
                    {"type": "recommended", "target": "C"},
                    {"type": "provides", "target": "D"},
                ],
            }},
        }]
        manifest["extensions"]["vortexCollection"] = {
            "nativeModRules": deepcopy(native_rules),
            "nativeCollection": {"info": {}, "mods": [], "modRules": deepcopy(native_rules)},
            "rules": [{"type": "requires", "reference": {"fileExpression": "A"}}],
        }

        filtered = apply_manifest_selection(
            manifest, {"requires_recommends": False}, LOGGER,
        )
        kept_types = [item["type"] for item in filtered["mods"][0]["extensions"]["vortex"]["modRules"]]
        self.assertEqual(kept_types, ["before", "conflicts"])
        self.assertEqual(
            [item["type"] for item in filtered["mods"][0]["vortexRuleDependencies"]],
            ["provides"],
        )
        self.assertEqual(
            [item["type"] for item in filtered["mods"][0]["extensions"]["vortex"]["vortexRuleDependencies"]],
            ["provides"],
        )
        collection_ext = filtered["extensions"]["vortexCollection"]
        self.assertEqual([item["type"] for item in collection_ext["nativeModRules"]], ["before", "conflicts"])
        self.assertEqual([item["type"] for item in collection_ext["nativeCollection"]["modRules"]], ["before", "conflicts"])
        # Membership requires are deliberately not native relationship rules.
        self.assertEqual(len(collection_ext["rules"]), 1)

    def test_requires_recommends_selection_preserves_native_rules_when_enabled(self):
        manifest = _manifest_base("skyrimse", "Skyrim", "vortex", "Source", "test")
        manifest["extensions"]["vortexCollection"] = {
            "nativeModRules": [
                {"type": "requires", "source": {"fileExpression": "A"}, "reference": {"fileExpression": "B"}},
                {"type": "recommends", "source": {"fileExpression": "A"}, "reference": {"fileExpression": "C"}},
            ]
        }
        filtered = apply_manifest_selection(manifest, {"requires_recommends": True}, LOGGER)
        self.assertEqual(
            [item["type"] for item in filtered["extensions"]["vortexCollection"]["nativeModRules"]],
            ["requires", "recommends"],
        )

    def test_vortex_export_requires_recommends_selection_filters_mod_rules(self):
        source_export = {
            "format": EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim"},
            "profile": {"id": "source", "name": "Source"},
            "activeOnly": True,
            "mods": [{
                "id": "a", "name": "A", "enabled": True,
                "modRules": [
                    {"type": "requires", "reference": {"fileExpression": "B"}},
                    {"type": "recommends", "reference": {"fileExpression": "C"}},
                    {"type": "before", "reference": {"fileExpression": "D"}},
                ],
            }],
            "settings": {
                "conflictRules": [{"source": "A", "target": "B"}],
                "loadOrderRules": [{"before": "A", "after": "B"}],
                "iniTweaks": ["Skyrim.ini"], "loadorderTxt": "A.esp\n",
            },
        }
        filtered = apply_export_selection(source_export, {
            "requires_recommends": False, "mod_rules": False,
            "plugin_order": False, "game_settings": False,
        }, LOGGER)
        self.assertEqual(
            [item["type"] for item in filtered["mods"][0]["modRules"]], [],
        )
        self.assertEqual(filtered["settings"]["conflictRules"], [])
        self.assertEqual(filtered["settings"]["loadOrderRules"], [])
        self.assertEqual(filtered["settings"]["iniTweaks"], [])
        self.assertNotIn("loadorderTxt", filtered["settings"])

    def _all_metadata_off(self):
        return {
            "mod_name": False,
            "archive": False,
            "identifiers": False,
            "version": False,
            "categories": False,
            "mod_type": False,
            "source": False,
            "fomod": False,
        }

    def test_vortex_export_private_match_identity_obeys_metadata_selection(self):
        source_export = {
            "format": EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim Special Edition"},
            "profile": {"id": "source-profile", "name": "Source"},
            "activeOnly": True,
            "mods": [{
                "id": "source-vortex-key",
                "name": "Original Display Name",
                "enabled": True,
                "version": "4.2.1",
                "archiveName": "Original-Display-Name-123-456-4.2.1.7z",
                "archiveFormat": "7z",
                "nexusModId": "123",
                "nexusFileId": "456",
            }],
        }
        selection = self._all_metadata_off()
        selection.update({"version": True})
        filtered = apply_export_selection(
            source_export, selection, LOGGER,
            preserve_matching_identity=True,
        )
        manifest, _members = vortex_export_to_manifest(filtered, LOGGER)
        mod = manifest["mods"][0]

        self.assertEqual(mod["name"], "Vortex Mod 1")
        self.assertEqual(mod["version"], "4.2.1")
        self.assertIsNone(mod["archive"])
        self.assertIsNone(mod["identifiers"]["nexusModId"])
        self.assertEqual(
            mod["extensions"]["transferBridge"]["matchingIdentity"],
            {"version": "4.2.1"},
        )
        self.assertEqual(
            mod["extensions"]["transferBridge"]["matchingSelection"]["mod_name"],
            False,
        )

        # The checked Version field can still be used by configured matching,
        # but the unchecked Mod Name field (including the generated placeholder)
        # must not participate.
        context = ModMatchingContext([["version"]], LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"destination-key": {"attributes": {
            "customFileName": "Original Display Name",
            "modName": "Original Display Name",
            "version": "4.2.1",
        }}})
        found = context.find_candidates(mod, configured_rules_only=True)
        self.assertEqual([key for key, _value in found], ["destination-key"])
        self.assertFalse(context.last_source_matching_fields["name"]["available"])
        self.assertEqual(context.last_source_matching_fields["version"]["value"], "4.2.1")
        name_context = ModMatchingContext([["name"]], LOGGER, game_id="skyrimse")
        name_context.add_vortex_targets({"destination-key": {"attributes": {
            "customFileName": "Vortex Mod source-vortex-key",
        }}})
        self.assertEqual(name_context.find_candidates(mod, configured_rules_only=True), [])

    def test_manifest_filter_captures_identity_before_clearing_source_metadata(self):
        manifest = _manifest_base("skyrimse", "Skyrim", "mo2", "Source", "test")
        manifest["mods"] = [{
            "id": "mo2-source-ref",
            "name": "Target Mod [v2.0]",
            "version": "2.0",
            "archive": {"fileName": "Target-Mod-123-456-2.0.7z", "format": "7z"},
            "identifiers": {"nexusModId": "123", "nexusFileId": "456", "other": {}},
            "categories": [{"id": "10", "name": "Body", "path": [{"name": "Body"}]}],
            "modType": "custom-type",
            "source": {"kind": "nexus", "name": "Nexus", "url": "https://nexusmods.com/mods/123"},
            "fomod": {"selectionState": "known"},
        }]
        selection = self._all_metadata_off()
        selection["archive"] = True
        filtered = apply_manifest_selection(
            manifest, selection, LOGGER,
            preserve_matching_identity=True,
        )
        record = filtered["mods"][0]
        identity = record["extensions"]["transferBridge"]["matchingIdentity"]
        self.assertEqual(identity, {
            "archive_filename": "Target-Mod-123-456-2.0.7z",
            "archive_format": "7z",
        })
        self.assertEqual(record["archive"]["fileName"], "Target-Mod-123-456-2.0.7z")
        self.assertEqual(record["categories"], [])
        self.assertIsNone(record["modType"])
        self.assertIsNone(record["source"])
        self.assertIsNone(record["fomod"])

        context = ModMatchingContext([["archive_filename"]], LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"target": {"attributes": {
            "fileName": "Target-Mod-123-456-2.0.7z",
        }}})
        found = context.find_candidates(record, configured_rules_only=True)
        self.assertEqual([key for key, _value in found], ["target"])
        self.assertFalse(context.last_source_matching_fields["name"]["available"])

    def test_identifiers_checkbox_disables_vortex_source_key_identity_matching(self):
        manifest = _manifest_base("skyrimse", "Skyrim", "vortex", "Source", "test")
        manifest["mods"] = [{
            "id": "source-ref", "name": "Generated Name",
            "identifiers": {"nexusModId": None, "nexusFileId": None, "other": {}},
            "extensions": {"vortex": {"vortexModKey": "source-instance-key"}},
        }]
        selection = self._all_metadata_off()
        selection["mod_name"] = True
        filtered = apply_manifest_selection(
            manifest, selection, LOGGER, preserve_matching_identity=True,
        )
        context = ModMatchingContext([], LOGGER, game_id="skyrimse")
        context.add_vortex_targets({"source-instance-key": {
            "id": "source-instance-key",
            "attributes": {"name": "source-instance-key", "customFileName": "Generated Name"},
        }})
        self.assertEqual(context.find_candidates(filtered["mods"][0]), [])
        self.assertNotIn("vortex_mod_id", context.last_source_matching_fields)


    def test_transfer_deactivated_mods_is_opt_in_for_export_and_profile_membership(self):
        from mo2_vortex_bridge.selection import DEFAULT_SELECTION, SELECTION_UI_GROUPS, normalize_selection

        self.assertFalse(DEFAULT_SELECTION["transfer_deactivated_mods"])
        self.assertFalse(normalize_selection(None)["transfer_deactivated_mods"])
        profile_keys = next(keys for group, keys in SELECTION_UI_GROUPS if group == "profile_rules")
        self.assertLess(profile_keys.index("transfer_deactivated_mods"), profile_keys.index("dependencies"))

        export = {
            "format": EXPORT_FORMAT,
            "mods": [
                {"id": "active", "name": "Active Mod", "enabled": True},
                {"id": "disabled", "name": "Disabled Mod", "enabled": False},
            ],
        }
        default_export = apply_export_selection(export, None, LOGGER)
        self.assertEqual([item["id"] for item in default_export["mods"]], ["active"])
        self.assertFalse(default_export["transferSelection"]["transfer_deactivated_mods"])
        opted_in_export = apply_export_selection(
            export, {"transfer_deactivated_mods": True}, LOGGER,
        )
        self.assertEqual([item["id"] for item in opted_in_export["mods"]], ["active", "disabled"])
        self.assertTrue(opted_in_export["transferSelection"]["transfer_deactivated_mods"])

        manifest = _manifest_base("skyrimse", "Skyrim", "mo2", "Source", "test")
        manifest["mods"] = [
            {"id": "active", "name": "Active Mod"},
            {"id": "disabled", "name": "Disabled Mod"},
        ]
        manifest["profiles"] = [{"id": "source", "name": "Source", "mods": [
            {"modRef": "active", "enabled": True, "priority": 0},
            {"modRef": "disabled", "enabled": False, "priority": 1},
        ]}]
        default_manifest = apply_manifest_selection(manifest, None, LOGGER)
        self.assertEqual([row["modRef"] for row in default_manifest["profiles"][0]["mods"]], ["active"])
        opted_in_manifest = apply_manifest_selection(
            manifest, {"transfer_deactivated_mods": True}, LOGGER,
        )
        self.assertEqual(
            [(row["modRef"], row["enabled"]) for row in opted_in_manifest["profiles"][0]["mods"]],
            [("active", True), ("disabled", False)],
        )

        activation_omitted = apply_manifest_selection(
            manifest,
            {"transfer_deactivated_mods": True, "mod_status": False},
            LOGGER,
        )
        from mo2_vortex_bridge.selection import include_profile_member
        preserved_disabled = activation_omitted["profiles"][0]["mods"][1]
        self.assertIsNone(preserved_disabled["enabled"])
        self.assertFalse(preserved_disabled["sourceEnabled"])
        self.assertTrue(include_profile_member(
            preserved_disabled, transfer_deactivated=True,
        ))
        self.assertFalse(include_profile_member(
            preserved_disabled, transfer_deactivated=False,
        ))

    def test_direct_transfer_prefilter_respects_transfer_deactivated_mods(self):
        manifest = {"profiles": [{"id": "source", "mods": [
            {"modRef": "active", "enabled": True},
            {"modRef": "disabled", "enabled": False},
            None,
        ]}]}
        default_stats = _prefilter_source_profile_entries_for_direct_transfer(
            manifest, None, LOGGER,
        )
        self.assertEqual([item["modRef"] for item in manifest["profiles"][0]["mods"]], ["active"])
        self.assertEqual(default_stats["disabledExcluded"], 1)
        self.assertEqual(default_stats["malformedExcluded"], 1)

        manifest["profiles"][0]["mods"] = [
            {"modRef": "active", "enabled": True},
            {"modRef": "disabled", "enabled": False},
        ]
        opted_in_stats = _prefilter_source_profile_entries_for_direct_transfer(
            manifest, {"transfer_deactivated_mods": True}, LOGGER,
        )
        self.assertEqual(
            [(item["modRef"], item["enabled"]) for item in manifest["profiles"][0]["mods"]],
            [("active", True), ("disabled", False)],
        )
        self.assertEqual(opted_in_stats["disabledExcluded"], 0)

        manifest["profiles"][0]["mods"] = [
            {"modRef": "active", "enabled": True},
            {"modRef": "disabled", "enabled": False},
        ]
        manifest["extensions"] = {"transferSelection": {"transfer_deactivated_mods": True}}
        saved_selection_stats = _prefilter_source_profile_entries_for_direct_transfer(
            manifest, None, LOGGER,
        )
        self.assertEqual(saved_selection_stats["disabledExcluded"], 0)
        self.assertEqual(len(manifest["profiles"][0]["mods"]), 2)

    def test_profile_rule_plugin_and_game_setting_switches_filter_settings_payloads(self):
        manifest = _manifest_base("skyrimse", "Skyrim", "mo2", "Source", "test")
        manifest["profiles"] = [{
            "id": "source", "name": "Source", "mods": [], "pluginOrder": ["A.esp"],
            "settings": {
                "conflictRules": [{"source": "A", "target": "B"}],
                "loadOrderRules": [{"before": "A", "after": "B"}],
                "iniTweaks": ["Skyrim.ini"], "loadorderTxt": "A.esp\n",
            },
        }]
        filtered = apply_manifest_selection(manifest, {
            "mod_rules": False, "plugin_order": False, "game_settings": False,
        }, LOGGER)
        profile = filtered["profiles"][0]
        self.assertEqual(profile["settings"]["conflictRules"], [])
        self.assertEqual(profile["settings"]["loadOrderRules"], [])
        self.assertEqual(profile["settings"]["iniTweaks"], [])
        self.assertNotIn("loadorderTxt", profile["settings"])
        self.assertEqual(profile["pluginOrder"], [])

    def test_collection_recommendations_are_not_classified_as_deactivated_profile_mods(self):
        from mo2_vortex_bridge.selection import include_profile_member, is_deactivated_profile_member

        active = {"modRef": "active", "enabled": True}
        disabled = {"modRef": "disabled", "enabled": False}
        synthetic_profile_rule = {
            "modRef": "disabled-profile-member", "enabled": False,
            "collectionRuleIndex": 1, "collectionRuleType": "requires",
            "collectionRuleIgnored": False,
        }
        recommendation = {
            "modRef": "recommendation", "enabled": False,
            "collectionRuleIndex": 2, "collectionRuleType": "recommends",
        }
        ignored_rule = {
            "modRef": "ignored", "enabled": False,
            "collectionRuleIndex": 3, "collectionRuleType": "requires",
            "collectionRuleIgnored": True,
        }

        self.assertTrue(is_deactivated_profile_member(disabled))
        self.assertTrue(is_deactivated_profile_member(synthetic_profile_rule))
        self.assertFalse(is_deactivated_profile_member(recommendation))
        self.assertFalse(is_deactivated_profile_member(ignored_rule))
        self.assertTrue(include_profile_member(active))
        self.assertFalse(include_profile_member(disabled))
        self.assertTrue(include_profile_member(recommendation))
        self.assertTrue(include_profile_member(ignored_rule))
        self.assertTrue(include_profile_member(
            synthetic_profile_rule, transfer_deactivated=True,
        ))
        self.assertFalse(include_profile_member(
            synthetic_profile_rule, transfer_deactivated=False,
        ))

    def test_vortex_existing_mod_preserves_every_unchecked_metadata_group(self):
        existing = {
            "id": "target-key", "type": "target-type", "state": "installed",
            "installationPath": "target-key", "rules": [],
            "fileOverrides": [{"fileName": "existing.nif", "winner": True}],
            "attributes": {
                "name": "target-key", "modName": "Existing Name", "customFileName": "Existing Name",
                "logicalFileName": "Existing Logical", "fileName": "Existing.7z",
                "fileMD5": "old-md5", "fileSize": 100,
                "modId": 10, "fileId": 20, "newestFileId": 20,
                "version": "1.0", "source": "nexus", "homepage": "https://old.invalid",
                "url": "https://old.invalid", "category": "old-category",
                "installerChoices": {"old": True},
            },
        }
        source = {
            "id": "source-ref", "name": "New Name", "version": "9.0",
            "archive": {"fileName": "New.7z", "format": "7z", "fileMD5": "new-md5", "sizeBytes": 900},
            "identifiers": {"nexusModId": "99", "nexusFileId": "88", "other": {}},
            "categories": [{"id": "new-category", "name": "New Category"}],
            "modType": "source-type",
            "source": {"kind": "website", "name": "Website", "url": "https://new.invalid"},
            "fomod": {"selectionState": "known", "rawVortexChoices": {"new": True}},
            "fileOverrides": [{"fileName": "new.nif", "winner": False}],
            "extensions": {"vortex": {
                "modTypeId": "source-type",
                "fileOverrides": [{"fileName": "new.nif", "winner": False}],
            }},
        }
        selection = self._all_metadata_off()
        selection["mod_rules"] = False
        merged = _merge_selected_vortex_metadata(
            existing, source, "skyrimse", 1_700_000_000_000, "target-key", selection,
        )
        attrs = merged["attributes"]
        for field in (
            "modName", "customFileName", "logicalFileName", "fileName", "fileMD5", "fileSize",
            "modId", "fileId", "newestFileId", "version", "source", "homepage", "url",
            "category", "installerChoices",
        ):
            self.assertEqual(attrs.get(field), existing["attributes"].get(field), field)
        self.assertEqual(merged["type"], "target-type")
        self.assertEqual(merged["fileOverrides"], existing["fileOverrides"])

    def test_new_vortex_mod_does_not_receive_unchecked_metadata(self):
        source = {
            "id": "source-ref", "name": "New Name", "version": "9.0",
            "archive": {"fileName": "New.7z", "format": "7z", "fileMD5": "new-md5", "sizeBytes": 900},
            "identifiers": {"nexusModId": "99", "nexusFileId": "88", "other": {}},
            "categories": [{"id": "new-category", "name": "New Category"}],
            "modType": "source-type",
            "source": {"kind": "website", "name": "Website", "url": "https://new.invalid"},
            "fomod": {"selectionState": "known", "rawVortexChoices": {"new": True}},
            "fileOverrides": [{"fileName": "new.nif", "winner": False}],
            "extensions": {"vortex": {"modTypeId": "source-type"}},
        }
        selection = self._all_metadata_off()
        selection["mod_rules"] = False
        result = _build_new_vortex_mod_record(
            source, "destination-generated-key", "skyrimse", 1_700_000_000_000, 900, selection,
        )
        attrs = result["attributes"]
        for field in (
            "modName", "customFileName", "logicalFileName", "fileName", "fileMD5", "fileSize",
            "modId", "fileId", "newestFileId", "version", "source", "homepage", "url",
            "category", "installerChoices",
        ):
            self.assertNotIn(field, attrs, field)
        self.assertEqual(result["type"], "")
        self.assertEqual(result["fileOverrides"], [])
        self.assertEqual(attrs["name"], "destination-generated-key")

    def test_archive_checkbox_prevents_vortex_download_row_creation(self):
        source = {
            "id": "source-ref", "name": "Mod", "archive": {"fileName": "Mod.7z"},
            "extensions": {"vortex": {"downloadMetadata": {"localPath": "Mod.7z"}}},
        }
        new_downloads = {}
        result = _attach_download_metadata(
            source, "target-key", "skyrimse", 1_700_000_000_000,
            {}, new_downloads, set(), LOGGER,
            transfer_selection={"archive": False},
        )
        self.assertIsNone(result)
        self.assertEqual(new_downloads, {})

    def test_mo2_target_writer_respects_all_metadata_checkboxes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            target = mods_dir / "Target Mod"
            target.mkdir(parents=True)
            target_ini = target / "meta.ini"
            target_ini.write_text(
                "[General]\nname=Target Mod\nversion=1.0\ncategory=7\n"
                "installationFile=Old.7z\nmodid=12\nrepository=Nexus\n"
                "url=https://old.invalid\nhasCustomURL=true\n\n"
                "[Bridge Metadata]\nsourceFolderName=Old Name\narchiveName=Old.7z\n"
                "nexusModId=12\nnexusFileId=34\nversion=1.0\ncategoryId=7\n"
                "categoryName=Old Category\nmodTypeId=old-type\nsourceName=old\n"
                "sourceUrl=https://old.invalid\nfomodSelectionsJson={\"old\":true}\n",
                encoding="utf-8",
            )
            manifest = _manifest_base("skyrimse", "Skyrim", "vortex", "Source", "test")
            manifest["mods"] = [{
                "id": "source-ref", "name": "New Name", "version": "9.0",
                "archive": {"fileName": "New.7z", "format": "7z"},
                "identifiers": {"nexusModId": "99", "nexusFileId": "88", "other": {}},
                "categories": [{"id": "new-cat", "name": "New Category", "path": [{"name": "New Category"}]}],
                "modType": "new-type",
                "source": {"kind": "website", "name": "Website", "url": "https://new.invalid"},
                "fomod": {"selectionState": "known", "choices": {"new": True}},
                "dependencies": [{"name": "Required Mod"}],
                "extensions": {"vortex": {
                    "modTypeId": "new-type", "modRules": [{"type": "before"}],
                    "modAttributes": {"customFileName": "New Name", "modName": "New Name"},
                    "downloadMetadata": {"modInfo": {"meta": {"fileVersion": "9.0"}}},
                    "fileOverrides": [{"fileName": "new.nif"}],
                    "profileModState": {"enabled": True},
                }},
            }]
            selection = self._all_metadata_off()
            selection.update({"dependencies": False, "mod_rules": False, "mod_status": False})
            filtered = apply_manifest_selection(
                manifest, selection, LOGGER, preserve_matching_identity=True,
            )
            apply_to_mo2(
                root / "unused.mvtb", mods_dir, True, True, LOGGER,
                bundle_data=(filtered, {}),
                precomputed_target_by_mod_ref={"source-ref": target},
            )

            ini = configparser.ConfigParser(interpolation=None)
            ini.optionxform = str.lower
            ini.read(target_ini, encoding="utf-8")
            general = ini["General"]
            custom = ini["Bridge Metadata"]
            self.assertEqual(general.get("version"), "1.0")
            self.assertEqual(general.get("category"), "7")
            self.assertEqual(general.get("installationfile"), "Old.7z")
            self.assertEqual(general.get("modid"), "12")
            self.assertEqual(general.get("url"), "https://old.invalid")
            self.assertEqual(custom.get("sourcefoldername"), "Old Name")
            self.assertEqual(custom.get("archivename"), "Old.7z")
            self.assertEqual(custom.get("nexusmodid"), "12")
            self.assertEqual(custom.get("nexusfileid"), "34")
            self.assertEqual(custom.get("version"), "1.0")
            self.assertEqual(custom.get("categoryname"), "Old Category")
            self.assertEqual(custom.get("modtypeid"), "old-type")
            self.assertEqual(custom.get("sourcename"), "old")
            self.assertEqual(custom.get("sourceurl"), "https://old.invalid")
            self.assertEqual(custom.get("fomodselectionsjson"), r'"{\"old\":true}"')

    def test_mo2_writer_does_not_stamp_source_fomod_choices_on_unknown_legacy_target(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            target = mods_dir / "Target Mod"
            target.mkdir(parents=True)
            target_ini = target / "meta.ini"
            target_ini.write_text(
                "[General]\nname=Target Mod\n\n[Bridge Metadata]\nfomodSelectionsJson={\"old\":true}\n",
                encoding="utf-8",
            )
            manifest = _manifest_base("skyrimse", "Skyrim", "vortex", "Source", "test")
            manifest["mods"] = [{
                "id": "source-ref", "name": "Source Mod", "version": "1.0",
                "archive": {"fileName": "Source.7z"},
                "identifiers": {"nexusModId": "99", "nexusFileId": "88"},
                "fomod": {
                    "installerType": "fomod", "selectionState": "known",
                    "selections": [{"stepName": "Main", "groupName": "Options", "selectedPlugins": ["High"]}],
                },
            }]
            selection = self._all_metadata_off()
            selection["fomod"] = True
            filtered = apply_manifest_selection(
                manifest, selection, LOGGER, preserve_matching_identity=True,
            )
            apply_to_mo2(
                root / "unused.mvtb", mods_dir, True, True, LOGGER,
                bundle_data=(filtered, {}),
                precomputed_target_by_mod_ref={"source-ref": target},
                skip_fomod_refs={"source-ref"},
            )

            ini = configparser.ConfigParser(interpolation=None)
            ini.optionxform = str.lower
            ini.read(target_ini, encoding="utf-8")
            self.assertEqual(ini["Bridge Metadata"].get("fomodSelectionsJson"), r'"{\"old\":true}"')

    def test_mo2_writer_sanitizes_raw_vortex_sidecar_against_checkbox_selection(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            target = mods_dir / "Target Mod"
            target.mkdir(parents=True)
            (target / "meta.ini").write_text("[General]\nname=Target Mod\n", encoding="utf-8")
            manifest = _manifest_base("skyrimse", "Skyrim", "vortex", "Source", "test")
            manifest["extensions"]["transferSelection"] = self._all_metadata_off()
            manifest["mods"] = [{
                "id": "source-ref", "name": "Synthetic Source Name", "version": "9.0",
                "archive": {"fileName": "New.7z", "format": "7z"},
                "identifiers": {"nexusModId": "99", "nexusFileId": "88", "other": {}},
                "categories": [{"id": "new-cat", "name": "New Category"}],
                "modType": "new-type",
                "source": {"kind": "website", "name": "Website", "url": "https://new.invalid"},
                "extensions": {"vortex": {
                    "vortexModKey": "source-instance-key", "archiveId": "source-archive-id",
                    "modAttributes": {
                        "name": "source-instance-key", "modName": "Synthetic Source Name",
                        "customFileName": "Synthetic Source Name", "logicalFileName": "Synthetic Source Name",
                        "fileName": "New.7z", "fileMD5": "new-md5", "fileSize": 900,
                        "modId": 99, "fileId": 88, "newestFileId": 88, "version": "9.0",
                        "source": "website", "homepage": "https://new.invalid",
                        "url": "https://new.invalid", "category": "new-cat",
                        "installerChoices": {"new": True},
                    },
                    "downloadMetadata": {"modInfo": {"meta": {
                        "fileVersion": "9.0", "sourceURI": "nxm://skyrimse/mods/99/files/88",
                        "details": {"modId": 99, "fileId": 88, "category": "new-cat",
                                    "homepage": "https://new.invalid"},
                    }}},
                }},
            }]
            apply_to_mo2(
                root / "unused.mvtb", mods_dir, True, True, LOGGER,
                bundle_data=(manifest, {}),
                precomputed_target_by_mod_ref={"source-ref": target},
            )
            ini = configparser.ConfigParser(interpolation=None)
            ini.optionxform = str.lower
            ini.read(target / "meta.ini", encoding="utf-8")
            custom = ini["Bridge Metadata"]
            self.assertEqual(custom.get("vortexmodkey", ""), "")
            self.assertEqual(custom.get("vortexmodattributesjson", ""), "")
            self.assertEqual(custom.get("vortexdownloadmetadatajson", ""), "")
            self.assertEqual(custom.get("vortexarchiveid", ""), "")



if __name__ == "__main__":
    unittest.main()
    def test_native_fomod_plus_payload_preserves_only_explicit_deselections(self):
        record = {
            "installerType": "fomod", "selectionState": "known",
            "selections": [
                {"stepName": "Main", "groupName": "Body", "selectedPlugins": ["Curvy"],
                 "deselectedPlugins": ["Slim", "Vanilla"], "selectionFieldsComplete": True},
                {"stepName": "Main", "groupName": "Hidden", "selectedPlugins": [],
                 "visibility": False, "resolutionState": "not_applicable_hidden"},
            ],
        }
        payload = _native_fomod_plus_payload(record)
        self.assertEqual(payload, {"steps": [{"name": "Main", "groups": [
            {"name": "Body", "plugins": ["Curvy"], "deselected": []},
        ]}]})

        record["selections"][0]["explicitlyDeselectedPlugins"] = ["Slim"]
        payload = _native_fomod_plus_payload(record)
        self.assertEqual(payload["steps"][0]["groups"][0]["deselected"], ["Slim"])

    def test_native_fomod_plus_payload_preserves_raw_upstream_explicit_deselections(self):
        raw = {"steps": [{"name": "Main", "groups": [
            {"name": "Body", "plugins": ["Curvy"], "deselected": ["Slim"]},
        ]}]}
        record = {
            "installerType": "fomod", "selectionState": "known",
            "selectionSource": "fomod_plus_meta_ini", "rawMO2Selection": raw,
            "selections": [{"stepName": "Main", "groupName": "Body", "selectedPlugins": ["Curvy"]}],
        }
        self.assertEqual(_native_fomod_plus_payload(record), raw)

    def test_native_fomod_plus_payload_refuses_partial_or_ambiguous_records(self):
        for record in (
            {"selectionState": "partial", "selections": [{"stepName": "Main", "groupName": "A", "selectedPlugins": []}]},
            {"selectionState": "known", "selections": [{"stepName": "Main", "groupName": "A", "selectedPlugins": [], "groupIdentityAmbiguous": True}]},
            {"selectionState": "unknown", "selections": [{"stepName": "Main", "groupName": "A", "selectedPlugins": []}]},
        ):
            self.assertIsNone(_native_fomod_plus_payload(record))

    def test_mo2_writer_writes_and_validates_native_fomod_plus_record(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            target = mods_dir / "Target Mod"
            target.mkdir(parents=True)
            target_ini = target / "meta.ini"
            target_ini.write_text(
                "[General]\nname=Target Mod\n\n[Bridge Metadata]\nsourceFolderName=Keep Me\n",
                encoding="utf-8",
            )
            manifest = _manifest_base("skyrimse", "Skyrim", "vortex", "Source", "test")
            manifest["mods"] = [{
                "id": "source-ref", "name": "Source Mod", "version": "1.0",
                "archive": {"fileName": "Source.7z"},
                "identifiers": {"nexusModId": "99", "nexusFileId": "88"},
                "fomod": {
                    "installerType": "fomod", "selectionState": "known",
                    "selections": [
                        {"stepName": "Main", "groupName": "Body", "selectedPlugins": ["Curvy"],
                         "deselectedPlugins": ["Slim"], "selectionFieldsComplete": True},
                        {"stepName": "Main", "groupName": "Hidden", "selectedPlugins": [],
                         "visibility": False, "resolutionState": "not_applicable_hidden"},
                    ],
                },
            }]
            selection = self._all_metadata_off()
            selection["fomod"] = True
            filtered = apply_manifest_selection(manifest, selection, LOGGER, preserve_matching_identity=True)
            apply_to_mo2(
                root / "unused.mvtb", mods_dir, False, True, LOGGER,
                bundle_data=(filtered, {}),
                precomputed_target_by_mod_ref={"source-ref": target},
            )
            ini = configparser.ConfigParser(interpolation=None)
            ini.optionxform = str.lower
            ini.read(target_ini, encoding="utf-8")
            raw = __import__("json").loads(ini["Plugins"]["fomod%20plus\\fomod"])
            self.assertEqual(raw, {"steps": [{"name": "Main", "groups": [
                {"name": "Body", "plugins": ["Curvy"], "deselected": []},
            ]}]})
            self.assertEqual(ini["Bridge Metadata"].get("sourcefoldername"), "Keep Me")

    def test_mo2_writer_preserves_existing_partial_native_fomod_plus_record(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            target = mods_dir / "Target Mod"
            target.mkdir(parents=True)
            existing = {"steps": [{"name": "Main", "groups": [
                {"name": "Body", "plugins": ["Curvy"]},
            ]}]}
            target_ini = target / "meta.ini"
            target_ini.write_text(
                "[General]\nname=Target Mod\n\n[Plugins]\nfomod%20plus\\fomod="
                + __import__("json").dumps(existing) + "\n",
                encoding="utf-8",
            )
            manifest = _manifest_base("skyrimse", "Skyrim", "vortex", "Source", "test")
            manifest["mods"] = [{
                "id": "source-ref", "name": "Source Mod", "version": "1.0",
                "archive": {"fileName": "Source.7z"},
                "identifiers": {"nexusModId": "99", "nexusFileId": "88"},
                "fomod": {"installerType": "fomod", "selectionState": "known", "selections": [
                    {"stepName": "Main", "groupName": "Body", "selectedPlugins": ["Vanilla"]},
                ]},
            }]
            selection = self._all_metadata_off()
            selection["fomod"] = True
            filtered = apply_manifest_selection(manifest, selection, LOGGER, preserve_matching_identity=True)
            apply_to_mo2(
                root / "unused.mvtb", mods_dir, False, True, LOGGER,
                bundle_data=(filtered, {}),
                precomputed_target_by_mod_ref={"source-ref": target},
            )
            ini = configparser.ConfigParser(interpolation=None)
            ini.optionxform = str.lower
            ini.read(target_ini, encoding="utf-8")
            self.assertEqual(__import__("json").loads(ini["Plugins"]["fomod%20plus\\fomod"]), existing)



class NativeFomodPlusSourceWriteBackTests(unittest.TestCase):
    def test_source_writeback_creates_native_record_and_preserves_cp1252_text(self):
        with tempfile.TemporaryDirectory() as temp:
            mod_dir = Path(temp) / "Example Mod"
            mod_dir.mkdir()
            meta_ini = mod_dir / "meta.ini"
            meta_ini.write_bytes(b"[General]\nname=Caf\xe9\n[Bridge Metadata]\nkeep=preserve\n")
            snapshot = meta_ini.read_bytes()
            record = {
                "installerType": "fomod", "selectionState": "known",
                "selections": [{
                    "stepName": "Main", "groupName": "Body", "selectedPlugins": ["Curvy"],
                    "deselectedPlugins": ["Slim", "Vanilla"], "selectionFieldsComplete": True,
                }],
            }
            result = _write_native_fomod_plus_meta_ini(
                meta_ini, record, LOGGER,
                expected_exists=True,
                expected_sha256=__import__("hashlib").sha256(snapshot).hexdigest(),
            )
            self.assertEqual(result["status"], "written")
            decoded = meta_ini.read_bytes().decode("cp1252")
            self.assertIn("name=Café", decoded)
            self.assertIn("keep=preserve", decoded)
            ini = _read_ini(meta_ini)
            raw = __import__("json").loads(ini["Plugins"]["fomod%20plus\\fomod"])
            self.assertEqual(raw, {"steps": [{"name": "Main", "groups": [
                {"name": "Body", "plugins": ["Curvy"], "deselected": []},
            ]}]})
            self.assertTrue(Path(result["backupPath"]).is_file())

    def test_source_writeback_replaces_partial_only_after_explicit_approval(self):
        with tempfile.TemporaryDirectory() as temp:
            mod_dir = Path(temp) / "Partial Mod"
            mod_dir.mkdir()
            meta_ini = mod_dir / "meta.ini"
            partial = {"steps": [{"name": "Main", "groups": [
                {"name": "Body", "plugins": ["Curvy"]},
            ]}]}
            meta_ini.write_text(
                "[Plugins]\nfomod%20plus\\fomod=" + __import__("json").dumps(partial) + "\n",
                encoding="utf-8",
            )
            snapshot = meta_ini.read_bytes()
            record = {"selectionState": "known", "selections": [
                {"stepName": "Main", "groupName": "Body", "selectedPlugins": ["Curvy"]},
            ]}
            denied = _write_native_fomod_plus_meta_ini(
                meta_ini, record, LOGGER, expected_exists=True,
                expected_sha256=__import__("hashlib").sha256(snapshot).hexdigest(),
                replace_partial=False,
            )
            self.assertEqual(denied["status"], "preserved_partial")
            self.assertEqual(meta_ini.read_bytes(), snapshot)
            approved = _write_native_fomod_plus_meta_ini(
                meta_ini, record, LOGGER, expected_exists=True,
                expected_sha256=__import__("hashlib").sha256(snapshot).hexdigest(),
                replace_partial=True,
            )
            self.assertEqual(approved["status"], "written")
            raw = _read_ini(meta_ini)["Plugins"]["fomod%20plus\\fomod"]
            self.assertIn("Curvy", raw)

    def test_source_writeback_detects_concurrent_meta_ini_change(self):
        with tempfile.TemporaryDirectory() as temp:
            mod_dir = Path(temp) / "Changed Mod"
            mod_dir.mkdir()
            meta_ini = mod_dir / "meta.ini"
            meta_ini.write_text("[General]\nname=Before\n", encoding="utf-8")
            snapshot = meta_ini.read_bytes()
            meta_ini.write_text("[General]\nname=External Change\n", encoding="utf-8")
            record = {"selectionState": "known", "selections": [
                {"stepName": "Main", "groupName": "Body", "selectedPlugins": ["Curvy"]},
            ]}
            result = _write_native_fomod_plus_meta_ini(
                meta_ini, record, LOGGER, expected_exists=True,
                expected_sha256=__import__("hashlib").sha256(snapshot).hexdigest(),
                replace_partial=True,
            )
            self.assertEqual(result["status"], "conflict")
            self.assertIn("External Change", meta_ini.read_text(encoding="utf-8"))
