# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge.mod_order import (
    find_vortex_rule_cycles,
    vortex_rules_to_mo2_order,
)
from mo2_vortex_bridge.profile_data import (
    _analyze_loot_rule_cycles,
    _build_mo2_plugin_payloads,
    apply_loot_member,
    capture_vortex_profile_payload,
    write_profile_payload_to_mo2,
    write_profile_payload_to_vortex,
)
from mo2_vortex_bridge.mod_matching import ModMatchingContext
from mo2_vortex_bridge.vortex_direct import (
    _enabled_mod_state_keys,
    _apply_mo2_priority_conflict_rule,
    _initial_conflict_rule_graph,
    _map_preserved_vortex_rules,
    _target_profile_mod_records,
)


LOGGER = logging.getLogger("test.dependency-cycles-plugin-import")
LOGGER.addHandler(logging.NullHandler())
DEFAULT_ROWS = [["name", "version"], ["archive_filename"]]


def _manifest_mod(name, version, archive, *, key=None, vortex_key=None, rules=None):
    key = key or name.replace(" ", "-")
    return {
        "id": key,
        "name": name,
        "version": version,
        "archive": {"fileName": archive, "format": archive.rsplit(".", 1)[-1]},
        "identifiers": {"other": {"vortexModKey": vortex_key or key}},
        "extensions": {"vortex": {
            "modAttributes": {
                "customFileName": name,
                "modName": name,
                "fileName": archive,
                "version": version,
            },
            "modRules": list(rules or []),
        }},
    }


def _vortex_target(name, version, archive):
    return {
        "attributes": {
            "customFileName": name,
            "modName": name,
            "version": version,
            "fileName": archive,
        },
        "rules": [],
    }


class InstalledVortexTargetMatchingTests(unittest.TestCase):
    def test_disabled_installed_vortex_mod_remains_a_matching_candidate(self):
        # Destination matching must see installed mods independently of whether
        # the current Vortex profile enables them. Profile activation is handled
        # separately when the new target profile's modState is constructed.
        source = _manifest_mod("Installed Target", "1.2", "InstalledTarget-1.2.7z")
        installed_targets = {
            "installed-but-disabled": _vortex_target(
                "Installed Target", "1.2", "InstalledTarget-1.2.7z",
            ),
        }
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        context.add_vortex_targets(installed_targets, {})
        self.assertEqual(
            [candidate[0] for candidate in context.find_candidates(source)],
            ["installed-but-disabled"],
        )

    def test_enabled_mod_state_keys_only_returns_explicit_true(self):
        self.assertEqual(
            _enabled_mod_state_keys({
                "yes": {"enabled": True},
                "no": {"enabled": False},
                "unknown": {},
                "legacy-yes": True,
                "legacy-no": False,
            }),
            {"yes", "legacy-yes"},
        )


