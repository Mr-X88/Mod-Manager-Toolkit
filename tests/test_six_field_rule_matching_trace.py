# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import configparser
import logging
import tempfile
import unittest
from io import StringIO
from pathlib import Path

from mo2_vortex_bridge.mod_matching import MATCH_FIELD_ORDER, ModMatchingContext
from mo2_vortex_bridge.mod_order import vortex_rules_to_mo2_order
from mo2_vortex_bridge.transfer import _add_mo2_target_to_matching_context
from mo2_vortex_bridge.vortex_direct import _map_preserved_vortex_rules


class SixFieldRuleMatchingTraceTests(unittest.TestCase):
    def _full_rule(self):
        archive = "The New Gentleman-104215-4.2.7-1700000000.7z"
        return {
            "type": "after",
            "reference": {
                "id": "The-New-Gentleman-104215-4-2-7-1700000000",
                "mvtbTargetDescriptor": {
                    "customFileName": "(Body) The New Gentleman",
                    "modName": "The New Gentleman",
                    "version": "4.2.7",
                    "archive": {"fileName": archive, "format": "7z"},
                    "identifiers": {
                        "nexusModId": "104215",
                        "nexusFileId": "1700000000",
                        "other": {"vortexModKey": "The-New-Gentleman-104215-4-2-7-1700000000"},
                    },
                    "metadataSources": {
                        "name": "source.attributes.customFileName",
                        "version": "source.version",
                        "archive_filename": "source.archive.fileName",
                        "nexus_mod_id": "source.identifiers.nexusModId",
                        "file_id": "source.identifiers.nexusFileId",
                        "vortex_mod_id": "source.identifiers.other.vortexModKey",
                    },
                },
            },
        }

    def _matching_vortex_targets(self):
        return {
            "The-New-Gentleman-104215-4-2-7-1700000000": {
                "attributes": {
                    "customFileName": "(Body) The New Gentleman",
                    "modName": "The New Gentleman",
                    "version": "4.2.7",
                    "fileName": "The New Gentleman-104215-4.2.7-1700000000.7z",
                    "modId": "104215",
                    "fileId": "1700000000",
                }
            }
        }

    def test_rule_descriptor_extracts_all_six_fields_including_nested_identifiers(self):
        context = ModMatchingContext([list(MATCH_FIELD_ORDER)])
        descriptor, state = context.rule_descriptor(self._full_rule())
        self.assertEqual(state, "rule_fields_extracted")
        fields = context.last_rule_descriptor_diagnostics["sourceFields"]
        self.assertEqual(tuple(fields), MATCH_FIELD_ORDER)
        self.assertEqual(fields["name"]["value"], "(Body) The New Gentleman")
        self.assertEqual(fields["version"]["value"], "4.2.7")
        self.assertEqual(fields["archive_filename"]["value"], "The New Gentleman-104215-4.2.7-1700000000.7z")
        self.assertEqual(fields["nexus_mod_id"]["value"], "104215")
        self.assertEqual(fields["file_id"]["value"], "1700000000")
        self.assertEqual(fields["vortex_mod_id"]["value"], "The-New-Gentleman-104215-4-2-7-1700000000")
        self.assertTrue(fields["vortex_mod_id"]["usedForMatching"])
        self.assertEqual(descriptor["identifiers"]["nexusModId"], "104215")
        self.assertEqual(descriptor["identifiers"]["nexusFileId"], "1700000000")
        self.assertEqual(
            descriptor["identifiers"]["other"]["vortexModKey"],
            "The-New-Gentleman-104215-4-2-7-1700000000",
        )

    def test_six_field_trace_shows_source_and_target_values_from_shared_matcher(self):
        context = ModMatchingContext([list(MATCH_FIELD_ORDER)])
        context.add_vortex_targets(self._matching_vortex_targets())
        descriptor, _state = context.rule_descriptor(self._full_rule())
        candidates = context.find_candidates(descriptor, target_label="Dependency-Rule")
        self.assertEqual(len(candidates), 1)
        snapshot = context.diagnostic_snapshot()
        self.assertEqual(tuple(snapshot["sourceFields"]), MATCH_FIELD_ORDER)
        self.assertEqual(len(snapshot["matchingReturn"]), 1)
        target_fields = snapshot["matchingReturn"][0]["matchingFields"]
        self.assertEqual(tuple(target_fields), MATCH_FIELD_ORDER)
        self.assertEqual(target_fields["nexus_mod_id"]["value"], "104215")
        self.assertEqual(target_fields["file_id"]["value"], "1700000000")
        for field in MATCH_FIELD_ORDER:
            self.assertTrue(target_fields[field]["selectedForMatching"])
        self.assertEqual(
            target_fields["vortex_mod_id"]["value"],
            "The-New-Gentleman-104215-4-2-7-1700000000",
        )
        row = snapshot["rowDiagnostics"][0]
        self.assertEqual(set(row["filterCandidateDetails"]), set(MATCH_FIELD_ORDER))
        for field in MATCH_FIELD_ORDER:
            self.assertEqual(len(row["filterCandidateDetails"][field]), 1)
            self.assertIn("matchingFields", row["filterCandidateDetails"][field][0])

    def test_vortex_mod_id_is_visible_but_not_used_when_optional_filter_is_not_selected(self):
        context = ModMatchingContext([["name", "version"]])
        descriptor, _state = context.rule_descriptor(self._full_rule())
        self.assertNotIn("other", descriptor["identifiers"])
        vortex_field = context.last_rule_descriptor_diagnostics["sourceFields"]["vortex_mod_id"]
        self.assertEqual(vortex_field["value"], "The-New-Gentleman-104215-4-2-7-1700000000")
        self.assertFalse(vortex_field["selected"])
        self.assertFalse(vortex_field["usedForMatching"])
        context.add_vortex_targets(self._matching_vortex_targets())
        context.find_candidates(descriptor)
        diagnostic_field = context.diagnostic_snapshot()["sourceFields"]["vortex_mod_id"]
        self.assertEqual(diagnostic_field["value"], "The-New-Gentleman-104215-4-2-7-1700000000")
        self.assertFalse(diagnostic_field["usedForMatching"])

    def test_per_filter_candidate_lists_show_why_and_intersection_is_empty(self):
        context = ModMatchingContext([["name", "version"]])
        context.add_vortex_targets({
            "name-only": {"attributes": {"customFileName": "The New Gentleman", "version": "4.2.5"}},
            "version-only": {"attributes": {"customFileName": "Other Mod", "version": "4.2.0"}},
        })
        candidates = context.find_candidates({"name": "The New Gentleman", "version": "4.2.0"},
                                             target_label="Dependency-Rule")
        self.assertEqual(candidates, [])
        row = context.last_row_diagnostics[0]
        self.assertEqual(row["filterCandidateCounts"], {"name": 1, "version": 1})
        self.assertEqual(row["intersectionCandidateCount"], 0)
        self.assertEqual(row["filterCandidateDetails"]["name"][0]["key"], "name-only")
        self.assertEqual(row["filterCandidateDetails"]["version"][0]["key"], "version-only")

    def test_vortex_and_mo2_target_catalogs_expose_the_same_six_fields(self):
        vortex_context = ModMatchingContext([["name", "version"]])
        vortex_context.add_vortex_targets({
            "vortex-key": {
                "archiveId": "archive-row",
                "attributes": {
                    "customFileName": "(Body) Sample Mod",
                    "version": "1.2.3",
                    "fileName": "Sample Mod-12-34-1.2.3.7z",
                    "modId": "12",
                    "fileId": "34",
                },
            }
        }, {
            "archive-row": {"fileName": "Sample Mod-12-34-1.2.3.7z"}
        })
        vortex_coverage = vortex_context.target_catalog_field_coverage()["fields"]
        self.assertTrue(all(vortex_coverage[field]["available"] == 1 for field in MATCH_FIELD_ORDER))

        mo2_context = ModMatchingContext([["name", "version"]])
        ini = configparser.ConfigParser(interpolation=None)
        ini.optionxform = str.lower
        ini.add_section("General")
        ini["General"].update({
            "version": "1.2.3",
            "installationfile": "Sample Mod-12-34-1.2.3.7z",
            "modid": "12",
        })
        ini.add_section("Bridge Metadata")
        ini["Bridge Metadata"].update({
            "nexusfileid": "34",
            "vortexmodkey": "vortex-key",
        })
        _add_mo2_target_to_matching_context(mo2_context, Path("(Body) Sample Mod"), ini)
        mo2_coverage = mo2_context.target_catalog_field_coverage()["fields"]
        self.assertTrue(all(mo2_coverage[field]["available"] == 1 for field in MATCH_FIELD_ORDER))
        entry = mo2_context._targets["(Body) Sample Mod"]
        self.assertEqual(entry["version"], "1.2.3")
        self.assertEqual(entry["nexus_mod_id"], "12")
        self.assertEqual(entry["file_id"], "34")
        self.assertEqual(entry["vortex_mod_id"], "vortex-key")

    def test_live_vortex_name_priority_matches_export_attributes_before_root_mod(self):
        context = ModMatchingContext([["name"]])
        context.add_vortex_targets({
            "vortex-key": {
                "modName": "Root Mod Name",
                "attributes": {"modName": "Attributes Mod Name"},
            }
        })
        entry = context._targets["vortex-key"]
        self.assertEqual(entry["name_values"][0], "Attributes Mod Name")
        self.assertIn("Root Mod Name", entry["name_values"])
        self.assertEqual(
            entry["field_sources"]["name"],
            "Vortex attributes.modName",
        )

    def test_live_vortex_catalog_reads_same_nested_download_metadata_as_manifest_catalog(self):
        vortex_key = "The-New-Gentleman-104215-4-2-7-1700000000"
        archive_name = "The New Gentleman-104215-4.2.7-1700000000.7z"
        state_mods = {
            vortex_key: {
                "archiveId": "download-row",
                "attributes": {"customFileName": "(Body) The New Gentleman"},
            }
        }
        state_downloads = {
            "download-row": {
                "localPath": f"D:/TestData/Archives/{archive_name}",
                "modInfo": {"meta": {
                    "modName": "The New Gentleman",
                    "fileVersion": "4.2.7",
                    "details": {"modId": "104215", "fileId": "1700000000"},
                }},
            }
        }
        manifest_mods = {
            vortex_key: {
                "id": vortex_key,
                "name": "(Body) The New Gentleman",
                "archive": {"fileName": archive_name, "format": "7z"},
                "version": None,
                "identifiers": {
                    "nexusModId": None,
                    "nexusFileId": None,
                    "other": {"vortexModKey": vortex_key},
                },
                "extensions": {"vortex": {
                    "modAttributes": {"customFileName": "(Body) The New Gentleman"},
                    "downloadMetadata": {"modInfo": {"meta": {
                        "modName": "The New Gentleman",
                        "fileVersion": "4.2.7",
                        "fileName": archive_name,
                        "details": {"modId": "104215", "fileId": "1700000000"},
                    }}},
                    "provenance": {"vortexModKey": vortex_key},
                }},
            }
        }
        live_context = ModMatchingContext([list(MATCH_FIELD_ORDER)])
        live_context.add_vortex_targets(state_mods, state_downloads)
        manifest_context = ModMatchingContext([list(MATCH_FIELD_ORDER)])
        manifest_context.add_vortex_manifest_targets(manifest_mods)

        live = live_context._targets[vortex_key]
        exported = manifest_context._targets[vortex_key]
        self.assertEqual(live["name_values"][0], exported["name_values"][0])
        self.assertEqual(live["version"], exported["version"])
        self.assertEqual(live["archive_file_name"], exported["archive_file_name"])
        self.assertEqual(live["nexus_mod_id"], exported["nexus_mod_id"])
        self.assertEqual(live["file_id"], exported["file_id"])
        self.assertEqual(live["vortex_mod_id"], exported["vortex_mod_id"])
        self.assertEqual(live["version"], "4.2.7")
        self.assertEqual(live["nexus_mod_id"], "104215")
        self.assertEqual(live["file_id"], "1700000000")
        self.assertEqual(live["field_sources"]["version"], "Vortex download.modInfo.meta.fileVersion")
        self.assertEqual(
            live["field_sources"]["nexus_mod_id"],
            "Vortex download.modInfo.meta.details.modId",
        )
        self.assertEqual(
            live["field_sources"]["file_id"],
            "Vortex download.modInfo.meta.details.fileId",
        )

    def test_rule_trace_uses_original_metadata_source_descriptions(self):
        context = ModMatchingContext([["name", "version"]])
        rule = self._full_rule()
        descriptor, state = context.rule_descriptor(rule)
        self.assertEqual(state, "rule_fields_extracted")
        source_fields = context.last_rule_descriptor_diagnostics["sourceFields"]
        self.assertEqual(
            source_fields["version"]["source"],
            "source.version",
        )
        self.assertEqual(
            source_fields["version"]["descriptorFieldPath"],
            "rule.reference.mvtbTargetDescriptor.version",
        )
        self.assertEqual(
            source_fields["nexus_mod_id"]["source"],
            "source.identifiers.nexusModId",
        )
        self.assertEqual(
            source_fields["vortex_mod_id"]["source"],
            "source.identifiers.other.vortexModKey",
        )

    def test_both_transfer_directions_write_dependency_rule_six_field_traces(self):
        target_key = "The-New-Gentleman-104215-4-2-7-1700000000"
        archive = "The New Gentleman-104215-4.2.7-1700000000.7z"
        target_record = {
            "id": target_key,
            "name": "(Body) The New Gentleman",
            "version": "4.2.7",
            "archive": {"fileName": archive, "format": "7z"},
            "identifiers": {
                "nexusModId": "104215", "nexusFileId": "1700000000",
                "other": {"vortexModKey": target_key},
            },
            "extensions": {"vortex": {
                "vortexModKey": target_key,
                "provenance": {"vortexModKey": target_key},
                "modAttributes": {
                    "customFileName": "(Body) The New Gentleman",
                    "modName": "The New Gentleman", "version": "4.2.7",
                    "fileName": archive, "modId": "104215", "fileId": "1700000000",
                },
            }},
        }
        owner_key = "owner-vortex-key"
        owner_record = {
            "id": owner_key, "name": "Rule Owner", "version": "1.0",
            "extensions": {"vortex": {"modRules": [self._full_rule()]}},
        }
        stream = StringIO()
        logger = logging.getLogger("test.six-field-directions")
        logger.handlers.clear()
        logger.setLevel(logging.DEBUG)
        handler = logging.StreamHandler(stream)
        logger.addHandler(handler)
        try:
            # Vortex -> MO2: active Vortex manifest catalog, then mapping to MO2.
            vortex_rules_to_mo2_order(
                [
                    {"modRef": owner_key, "targetName": "MO2 Rule Owner"},
                    {"modRef": target_key, "targetName": "MO2 Target"},
                ],
                {owner_key: owner_record, target_key: target_record},
                logger,
                enabled=True,
                source_to_target={owner_key: "MO2 Rule Owner", target_key: "MO2 Target"},
                matching_rows=[["name", "version"]],
                active_profile_refs={owner_key, target_key},
            )

            # MO2 -> Vortex: source descriptor from preserved MO2 metadata,
            # destination catalog from live Vortex mods + linked downloads.
            live_target = {
                "attributes": {
                    "customFileName": "(Body) The New Gentleman",
                    "modName": "The New Gentleman", "version": "4.2.7",
                    "fileName": archive, "modId": "104215", "fileId": "1700000000",
                }
            }
            target_context = ModMatchingContext([["name", "version"]], logger)
            target_context.add_vortex_targets({target_key: live_target})
            _map_preserved_vortex_rules(
                {"mo2-owner-ref": owner_record, target_key: target_record},
                {"mo2-owner-ref": "vortex-owner-key"},
                {"vortex-owner-key": {"rules": []}},
                {target_key: live_target},
                True, logger, active_source_refs={"mo2-owner-ref", target_key},
                matching_context=target_context,
            )
        finally:
            logger.removeHandler(handler)

        output = stream.getvalue()
        self.assertIn('"direction":"Vortex -> MO2"', output)
        self.assertIn('"direction":"MO2 -> Vortex"', output)
        self.assertGreaterEqual(output.count("DEPENDENCY-RULE SIX-FIELD MATCH TRACE"), 2)
        for field in MATCH_FIELD_ORDER:
            self.assertIn(f'"{field}"', output)
        self.assertIn("104215", output)
        self.assertIn("1700000000", output)
        self.assertIn("The New Gentleman-104215-4.2.7-1700000000.7z", output)

    def test_inactive_reference_trace_still_lists_all_six_fields_as_not_compared(self):
        context = ModMatchingContext([["name", "version"], ["vortex_mod_id"]])
        stream = StringIO()
        logger = logging.getLogger("test.six-field-inactive-trace")
        logger.handlers.clear()
        logger.setLevel(logging.DEBUG)
        handler = logging.StreamHandler(stream)
        logger.addHandler(handler)
        try:
            context.log_dependency_rule_trace(
                logger, direction="Vortex -> MO2", owner="owner-key",
                owner_target="MO2 Owner", rule_type="before",
                relationship_pointer="inactive-vortex-reference",
                descriptor_state="rejected_by_active_source_profile_membership",
                evaluated=False,
            )
        finally:
            logger.removeHandler(handler)
        output = stream.getvalue()
        self.assertIn('"candidateComparisons":"not_performed"', output)
        for field in MATCH_FIELD_ORDER:
            self.assertIn(f'"{field}"', output)
        self.assertIn('"usedForMatching":false', output)
        self.assertIn("not read: rule target rejected before descriptor enrichment", output)

    def test_dependency_rule_debug_line_contains_all_six_values_and_catalog_sources(self):
        context = ModMatchingContext([list(MATCH_FIELD_ORDER)])
        context.add_vortex_targets(self._matching_vortex_targets())
        descriptor, state = context.rule_descriptor(self._full_rule())
        context.find_candidates(descriptor, target_label="Dependency-Rule")
        stream = StringIO()
        logger = logging.getLogger("test.six-field-dependency-trace")
        logger.handlers.clear()
        logger.setLevel(logging.DEBUG)
        handler = logging.StreamHandler(stream)
        logger.addHandler(handler)
        try:
            context.log_dependency_rule_trace(
                logger, direction="Vortex -> MO2", owner="owner-key",
                owner_target="MO2 Folder", rule_type="after",
                relationship_pointer="relationship-pointer", descriptor_state=state,
            )
        finally:
            logger.removeHandler(handler)
        output = stream.getvalue()
        for field in MATCH_FIELD_ORDER:
            self.assertIn(f'"{field}"', output)
        self.assertIn("DEPENDENCY-RULE SIX-FIELD MATCH TRACE", output)
        self.assertIn("Vortex persistent.mods dictionary key", output)
        self.assertIn('"direction":"Vortex -> MO2"', output)


if __name__ == "__main__":
    unittest.main()