class VortexRuleCycleTests(unittest.TestCase):
    def test_target_cycle_logs_exact_rules_active_versions_and_canonical_vortex_keys(self):
        stream = io.StringIO()
        diagnostic_logger = logging.getLogger(f"cycle-detail-test-{id(stream)}")
        diagnostic_logger.handlers = []
        diagnostic_logger.propagate = False
        diagnostic_logger.setLevel(logging.DEBUG)
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        diagnostic_logger.addHandler(handler)
        try:
            existing_mods = {
                "Vortex-A": {
                    # Embedded ID is not the canonical persistent.mods key.
                    "id": "stale-embedded-A",
                    "attributes": {"customFileName": "Active A", "version": "2.0"},
                    "rules": [{"type": "after", "reference": {
                        "id": "Vortex-B", "customFileName": "Old B descriptor", "version": "1.0",
                    }}],
                },
                "Vortex-B": {
                    "id": "stale-embedded-B",
                    "attributes": {"customFileName": "Active B", "version": "3.1"},
                    "rules": [{"type": "after", "reference": {
                        "id": "Vortex-A", "customFileName": "Old A descriptor", "version": "1.4",
                    }}],
                },
            }
            context = ModMatchingContext(DEFAULT_ROWS, diagnostic_logger)
            _map_preserved_vortex_rules(
                {}, {}, {}, existing_mods, True, diagnostic_logger,
                active_source_refs=set(), matching_context=context,
                target_profile_mod_ids={"Vortex-A", "Vortex-B"},
            )
            output = stream.getvalue()
            self.assertIn("Vortex rule-cycle edge detail", output)
            self.assertIn("owner_key=Vortex-A", output)
            self.assertIn("owner_active_version=2.0", output)
            self.assertIn("rule_type=after", output)
            self.assertIn("reference_id=Vortex-B", output)
            self.assertIn("reference_descriptor_version=1.0", output)
            self.assertIn("target_active_version=3.1", output)
            self.assertIn("owner_key=Vortex-B", output)
            self.assertIn("rule_type=after", output)
            self.assertIn("target_active_version=2.0", output)
        finally:
            diagnostic_logger.removeHandler(handler)
            handler.close()

    def test_source_vortex_global_cycle_is_reported_for_vortex_to_mo2(self):
        a = _manifest_mod("A", "1.0", "A.7z", key="source-a", rules=[{
            "type": "after", "reference": {"id": "source-b", "customFileName": "B", "version": "1.0"}
        }])
        b = _manifest_mod("B", "1.0", "B.7z", key="source-b", rules=[{
            "type": "after", "reference": {"id": "source-a", "customFileName": "A", "version": "1.0"}
        }])
        matched = [
            {"modRef": "source-a", "targetName": "MO2 A"},
            {"modRef": "source-b", "targetName": "MO2 B"},
        ]
        _ordered, stats = vortex_rules_to_mo2_order(
            matched, {"source-a": a, "source-b": b}, LOGGER,
            matching_rows=DEFAULT_ROWS,
        )
        self.assertEqual(len(stats["sourceRuleCycles"]), 1)
        self.assertEqual(set(stats["sourceRuleCycles"][0]), {"source-a", "source-b"})
        self.assertEqual(len(stats["cycles"]), 1)

    def test_source_cycle_diagnostics_ignore_mods_outside_selected_active_profile(self):
        a = _manifest_mod("A", "1.0", "A.7z", key="source-a", rules=[{
            "type": "after", "reference": {"id": "source-b", "customFileName": "B", "version": "1.0"}
        }])
        b = _manifest_mod("B", "1.0", "B.7z", key="source-b", rules=[{
            "type": "after", "reference": {"id": "source-a", "customFileName": "A", "version": "1.0"}
        }])
        _ordered, stats = vortex_rules_to_mo2_order(
            [{"modRef": "source-a", "targetName": "MO2 A"}],
            {"source-a": a, "source-b": b}, LOGGER,
            matching_rows=DEFAULT_ROWS, active_profile_refs={"source-a"},
        )
        self.assertEqual(stats["sourceRuleCycles"], [])
        self.assertEqual(stats["cycles"], [])

    def test_file_scoped_cycles_are_separated_per_exact_file(self):
        records = {
            "A": {"rules": [{"type": "after", "reference": {"id": "B", "file": "meshes\\one.nif"}}]},
            "B": {"rules": [{"type": "after", "reference": {"id": "A", "file": "meshes/one.nif"}}]},
            "C": {"rules": [{"type": "after", "reference": {"id": "D", "file": "meshes/two.nif"}}]},
            "D": {"rules": []},
        }
        report = find_vortex_rule_cycles(records)
        self.assertIn("meshes/one.nif", report["files"])
        self.assertEqual(len(report["files"]["meshes/one.nif"]), 1)
        self.assertNotIn("meshes/two.nif", report["files"])

    def test_unknown_file_selectors_are_not_grouped_into_false_cycles(self):
        records = {
            "A": {"rules": [{"type": "after", "reference": {"id": "B", "file": {"unexpected": "one"}}}]},
            "B": {"rules": [{"type": "after", "reference": {"id": "A", "file": {"unexpected": "two"}}}]},
        }
        report = find_vortex_rule_cycles(records)
        self.assertEqual(report["global"], [])
        self.assertEqual(report["files"], {})

    def test_large_vortex_rule_graph_cycle_check_does_not_hit_recursion_limit(self):
        records = {}
        count = 1800
        for index in range(count):
            next_id = f"mod-{(index + 1) % count}"
            records[f"mod-{index}"] = {"rules": [{"type": "after", "reference": {"id": next_id}}]}
        report = find_vortex_rule_cycles(records)
        self.assertEqual(len(report["global"]), 1)
        self.assertEqual(len(report["global"][0]), count)

    def test_target_cycle_validation_reuses_precomputed_profile_membership_only(self):
        new_mods = {
            "Profile-Owner": {"rules": []},
        }
        existing_mods = {
            "Profile-Target": {"rules": []},
            # These two globally installed mods form a cycle, but are not
            # members of the profile currently being created.
            "Inactive-A": {"rules": [{"type": "after", "reference": {"id": "Inactive-B"}}]},
            "Inactive-B": {"rules": [{"type": "after", "reference": {"id": "Inactive-A"}}]},
        }
        profile_members = {"Profile-Owner", "Profile-Target"}
        profile_map = _target_profile_mod_records(
            profile_members, new_mods, existing_mods, LOGGER,
        )
        self.assertEqual(set(profile_map), profile_members)
        self.assertNotIn("Inactive-A", profile_map)
        self.assertNotIn("Inactive-B", profile_map)
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key="owner-ref")
        source_target = _manifest_mod(
            "Target", "1.0", "Target.7z", key="target-ref",
            vortex_key="source-target-vortex-key",
        )
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        context.add_vortex_targets({
            "Profile-Target": _vortex_target("Target", "1.0", "Target.7z"),
        })
        with patch(
            "mo2_vortex_bridge.vortex_direct.find_vortex_rule_cycles",
            wraps=find_vortex_rule_cycles,
        ) as cycle_check:
            _map_preserved_vortex_rules(
                {"owner-ref": owner, "target-ref": source_target},
                {"owner-ref": "Profile-Owner"}, new_mods, existing_mods,
                True, LOGGER, active_source_refs={"owner-ref", "target-ref"},
                matching_context=context, target_profile_mod_ids=profile_members,
            )
        self.assertGreaterEqual(len(cycle_check.call_args_list), 2)
        for cycle_call in cycle_check.call_args_list:
            checked_ids = set(cycle_call.args[0])
            self.assertEqual(checked_ids, profile_members)

    def test_cycle_inside_precomputed_target_profile_members_is_still_reported(self):
        records = {
            "Profile-A": {"rules": [{"type": "after", "reference": {"id": "Profile-B"}}]},
            "Profile-B": {"rules": [{"type": "after", "reference": {"id": "Profile-A"}}]},
            "Inactive-A": {"rules": [{"type": "after", "reference": {"id": "Inactive-B"}}]},
            "Inactive-B": {"rules": [{"type": "after", "reference": {"id": "Inactive-A"}}]},
        }
        profile_map = _target_profile_mod_records(
            {"Profile-A", "Profile-B"}, records, {}, LOGGER,
        )
        report = find_vortex_rule_cycles(profile_map)
        self.assertEqual(len(report["global"]), 1)
        self.assertEqual(set(report["global"][0]), {"Profile-A", "Profile-B"})

    def test_preserved_file_scoped_rule_is_checked_only_against_same_file(self):
        def run_case(candidate_file: str):
            owner = _manifest_mod("Owner", "1.0", "Owner.7z", key="owner-ref", rules=[{
                "type": "after",
                "file": candidate_file,
                "reference": {
                    "id": "source-target-vortex-key",
                    "customFileName": "Target",
                    "version": "1.0",
                },
            }])
            source_target = _manifest_mod(
                "Target", "1.0", "Target.7z", key="source-target-ref",
                vortex_key="source-target-vortex-key",
            )
            new_mods = {"Vortex-Owner": {"rules": []}}
            existing_mods = {
                "Vortex-Target": {"rules": [{
                    "type": "after", "file": "meshes\\same.nif",
                    "reference": {"id": "Vortex-Owner"},
                }]},
            }
            context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
            context.add_vortex_targets({
                "Vortex-Target": _vortex_target("Target", "1.0", "Target.7z"),
            })
            result = _map_preserved_vortex_rules(
                {"owner-ref": owner, "source-target-ref": source_target},
                {"owner-ref": "Vortex-Owner", "source-target-ref": "Vortex-Target"}, new_mods, existing_mods,
                True, LOGGER, active_source_refs={"owner-ref", "source-target-ref"},
                matching_context=context,
            )
            return result, new_mods["Vortex-Owner"]["rules"]

        same_result, same_rules = run_case("meshes/same.nif")
        different_result, different_rules = run_case("textures/different.dds")
        self.assertEqual(same_result, (0, 1))
        self.assertEqual(same_rules, [])
        self.assertEqual(different_result, (1, 0))
        self.assertEqual(len(different_rules), 1)

    def test_preserved_rule_that_would_create_target_cycle_is_skipped(self):
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key="owner-ref", rules=[{
            "type": "after",
            "reference": {
                "id": "source-target-vortex-key",
                "customFileName": "Target",
                "version": "1.0",
            },
        }])
        source_target = _manifest_mod(
            "Target", "1.0", "Target.7z", key="source-target-ref",
            vortex_key="source-target-vortex-key",
        )
        new_mods = {"Vortex-Owner": {"rules": []}}
        existing_mods = {
            "Vortex-Target": {"rules": [{"type": "after", "reference": {"id": "Vortex-Owner"}}]},
        }
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        context.add_vortex_targets({
            "Vortex-Target": _vortex_target("Target", "1.0", "Target.7z"),
        })
        added, skipped = _map_preserved_vortex_rules(
            {"owner-ref": owner, "source-target-ref": source_target},
            {"owner-ref": "Vortex-Owner"}, new_mods, existing_mods,
            True, LOGGER, active_source_refs={"owner-ref", "source-target-ref"},
            matching_context=context,
        )
        self.assertEqual((added, skipped), (0, 1))
        self.assertEqual(new_mods["Vortex-Owner"]["rules"], [])

    def test_cycle_graph_requires_active_owner_and_active_target(self):
        # A -> B -> Inactive-X -> A would be a cycle if a global rule target
        # or an inactive owner were allowed to participate. The C/D cycle is
        # wholly inside the selected profile and must still be detected.
        records = {
            "A": {"rules": [{"type": "after", "reference": {"id": "B"}}]},
            "B": {"rules": [{"type": "after", "reference": {"id": "Inactive-X"}}]},
            "Inactive-X": {"rules": [{"type": "after", "reference": {"id": "A"}}]},
            "C": {"rules": [{"type": "after", "reference": {"id": "D"}}]},
            "D": {"rules": [{"type": "after", "reference": {"id": "C"}}]},
        }
        report = find_vortex_rule_cycles(
            records, active_mod_ids={"A", "B", "C", "D"},
        )
        self.assertEqual(len(report["global"]), 1)
        self.assertEqual(set(report["global"][0]), {"C", "D"})

    def test_versionless_rule_uses_only_the_active_target_profile_version(self):
        owner = _manifest_mod("Owner", None, "Owner.7z", key="owner-ref", rules=[{
            "type": "after", "reference": {
                "id": "source-target-vortex-key",
                "mvtbTargetDescriptor": {
                    "customFileName": "Single Version Target",
                    "modName": "Single Version Target",
                    "version": "",
                    "archive": {"fileName": "", "format": ""},
                },
            },
        }])
        source_target = _manifest_mod(
            "Internal Target Name", "", "Source-Target.7z", key="source-target-ref",
            vortex_key="source-target-vortex-key",
        )
        source_target["extensions"]["vortex"]["modAttributes"]["customFileName"] = "Single Version Target"
        new_mods = {"Vortex-Owner": {"rules": []}}
        existing_mods = {
            "Vortex-Target-Active": _vortex_target("Single Version Target", None, "Target-No-Version.7z"),
            # Installed, but not enabled in the prepared target profile.
            "Vortex-Target-Inactive": _vortex_target("Single Version Target", "2.0", "Target-2.0.7z"),
        }
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        context.add_vortex_targets(existing_mods)
        context.add_vortex_targets(new_mods)
        added, skipped = _map_preserved_vortex_rules(
            {"owner-ref": owner, "source-target-ref": source_target},
            {"owner-ref": "Vortex-Owner", "source-target-ref": "Vortex-Target-Active"}, new_mods, existing_mods, True, LOGGER,
            active_source_refs={"owner-ref", "source-target-ref"},
            matching_context=context,
            target_profile_mod_ids={"Vortex-Owner", "Vortex-Target-Active"},
        )
        self.assertEqual((added, skipped), (1, 0))
        mapped_rule = new_mods["Vortex-Owner"]["rules"][0]
        self.assertEqual(mapped_rule["reference"]["id"], "Vortex-Target-Active")

    def test_versionless_rule_is_ambiguous_with_multiple_active_target_versions(self):
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key="owner-ref", rules=[{
            "type": "after", "reference": {
                "id": "source-target-vortex-key",
                "mvtbTargetDescriptor": {
                    "customFileName": "Duplicate Versionless Target",
                    "modName": "Duplicate Versionless Target",
                    "version": "",
                    "archive": {"fileName": "", "format": ""},
                },
            },
        }])
        source_target = _manifest_mod(
            "Internal Target Name", "", "Source-Target.7z", key="source-target-ref",
            vortex_key="source-target-vortex-key",
        )
        source_target["extensions"]["vortex"]["modAttributes"]["customFileName"] = "Duplicate Versionless Target"
        new_mods = {"Vortex-Owner": {"rules": []}}
        existing_mods = {
            "Vortex-Target-A": _vortex_target("Duplicate Versionless Target", "3.0", "Target-3.0.7z"),
            "Vortex-Target-B": _vortex_target("Duplicate Versionless Target", "2.0", "Target-2.0.7z"),
        }
        context = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        context.add_vortex_targets(existing_mods)
        context.add_vortex_targets(new_mods)
        added, skipped = _map_preserved_vortex_rules(
            {"owner-ref": owner, "source-target-ref": source_target},
            {"owner-ref": "Vortex-Owner"}, new_mods, existing_mods, True, LOGGER,
            active_source_refs={"owner-ref", "source-target-ref"},
            matching_context=context,
            target_profile_mod_ids={"Vortex-Owner", "Vortex-Target-A", "Vortex-Target-B"},
        )
        self.assertEqual((added, skipped), (0, 1))
        self.assertEqual(new_mods["Vortex-Owner"]["rules"], [])

    def test_versionless_stale_vortex_pointer_is_not_rebound_to_current_active_mod(self):
        owner_key = "owner-record-id"
        active_key = "current-target-record-id"
        inactive_key = "old-target-record-id"
        owner = _manifest_mod("Owner", "1.0", "Owner.7z", key=owner_key, rules=[{
            "type": "after", "reference": {
                # The pointer is known to identify the inactive old record.
                # No version is available in the descriptor, so matching by
                # name alone must not silently rebind this old relationship.
                "id": "old-target-vortex-key",
                "customFileName": "Versionless Target",
                "version": "",
            },
        }])
        active_target = _manifest_mod(
            "Versionless Target", "", "Target-Current.7z", key=active_key,
            vortex_key="current-target-vortex-key",
        )
        inactive_target = _manifest_mod(
            "Versionless Target", "", "Target-Old.7z", key=inactive_key,
            vortex_key="old-target-vortex-key",
        )
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": active_key, "targetName": "MO2 Current Target"},
        ]
        _ordered, stats = vortex_rules_to_mo2_order(
            matched,
            {owner_key: owner, active_key: active_target, inactive_key: inactive_target},
            LOGGER, matching_rows=[["name", "version"]],
            active_profile_refs={owner_key, active_key},
        )
        self.assertEqual(stats["orderingEdgesApplied"], 0)
        self.assertEqual(stats["rulesSkippedTargetNotInActiveProfile"], 1)

    def test_versionless_vortex_relationship_pointer_resolves_only_one_active_record(self):
        owner_key = "owner-record-id"
        target_key = "target-record-id"
        owner = _manifest_mod("Owner", "", "Owner.7z", key=owner_key, vortex_key="owner-vortex-key", rules=[{
            "type": "after", "reference": {
                "id": "target-vortex-key", "customFileName": "Target", "version": "",
            },
        }])
        target = _manifest_mod("Target", "", "Target.7z", key=target_key, vortex_key="target-vortex-key", rules=[{
            "type": "after", "reference": {
                "id": "owner-vortex-key", "customFileName": "Owner", "version": "",
            },
        }])
        matched = [
            {"modRef": owner_key, "targetName": "MO2 Owner"},
            {"modRef": target_key, "targetName": "MO2 Target"},
        ]
        _ordered, stats = vortex_rules_to_mo2_order(
            matched, {owner_key: owner, target_key: target}, LOGGER,
            matching_rows=[["name", "version"]],
            active_profile_refs={owner_key, target_key},
        )
        self.assertEqual(len(stats["sourceRuleCycles"]), 1)
        self.assertEqual(set(stats["sourceRuleCycles"][0]), {owner_key, target_key})
        self.assertEqual(stats["orderingEdgesApplied"], 2)


class Mo2ToVortexPriorityRuleTests(unittest.TestCase):
    def test_existing_vortex_rules_are_not_seeded_into_mo2_priority_graph(self):
        existing_vortex_records = {
            "CBBE": {"rules": [
                {"type": "after", "reference": {"id": "CBPC"}},
            ]},
            "CBPC": {"rules": [
                {"type": "after", "reference": {"id": "CBBE"}},
            ]},
        }
        graph = _initial_conflict_rule_graph(
            "mo2", existing_vortex_records, {"CBBE", "CBPC"},
        )
        self.assertEqual(graph, {})

    def test_higher_mo2_priority_becomes_vortex_after_rule(self):
        # MO2 priority 277 is earlier; priority 278 must be after it.
        new_mods = {"OBodies": {"rules": []}, "OBody-NG": {"rules": []}}
        graph = {}
        outcome = _apply_mo2_priority_conflict_rule(
            "OBodies", "OBody-NG", new_mods, graph,
        )
        self.assertEqual(outcome, "added")
        self.assertEqual(
            new_mods["OBody-NG"]["rules"],
            [{"type": "after", "reference": {"id": "OBodies"}}],
        )
        self.assertEqual(graph, {"OBody-NG": {"OBodies"}, "OBodies": set()})

    def test_higher_mo2_priority_can_be_encoded_from_lower_owner_when_needed(self):
        new_mods = {"OBodies": {"rules": []}}
        graph = {}
        outcome = _apply_mo2_priority_conflict_rule(
            "OBodies", "OBody-NG", new_mods, graph,
        )
        self.assertEqual(outcome, "added")
        self.assertEqual(
            new_mods["OBodies"]["rules"],
            [{"type": "before", "reference": {"id": "OBody-NG"}}],
        )
        self.assertEqual(graph, {"OBody-NG": {"OBodies"}, "OBodies": set()})


class LootRuleCycleTests(unittest.TestCase):
    def test_group_cycle_is_detected(self):
        result = _analyze_loot_rule_cycles({
            "groups": [
                {"name": "A", "after": ["B"]},
                {"name": "B", "after": ["A"]},
            ],
            "plugins": [],
        })
        self.assertEqual(len(result["groupCycles"]), 1)

    def test_plugin_after_and_req_cycle_is_detected(self):
        result = _analyze_loot_rule_cycles({
            "plugins": [
                {"name": "A.esp", "after": ["B.esp"]},
                {"name": "B.esp", "req": ["A.esp"]},
            ]
        })
        self.assertEqual(len(result["pluginCycles"]), 1)
        self.assertEqual(set(result["pluginCycles"][0]), {"A.esp", "B.esp"})

    def test_group_and_plugin_rules_are_checked_together(self):
        result = _analyze_loot_rule_cycles({
            "groups": [{"name": "Group A", "after": ["Group B"]}],
            "plugins": [
                {"name": "A.esp", "group": "Group A"},
                {"name": "B.esp", "group": "Group B", "after": ["A.esp"]},
            ],
        })
        self.assertEqual(len(result["pluginCycles"]), 1)
        self.assertEqual(set(result["pluginCycles"][0]), {"A.esp", "B.esp"})

    def test_conditional_and_regex_plugin_rules_are_not_guessed(self):
        result = _analyze_loot_rule_cycles({
            "plugins": [
                {"name": "A.esp", "after": [{"name": "B.esp", "condition": "file('x')"}]},
                {"name": "B.esp", "after": ["A.esp"]},
                {"name": "C.esp", "after": ["Other.*.esp"]},
            ]
        })
        self.assertEqual(result["pluginCycles"], [])

    def test_large_loot_graph_cycle_check_does_not_hit_recursion_limit(self):
        count = 1800
        plugins = []
        for index in range(count):
            previous = f"Plugin{(index - 1) % count}.esp"
            plugins.append({"name": f"Plugin{index}.esp", "after": [previous]})
        result = _analyze_loot_rule_cycles({"plugins": plugins})
        self.assertEqual(len(result["pluginCycles"]), 1)
        self.assertEqual(len(result["pluginCycles"][0]), count)

    def test_cycle_import_does_not_create_or_overwrite_target_userlist(self):
        try:
            import yaml  # noqa: F401
        except ImportError:
            self.skipTest("PyYAML unavailable in this test environment")
        incoming = b"groups:\n  - name: A\n    after: [B]\n  - name: B\n    after: [A]\n"
        manifest = {"extensions": {"loot": {"userlistMember": "loot/userlist.yaml"}}}
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "userlist.yaml"
            original = b"groups:\n  - name: Keep\n"
            target.write_bytes(original)
            result = apply_loot_member(
                {"loot/userlist.yaml": incoming}, manifest, "skyrimspecialedition",
                "Skyrim Special Edition", target, LOGGER,
            )
            self.assertEqual(result["status"], "cycle_detected")
            self.assertFalse(result["written"])
            self.assertEqual(target.read_bytes(), original)


class VortexPluginActivationImportTests(unittest.TestCase):
    def test_activation_and_complete_load_order_are_merged_without_guessing(self):
        plugins, loadorder, diagnostics = _build_mo2_plugin_payloads(
            b"# source\n*A.esm\nB.esp\n*C.esl\n",
            b"B.esp\nA.esm\n",
        )
        text = plugins.decode("utf-8")
        order = loadorder.decode("utf-8")
        self.assertIn("*A.esm", text)
        self.assertIn("B.esp", text)
        self.assertNotIn("*B.esp", text)
        self.assertIn("*C.esl", text)
        self.assertEqual(order.splitlines(), ["B.esp", "A.esm", "C.esl"])
        self.assertEqual(diagnostics["outputEnabledPlugins"], 2)
        self.assertEqual(diagnostics["activationEntriesMissingFromLoadOrder"], ["C.esl"])

    def test_loadorder_only_plugins_are_disabled_not_assumed_enabled(self):
        plugins, _loadorder, diagnostics = _build_mo2_plugin_payloads(
            b"*A.esm\n",
            b"A.esm\nB.esp\n",
        )
        self.assertIn("*A.esm", plugins.decode("utf-8"))
        self.assertIn("B.esp", plugins.decode("utf-8").splitlines())
        self.assertNotIn("*B.esp", plugins.decode("utf-8"))
        self.assertEqual(diagnostics["outputEnabledPlugins"], 1)
        self.assertEqual(diagnostics["loadOrderEntriesMissingFromActivationFile"], ["B.esp"])

    def test_engine_managed_skyrim_plugins_stay_in_loadorder_but_not_mo2_plugins_txt(self):
        implicit = [
            "Skyrim.esm", "Update.esm", "Dawnguard.esm", "HearthFires.esm",
            "Dragonborn.esm", "ccBGSSSE001-Fish.esm", "ccQDRSSE001-SurvivalMode.esl",
        ]
        source_order = implicit + ["ActiveMod.esp", "DisabledMod.esp"]
        plugins, loadorder, diagnostics = _build_mo2_plugin_payloads(
            b"*ActiveMod.esp\nDisabledMod.esp\n",
            "\n".join(source_order),
            implicit_active_names=implicit,
        )
        plugin_text = plugins.decode("utf-8")
        order_text = loadorder.decode("utf-8").splitlines()
        for name in implicit:
            self.assertNotIn(name, plugin_text)
        self.assertIn("*ActiveMod.esp", plugin_text)
        self.assertIn("DisabledMod.esp", plugin_text.splitlines())
        self.assertNotIn("*DisabledMod.esp", plugin_text)
        self.assertEqual(order_text, source_order)
        self.assertEqual(diagnostics["implicitAutoLoadedPluginCount"], len(implicit))
        self.assertEqual(diagnostics["loadOrderEntriesMissingFromActivationFile"], [])

    def test_explicit_vortex_status_overrides_implicit_engine_name(self):
        plugins, _loadorder, diagnostics = _build_mo2_plugin_payloads(
            b"Skyrim.esm\n*MyMod.esp\n",
            b"Skyrim.esm\nMyMod.esp\n",
            implicit_active_names=["Skyrim.esm"],
        )
        plugin_text = plugins.decode("utf-8")
        self.assertIn("Skyrim.esm", plugin_text)
        self.assertIn("*MyMod.esp", plugin_text)
        self.assertEqual(diagnostics["implicitAutoLoadedPluginCount"], 0)

    def test_contradictory_duplicate_activation_entries_fail_closed(self):
        with self.assertRaises(ValueError):
            _build_mo2_plugin_payloads(b"*A.esp\nA.ESP\n", b"A.esp\n")

    def test_mo2_to_vortex_writer_marks_every_listed_skyrim_plugin_active(self):
        profile = {
            "manager": "mo2",
            "extensions": {"transferBridge": {"profileData": {
                "localSaves": False,
                "localSettings": False,
                "saveFiles": [],
                "gameSettingsFiles": [],
                "pluginOrderFiles": [
                    "profile-data/plugin-order/plugins.txt",
                    "profile-data/plugin-order/loadorder.txt",
                ],
            }}},
        }
        plugins_source = b"# MO2 profile\n*EnabledMaster.esm\nDisabledPatch.esp\n*EnabledLight.esl\n"
        order_source = b"EnabledMaster.esm\nDisabledPatch.esp\nEnabledLight.esl\n"
        members = {
            "profile-data/plugin-order/plugins.txt": plugins_source,
            "profile-data/plugin-order/loadorder.txt": order_source,
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_data = root / "Vortex"
            target = user_data / "skyrimse" / "profiles" / "imported-profile"
            target.mkdir(parents=True)
            stats = write_profile_payload_to_vortex(
                user_data, "skyrimse", "Skyrim Special Edition", "imported-profile",
                target, profile, members,
                {"plugin_order": True, "save_games": False, "game_settings": False}, LOGGER,
            )
            expected_vortex_plugins = (
                b"# MO2 profile\n*EnabledMaster.esm\n*DisabledPatch.esp\n*EnabledLight.esl\n"
            )
            self.assertEqual((target / "plugins.txt").read_bytes(), expected_vortex_plugins)
            self.assertEqual((target / "loadorder.txt").read_bytes(), order_source)
            self.assertTrue(stats["pluginActivationImported"])
            self.assertTrue(stats["pluginActivationVerified"])
            self.assertTrue(stats["pluginOrderVerified"])
            diagnostics = stats["pluginActivationDiagnostics"]
            self.assertTrue(diagnostics["diskReadbackVerified"])
            self.assertEqual(diagnostics["sourcePluginEntries"], 3)
            self.assertEqual(diagnostics["sourceEnabledPlugins"], 3)
            self.assertEqual(diagnostics["targetEnabledPlugins"], 3)
            self.assertEqual(diagnostics["sourceLoadOrderEntries"], 3)
            self.assertEqual(stats["pluginActivationFormat"], "gamebryo_all_listed_plugins_active")
            self.assertEqual(stats["pluginEntriesNewlyMarkedActive"], 1)
            self.assertEqual(stats["pluginEntriesLeftDisabled"], 0)

    def test_mo2_to_vortex_fallback_plugins_text_gets_activation_stars(self):
        profile = {
            "manager": "mo2",
            "settings": {"pluginsTxt": "# generated\nSkyrim.esm\nExample.esp\n"},
            "extensions": {"transferBridge": {"profileData": {
                "localSaves": False,
                "localSettings": False,
                "saveFiles": [],
                "gameSettingsFiles": [],
                "pluginOrderFiles": [],
            }}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_data = root / "Vortex"
            target = user_data / "skyrimse" / "profiles" / "fallback-profile"
            target.mkdir(parents=True)
            stats = write_profile_payload_to_vortex(
                user_data, "skyrimse", "Skyrim Special Edition", "fallback-profile",
                target, profile, {},
                {"plugin_order": True, "save_games": False, "game_settings": False}, LOGGER,
            )
            self.assertEqual(
                (target / "plugins.txt").read_bytes(),
                b"# generated\n*Skyrim.esm\n*Example.esp\n",
            )
            self.assertTrue(stats["pluginActivationVerified"])
            self.assertEqual(stats["pluginEntriesWritten"], 2)
            self.assertEqual(stats["pluginEntriesMarkedActive"], 2)

    def test_starfield_mo2_to_vortex_preserves_explicit_disabled_plugins(self):
        profile = {
            "manager": "mo2",
            "extensions": {"transferBridge": {"profileData": {
                "localSaves": False,
                "localSettings": False,
                "saveFiles": [],
                "gameSettingsFiles": [],
                "pluginOrderFiles": ["profile-data/plugin-order/plugins.txt"],
            }}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_data = root / "Vortex"
            target = user_data / "starfield" / "profiles" / "starfield-profile"
            target.mkdir(parents=True)
            stats = write_profile_payload_to_vortex(
                user_data, "starfield", "Starfield", "starfield-profile", target,
                profile, {"profile-data/plugin-order/plugins.txt": b"*Enabled.esm\nDisabled.esp\n"},
                {"plugin_order": True, "save_games": False, "game_settings": False}, LOGGER,
            )
            self.assertEqual(
                (target / "plugins.txt").read_bytes(),
                b"*Enabled.esm\nDisabled.esp\n",
            )
            diagnostics = stats["pluginActivationDiagnostics"]
            self.assertEqual(diagnostics["targetEnabledPlugins"], 1)
            self.assertEqual(stats["pluginEntriesLeftDisabled"], 1)

    def test_vortex_writer_reads_back_mo2_files_and_preserves_activation(self):
        try:
            import yaml  # noqa: F401
        except ImportError:
            self.skipTest("PyYAML unavailable in this test environment")
        profile = {
            "pluginOrder": ["B.esp", "A.esm", "C.esl"],
            "extensions": {"transferBridge": {"profileData": {
                "localSaves": False,
                "localSettings": False,
                "saveFiles": [],
                "gameSettingsFiles": [],
                "pluginOrderFiles": [
                    "profile-data/plugin-order/plugins.txt",
                    "profile-data/plugin-order/loadorder.txt",
                ],
            }}},
        }
        members = {
            "profile-data/plugin-order/plugins.txt": b"*A.esm\nB.esp\n*C.esl\n",
            "profile-data/plugin-order/loadorder.txt": b"B.esp\nA.esm\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            stats = write_profile_payload_to_mo2(
                target, profile, members,
                {"plugin_order": True, "save_games": False, "game_settings": False},
                LOGGER, source_manager="vortex",
            )
            self.assertTrue(stats["pluginActivationImported"])
            self.assertTrue(stats["pluginActivationDiagnostics"]["diskReadbackVerified"])
            self.assertTrue(stats["pluginActivationVerified"])
            self.assertTrue(stats["pluginOrderVerified"])
            self.assertEqual(stats["pluginActivationDiagnostics"]["diskEnabledPlugins"], 2)
            self.assertEqual(stats["pluginActivationDiagnostics"]["sourceExplicitDisabledPluginCount"], 1)
            generated = (target / "plugins.txt").read_text(encoding="utf-8")
            self.assertIn("*A.esm", generated)
            self.assertIn("B.esp", generated)
            self.assertNotIn("*B.esp", generated)
            self.assertEqual(
                (target / "loadorder.txt").read_text(encoding="utf-8").splitlines(),
                ["B.esp", "A.esm", "C.esl"],
            )

    def test_vortex_profile_capture_discovers_skyrim_ccc_and_marks_implicit_plugins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "Skyrim Special Edition"
            game_dir.mkdir()
            (game_dir / "Skyrim.ccc").write_text(
                "ccBGSSSE001-Fish.esm\nccQDRSSE001-SurvivalMode.esl\n",
                encoding="utf-8",
            )
            profile_dir = root / "vortex" / "skyrimse" / "profiles" / "profile123"
            profile_dir.mkdir(parents=True)
            plugins = b"*MyMod.esp\nDisabledMod.esp\n"
            order = (
                "Skyrim.esm\nUpdate.esm\nDawnguard.esm\nHearthFires.esm\n"
                "Dragonborn.esm\nccBGSSSE001-Fish.esm\nccQDRSSE001-SurvivalMode.esl\n"
                "MyMod.esp\nDisabledMod.esp\n"
            ).encode("utf-8")
            (profile_dir / "plugins.txt").write_bytes(plugins)
            (profile_dir / "loadorder.txt").write_bytes(order)
            state = {"settings": {"gameMode": {"discovered": {
                "skyrimse": {"path": str(game_dir)}
            }}}}
            metadata, members = capture_vortex_profile_payload(
                root / "vortex", "skyrimse", "Skyrim Special Edition", "profile123", {},
                {"plugin_order": True, "save_games": False, "game_settings": False}, LOGGER, state=state,
            )
            expected_implicit = [
                "Skyrim.esm", "Update.esm", "Dawnguard.esm", "HearthFires.esm",
                "Dragonborn.esm", "ccBGSSSE001-Fish.esm", "ccQDRSSE001-SurvivalMode.esl",
            ]
            self.assertEqual(metadata["implicitPluginNames"], expected_implicit)
            self.assertEqual(metadata["implicitPluginSource"], "game_primary_plugins+Skyrim.ccc")
            target = root / "mo2-profile"
            target.mkdir()
            profile = {"manager": "vortex", "extensions": {"transferBridge": {
                "profileData": metadata
            }}}
            stats = write_profile_payload_to_mo2(
                target, profile, members,
                {"plugin_order": True, "save_games": False, "game_settings": False},
                LOGGER, source_manager="vortex",
            )
            plugin_text = (target / "plugins.txt").read_text(encoding="utf-8")
            loadorder_text = (target / "loadorder.txt").read_text(encoding="utf-8").splitlines()
            self.assertNotIn("Skyrim.esm", plugin_text)
            self.assertNotIn("ccBGSSSE001-Fish.esm", plugin_text)
            self.assertIn("*MyMod.esp", plugin_text)
            self.assertIn("DisabledMod.esp", plugin_text.splitlines())
            self.assertEqual(loadorder_text, [line for line in order.decode("utf-8").splitlines()])
            self.assertEqual(stats["pluginActivationDiagnostics"]["implicitAutoLoadedPluginCount"], 7)
            self.assertTrue(stats["pluginActivationDiagnostics"]["diskReadbackVerified"])

    def test_vortex_profile_capture_includes_plugins_activation_and_order_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_data = Path(tmp)
            profile_dir = user_data / "skyrimse" / "profiles" / "profile123"
            profile_dir.mkdir(parents=True)
            plugins_source = b"*Skyrim.esm\nUpdate.esm\n*MyMod.esp\n"
            order_source = b"Skyrim.esm\nUpdate.esm\nMyMod.esp\n"
            (profile_dir / "plugins.txt").write_bytes(plugins_source)
            (profile_dir / "loadorder.txt").write_bytes(order_source)
            metadata, members = capture_vortex_profile_payload(
                user_data, "skyrimse", "Skyrim Special Edition", "profile123", {},
                {"plugin_order": True, "save_games": False, "game_settings": False}, LOGGER,
            )
            self.assertEqual(
                metadata["pluginOrderFiles"],
                ["profile-data/plugin-order/loadorder.txt", "profile-data/plugin-order/plugins.txt"],
            )
            self.assertEqual(members["profile-data/plugin-order/plugins.txt"], plugins_source)
            self.assertEqual(members["profile-data/plugin-order/loadorder.txt"], order_source)

    def test_non_vortex_source_keeps_plugin_files_byte_for_byte(self):
        profile = {
            "extensions": {"transferBridge": {"profileData": {
                "localSaves": False, "localSettings": False,
                "saveFiles": [], "gameSettingsFiles": [],
                "pluginOrderFiles": ["profile-data/plugin-order/plugins.txt"],
            }}},
        }
        original = b"# MO2 native format\r\n*A.esm\r\n"
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            stats = write_profile_payload_to_mo2(
                target, profile, {"profile-data/plugin-order/plugins.txt": original},
                {"plugin_order": True, "save_games": False, "game_settings": False},
                LOGGER, source_manager="mo2",
            )
            self.assertEqual((target / "plugins.txt").read_bytes(), original)
            self.assertTrue(stats["pluginActivationImported"])

    def test_disabled_plugin_order_selection_does_not_use_snapshot_fallbacks(self):
        profile = {
            "pluginOrder": ["A.esm"],
            "settings": {"pluginsTxt": "*A.esm\n"},
            "extensions": {"transferBridge": {"profileData": {
                "localSaves": False, "localSettings": False,
                "saveFiles": [], "gameSettingsFiles": [], "pluginOrderFiles": [],
            }}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            stats = write_profile_payload_to_mo2(
                target, profile, {},
                {"plugin_order": False, "save_games": False, "game_settings": False},
                LOGGER, source_manager="vortex",
            )
            self.assertFalse(stats["pluginActivationImported"])
            self.assertFalse((target / "plugins.txt").exists())
            self.assertFalse((target / "loadorder.txt").exists())


    def test_missing_optional_profile_save_folder_is_info_not_transfer_warning(self):
        import io
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            user_data = root / "Vortex"
            profile_dir = user_data / "skyrimse" / "profiles" / "profile-no-saves"
            profile_dir.mkdir(parents=True)
            documents = root / "Documents"
            documents.mkdir()
            stream = io.StringIO()
            test_logger = logging.getLogger("test.profile-saves-no-folder")
            test_logger.handlers.clear()
            test_logger.propagate = False
            test_logger.setLevel(logging.DEBUG)
            handler = logging.StreamHandler(stream)
            handler.setLevel(logging.DEBUG)
            test_logger.addHandler(handler)
            try:
                with patch.dict("os.environ", {"USERPROFILE": str(root), "HOME": str(root)}, clear=False):
                    with patch.object(Path, "home", return_value=root):
                        metadata, members = capture_vortex_profile_payload(
                            user_data, "skyrimse", "Skyrim Special Edition", "profile-no-saves", 
                            {"local_saves": True},
                            {"plugin_order": False, "save_games": True, "game_settings": False},
                            test_logger,
                        )
            finally:
                test_logger.removeHandler(handler)
                handler.close()

            log_text = stream.getvalue()
            self.assertTrue(metadata["localSaves"])
            self.assertEqual(metadata["saveFiles"], [])
            self.assertEqual(members, {})
            self.assertIn("no existing profile-specific save directory was found", log_text)
            self.assertNotIn("WARNING", log_text)
            self.assertNotIn("ERROR", log_text)


if __name__ == "__main__":
    unittest.main()
