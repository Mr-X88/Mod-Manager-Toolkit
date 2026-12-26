# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import csv
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge.mod_matching import ModMatchingContext
from mo2_vortex_bridge import vortex_direct
from mo2_vortex_bridge.vortex_direct import (
    _apply_mo2_priority_conflict_rule,
    _build_mo2_overwrite_analysis,
    _map_preserved_vortex_rules as _map_preserved_vortex_rules_impl,
    _mo2_profile_priority_sort_key,
    _refresh_mo2_overwrite_analysis_statuses,
    _write_mo2_overwrite_analysis_files,
)

def _map_preserved_vortex_rules(records_by_ref, legacy_projection, *args, **kwargs):
    """Adapt historical unit-test fixtures to the current central-map API."""
    if "mod_mapping_by_ref" not in kwargs:
        kwargs["mod_mapping_by_ref"] = {
            str(source_ref): {"target": {"storageKey": str(target_key)}}
            for source_ref, target_key in (legacy_projection or {}).items()
            if target_key not in (None, "")
        }
    kwargs.setdefault("include_requires_recommends", bool(kwargs.get("include_dependencies", True)))
    return _map_preserved_vortex_rules_impl(records_by_ref, *args, **kwargs)


LOGGER = logging.getLogger("test.mo2-overwrite-reconstruction")
LOGGER.addHandler(logging.NullHandler())
DEFAULT_ROWS = [["file_id", "nexus_mod_id"], ["archive_filename", "archive_file_size"], ["name", "version"]]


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


class Mo2OverwriteEvidenceTests(unittest.TestCase):
    def test_order_rule_phase_switch_is_exclusive_in_both_modes(self):
        relationships = [
            {"type": "after", "sourceModRef": "target-a", "targetModRef": "target-b", "variant": 1},
            {"type": "conflicts", "sourceModRef": "target-a", "targetModRef": "target-b", "variant": 1},
        ]

        def run_mode(profile_scoped: bool):
            patch_data = {"persistent": {
                "mods": {"skyrimse": {
                    "target-a": {"attributes": {"modName": "A", "version": "1.0"}, "rules": []},
                    "target-b": {"attributes": {"modName": "B", "version": "1.0"}, "rules": []},
                }},
                "profiles": {"profile-id": {
                    "name": "Imported profile",
                    "modState": {"target-a": {"enabled": True}, "target-b": {"enabled": True}},
                    "features": {},
                }},
            }}
            manifest = {"source": {"manager": "mo2"}}
            report = {
                "profileId": "profile-id", "profileName": "Imported profile", "gameId": "skyrimse",
                "modRulesIncluded": True, "mo2FileConflictRulesEnabled": False,
            }
            target_state = {"persistent": {"mods": {"skyrimse": {}}, "profiles": {}}}
            with patch.object(vortex_direct, "USE_PROFILE_SCOPED_VORTEX_ORDER_RULES", profile_scoped), \
                 patch.object(vortex_direct, "_collect_mo2_source_profile_variant1_rules", return_value=relationships):
                result = vortex_direct._apply_mo2_profile_scoped_relationships(
                    manifest, report, patch_data, target_state, Path("."), LOGGER,
                )
            return patch_data, result

        self.assertFalse(vortex_direct.USE_PROFILE_SCOPED_VORTEX_ORDER_RULES)
        global_patch, global_result = run_mode(False)
        global_profile_rules = global_patch["persistent"]["profiles"]["profile-id"]["features"][
            "mmtProfileRelationships"]["profileTransfers"]["transfer-profile-id"]["rules"]
        self.assertEqual([rule["type"] for rule in global_profile_rules], ["conflicts"])
        self.assertIn({"type": "after", "reference": {"id": "target-b"},
                       "extra": {"mmtOrigin": "mo2-profile-transfer"}},
                      global_patch["persistent"]["mods"]["skyrimse"]["target-a"]["rules"])
        self.assertEqual(global_result["orderRuleStorageMode"], "global_native")
        self.assertEqual(global_result["globalOrderRulesCreated"], 1)

        profile_patch, profile_result = run_mode(True)
        profile_rules = profile_patch["persistent"]["profiles"]["profile-id"]["features"][
            "mmtProfileRelationships"]["profileTransfers"]["transfer-profile-id"]["rules"]
        self.assertEqual([rule["type"] for rule in profile_rules], ["after", "conflicts"])
        self.assertEqual(profile_patch["persistent"]["mods"]["skyrimse"]["target-a"]["rules"], [])
        self.assertEqual(profile_result["orderRuleStorageMode"], "profile_scoped")
        self.assertEqual(profile_result["globalOrderRulesCreated"], 0)

    def test_reports_full_shared_file_list_and_priority_winner_for_each_mod_pair(self):
        entries = [
            {"modRef": "low", "priority": 10},
            {"modRef": "middle", "priority": 20},
            {"modRef": "high", "priority": 30},
        ]
        records = {
            "low": {"name": "Low Mod"},
            "middle": {"name": "Middle Mod"},
            "high": {"name": "High Mod"},
        }
        targets = {"low": "target-low", "middle": "target-middle", "high": "target-high"}
        path_owners = {
            "meshes/shared.nif": ["low", "middle", "high"],
            "textures/shared.dds": ["low", "middle"],
            "scripts/unique.pex": ["high"],
        }
        path_display = {
            "meshes/shared.nif": "Meshes/Shared.nif",
            "textures/shared.dds": "Textures/Shared.dds",
            "scripts/unique.pex": "Scripts/Unique.pex",
        }

        analysis, pairs, edges = _build_mo2_overwrite_analysis(
            entries, path_owners, path_display, records, targets,
            {"low": 10, "middle": 20, "high": 30}, set(),
        )

        self.assertEqual(analysis["status"], "complete")
        self.assertEqual(analysis["conflictingFilePaths"], 2)
        self.assertEqual(analysis["ambiguousConflictPaths"], 0)
        self.assertEqual(len(pairs), 3)
        by_refs = {
            (item["loserSourceRef"], item["winnerSourceRef"]): item
            for item in analysis["pairs"]
        }
        self.assertEqual(by_refs[("low", "middle")]["sharedFileCount"], 2)
        self.assertEqual(
            by_refs[("low", "middle")]["sharedFiles"],
            ["Meshes/Shared.nif", "Textures/Shared.dds"],
        )
        self.assertEqual(by_refs[("middle", "high")]["sharedFiles"], ["Meshes/Shared.nif"])
        self.assertEqual(by_refs[("low", "high")]["sharedFiles"], ["Meshes/Shared.nif"])
        self.assertEqual(edges[("target-middle", "target-low")], {
            "Meshes/Shared.nif", "Textures/Shared.dds",
        })
        self.assertEqual(edges[("target-high", "target-middle")], {"Meshes/Shared.nif"})
        self.assertEqual(edges[("target-high", "target-low")], {"Meshes/Shared.nif"})
        winning_file = next(item for item in analysis["conflictingFiles"] if item["path"] == "Meshes/Shared.nif")
        self.assertEqual(winning_file["winner"]["name"], "High Mod")
        self.assertEqual([item["name"] for item in winning_file["overwrittenMods"]], ["Middle Mod", "Low Mod"])
        summary_by_ref = {item["sourceRef"]: item for item in analysis["mods"]}
        self.assertEqual(summary_by_ref["high"]["overwritesModCount"], 2)
        self.assertEqual(summary_by_ref["high"]["overwritesFileCount"], 1)
        self.assertEqual(summary_by_ref["high"]["overwritesFileRelationshipCount"], 2)
        self.assertEqual(summary_by_ref["low"]["overwrittenByModCount"], 2)
        self.assertEqual(summary_by_ref["middle"]["overwrittenBy"][0]["mod"], "High Mod")

    def test_malformed_mo2_priorities_sort_last_without_aborting_transfer(self):
        entries = [
            {"modRef": "missing", "priority": None},
            {"modRef": "higher", "priority": "20"},
            {"modRef": "invalid", "priority": "not-a-number"},
            {"modRef": "lower", "priority": 10},
        ]
        self.assertEqual(
            [item["modRef"] for item in sorted(entries, key=_mo2_profile_priority_sort_key)],
            ["lower", "higher", "invalid", "missing"],
        )

    def test_unmapped_active_mods_remain_in_overwrite_report_without_creating_rule_edges(self):
        analysis, pairs, edges = _build_mo2_overwrite_analysis(
            [{"modRef": "mapped", "priority": 10}, {"modRef": "unmapped", "priority": 20}],
            {"meshes/shared.nif": ["mapped", "unmapped"]},
            {"meshes/shared.nif": "Meshes/Shared.nif"},
            {"mapped": {"name": "Mapped Mod"}, "unmapped": {"name": "Unmapped Mod"}},
            {"mapped": "target-mapped"},
            {"mapped": 10, "unmapped": 20}, set(),
        )
        self.assertEqual(pairs, set())
        self.assertEqual(edges, {})
        self.assertEqual(analysis["resolvedPairCount"], 0)
        pair = analysis["pairs"][0]
        self.assertEqual(pair["targetMappingStatus"], "missing_target_mapping")
        self.assertEqual(pair["vortexRuleStatus"], "unresolved_target_mapping")
        mod_by_ref = {item["sourceRef"]: item for item in analysis["mods"]}
        self.assertEqual(mod_by_ref["unmapped"]["overwritesModCount"], 1)
        self.assertEqual(mod_by_ref["unmapped"]["overwrittenByModCount"], 0)
        self.assertEqual(mod_by_ref["mapped"]["overwrittenByModCount"], 1)
        self.assertEqual(analysis["conflictingFiles"][0]["path"], "Meshes/Shared.nif")

    def test_equal_or_missing_mo2_priorities_are_reported_but_do_not_create_rules(self):
        entries = [
            {"modRef": "one", "priority": 10},
            {"modRef": "two", "priority": 10},
            {"modRef": "three"},
        ]
        records = {key: {"name": key.title()} for key in ("one", "two", "three")}
        targets = {key: f"target-{key}" for key in records}
        analysis, pairs, edges = _build_mo2_overwrite_analysis(
            entries,
            {"meshes/ambiguous.nif": ["one", "two"], "textures/missing-priority.dds": ["one", "three"]},
            {"meshes/ambiguous.nif": "meshes/ambiguous.nif", "textures/missing-priority.dds": "textures/missing-priority.dds"},
            records, targets, {"one": 10, "two": 10}, {"three"},
        )
        self.assertEqual(analysis["priorityStatus"], "ambiguous")
        self.assertEqual(analysis["ambiguousConflictPaths"], 2)
        self.assertEqual(pairs, set())
        self.assertEqual(edges, {})
        self.assertEqual({item["reason"] for item in analysis["ambiguousFiles"]}, {
            "duplicate_mo2_priority", "missing_mo2_priority",
        })

    def test_final_rule_status_is_reflected_in_per_mod_and_per_file_views(self):
        analysis, _pairs, _edges = _build_mo2_overwrite_analysis(
            [{"modRef": "low", "priority": 10}, {"modRef": "high", "priority": 20}],
            {"meshes/shared.nif": ["low", "high"]},
            {"meshes/shared.nif": "Meshes/Shared.nif"},
            {"low": {"name": "Low"}, "high": {"name": "High"}},
            {"low": "target-low", "high": "target-high"},
            {"low": 10, "high": 20}, set(),
        )
        analysis["pairs"][0]["vortexRuleStatus"] = "created_from_mo2_overwrite_evidence"
        _refresh_mo2_overwrite_analysis_statuses(analysis)
        high_summary = next(item for item in analysis["mods"] if item["sourceRef"] == "high")
        low_summary = next(item for item in analysis["mods"] if item["sourceRef"] == "low")
        self.assertEqual(high_summary["overwrites"][0]["vortexRuleStatus"], "created_from_mo2_overwrite_evidence")
        self.assertEqual(low_summary["overwrittenBy"][0]["vortexRuleStatus"], "created_from_mo2_overwrite_evidence")
        self.assertEqual(analysis["conflictingFiles"][0]["overwrittenMods"][0]["vortexRuleStatus"], "created_from_mo2_overwrite_evidence")

    def test_exports_machine_readable_json_and_one_csv_row_per_shared_file(self):
        analysis, _pairs, _edges = _build_mo2_overwrite_analysis(
            [{"modRef": "a", "priority": 1}, {"modRef": "b", "priority": 2}],
            {"meshes/a.nif": ["a", "b"], "textures/b.dds": ["a", "b"]},
            {"meshes/a.nif": "meshes/a.nif", "textures/b.dds": "textures/b.dds"},
            {"a": {"name": "A"}, "b": {"name": "B"}},
            {"a": "target-a", "b": "target-b"},
            {"a": 1, "b": 2}, set(),
        )
        with tempfile.TemporaryDirectory() as temp:
            written = _write_mo2_overwrite_analysis_files(Path(temp), "run123", analysis, LOGGER)
            self.assertTrue(Path(written["json"]).is_file())
            self.assertTrue(Path(written["csv"]).is_file())
            with Path(written["csv"]).open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 2)
            self.assertEqual({row["file_path"] for row in rows}, {"meshes/a.nif", "textures/b.dds"})
            self.assertTrue(all(row["winner_mod"] == "B" and row["loser_mod"] == "A" for row in rows))

    def test_mo2_file_evidence_skips_historical_vortex_rule_with_opposite_winner(self):
        owner = _manifest_mod("A", "1.0", "A.7z", key="source-a", rules=[{
            "type": "after",
            "reference": {
                "id": "source-b-vortex-key",
                "customFileName": "B",
                "version": "1.0",
            },
        }])
        target = _manifest_mod("B", "1.0", "B.7z", key="source-b", vortex_key="source-b-vortex-key")
        new_mods = {
            "target-a": {"rules": []},
            "target-b": {"rules": []},
        }
        matching = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        matching.add_vortex_targets({
            "target-a": _vortex_target("A", "1.0", "A.7z"),
            "target-b": _vortex_target("B", "1.0", "B.7z"),
        })
        conflicts = []
        added, skipped = _map_preserved_vortex_rules(
            {"source-a": owner, "source-b": target},
            {"source-a": "target-a", "source-b": "target-b"},
            new_mods, {}, True, LOGGER,
            active_source_refs={"source-a", "source-b"},
            matching_context=matching,
            target_profile_mod_ids={"target-a", "target-b"},
            mo2_overwrite_edges={("target-b", "target-a"): {"meshes/shared.nif"}},
            mo2_overwrite_rule_conflicts=conflicts,
        )
        self.assertEqual((added, skipped), (1, 0))
        self.assertEqual(new_mods["target-a"]["rules"], [
            {"type": "after", "reference": {"id": "target-b", "customFileName": "B", "version": "1.0"}},
        ])
        self.assertEqual(conflicts, [])

    def test_profile_preparation_scans_active_mo2_folders_and_creates_winner_after_loser_rule(self):
        records = []
        profile_mods = []
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_mods_root = root / "MO2" / "mods"
            low_folder = source_mods_root / "Low Priority Mod"
            high_folder = source_mods_root / "High Priority Mod"
            low_folder.mkdir(parents=True)
            high_folder.mkdir(parents=True)
            (low_folder / "meshes").mkdir()
            (high_folder / "meshes").mkdir()
            (low_folder / "meshes" / "shared.nif").write_bytes(b"low")
            (high_folder / "meshes" / "shared.nif").write_bytes(b"high")
            (low_folder / "textures").mkdir()
            (low_folder / "textures" / "low.dds").write_bytes(b"low-only")
            (high_folder / "textures").mkdir()
            (high_folder / "textures" / "high.dds").write_bytes(b"high-only")

            for source_ref, name, folder, archive in (
                ("low", "Low Priority Mod", "Low Priority Mod", "low-100-1-0.7z"),
                ("high", "High Priority Mod", "High Priority Mod", "high-200-1-0.7z"),
            ):
                records.append({
                    "id": source_ref,
                    "name": name,
                    "version": "1.0",
                    "archive": {"fileName": archive, "fileMD5": source_ref, "sizeBytes": 3},
                    "identifiers": {"nexusModId": 100 if source_ref == "low" else 200, "nexusFileId": 1},
                    "extensions": {
                        "mo2": {"sourceFolderName": folder},
                        "vortex": {
                            "vortexModKey": f"source-{source_ref}",
                            "modRules": ([
                                {"type": "after", "reference": {"id": "source-high"}},
                                {"type": "requires", "reference": {"id": "source-high"}},
                                {"type": "recommends", "reference": {"id": "source-high"}},
                            ] if source_ref == "low" else []),
                        },
                    },
                })
            profile_mods = [
                {"modRef": "low", "enabled": True, "priority": 10},
                {"modRef": "high", "enabled": True, "priority": 20},
            ]
            manifest = {
                "source": {"manager": "mo2"},
                "game": {"domain": "skyrimse"},
                "profiles": [{"name": "MO2 Profile", "mods": profile_mods}],
                "mods": records,
                "extensions": {"transferSelection": {
                    "profile_membership": True, "dependencies": True,
                    "requires_recommends": True,
                }},
            }
            staging_root = root / "Vortex" / "mods" / "skyrimse"
            patch_data, report, temporary_folders, new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest,
                source_root=root / "MO2",
                target_state={"persistent": {"mods": {"skyrimse": {}}, "profiles": {}, "downloads": {"files": {}}}, "settings": {}},
                game_id="skyrimse",
                staging_root=staging_root,
                target_profile_name="Imported profile",
                use_hardlinks=False,
                logger=LOGGER,
                include_mod_rules=True,
                include_mo2_file_conflict_rules=True,
                include_mod_files=True,
                defer_profile_activation=True,
                source_mods_root_override=source_mods_root,
            )
            self.addCleanup(lambda: [__import__("shutil").rmtree(path, ignore_errors=True) for path in temporary_folders])
            mapping_summary = report["modMappingTableSummary"]
            self.assertEqual(mapping_summary["sourceMods"], 2)
            self.assertEqual(mapping_summary["mappedSourceMods"], 2)
            self.assertEqual(mapping_summary["matchingEvaluations"], 2)
            mapping_by_ref = {item["sourceRef"]: item for item in report["modMappingTable"]}
            self.assertEqual(mapping_by_ref["low"]["status"], "created_new_vortex_target")
            self.assertEqual(mapping_by_ref["high"]["status"], "created_new_vortex_target")
            self.assertEqual(mapping_by_ref["low"]["target"]["storageKey"], report["modStorageKeyBySourceRef"]["low"])
            self.assertEqual(mapping_by_ref["high"]["target"]["storageKey"], report["modStorageKeyBySourceRef"]["high"])
            self.assertEqual(mapping_by_ref["low"]["source"]["allIdentifiers"]["nexusModId"], 100)
            self.assertEqual(mapping_by_ref["high"]["source"]["allIdentifiers"]["nexusModId"], 200)
            analysis = report["mo2OverwriteAnalysis"]
            self.assertEqual(analysis["status"], "complete")
            self.assertEqual(analysis["scannedMods"], 2)
            self.assertEqual(analysis["conflictingFilePaths"], 1)
            pair = analysis["pairs"][0]
            self.assertEqual((pair["loserMod"], pair["winnerMod"]), ("Low Priority Mod", "High Priority Mod"))
            self.assertEqual(pair["sharedFiles"], ["meshes/shared.nif"])
            self.assertEqual(pair["vortexRuleStatus"], "pending_target_staging_scan")
            self.assertEqual(pair["winnerTargetFileMaterialization"]["mode"], "staged_new_vortex_mod_from_mo2")
            self.assertTrue(pair["winnerTargetFileMaterialization"]["sourceFilesStaged"])
            self.assertEqual(report["mo2OverwriteRulesCreated"], 0)
            self.assertEqual(report["mo2OverwriteRulesPending"], 1)
            self.assertFalse(report["vortexRuleRebuildDiagnostics"]["sourceVortexRulesRestored"])
            self.assertTrue(report["vortexRuleRebuildDiagnostics"]["sourceVortexRulesIgnoredByDirection"])
            self.assertFalse(report["vortexRuleRebuildDiagnostics"]["sourceVortexOrderRulesRestored"])
            self.assertTrue(report["vortexRuleRebuildDiagnostics"]["sourceVortexDependencyRulesSelected"])
            self.assertEqual(report["vortexRuleRebuildDiagnostics"]["sourceVortexDependencyRulesFound"], 2)
            self.assertEqual(report["vortexRuleRebuildDiagnostics"]["sourceVortexDependencyRulesAdded"], 2)
            self.assertEqual(report["vortexRuleRebuildDiagnostics"]["sourceVortexOrderRulesSkippedByDirection"], 1)
            self.assertEqual(report["preservedVortexRulesAdded"], 2)
            target_mods = patch_data["persistent"]["mods"]["skyrimse"]
            high_key = report["modStorageKeyBySourceRef"]["high"]
            low_key = report["modStorageKeyBySourceRef"]["low"]
            self.assertFalse(any(
                isinstance(rule, dict) and rule.get("type") in {"before", "after"}
                for record in target_mods.values() for rule in record.get("rules", [])
            ), "MO2 order evidence must not be written into global persistent.mods[].rules")
            self.assertIn({"type": "requires", "reference": {"id": high_key}}, target_mods[low_key]["rules"])
            self.assertIn({"type": "recommends", "reference": {"id": high_key}}, target_mods[low_key]["rules"])
            self.assertFalse(any(
                isinstance(rule, dict) and rule.get("type") == "after" and rule.get("reference", {}).get("id") == high_key
                for rule in target_mods[low_key]["rules"]
            ), "Historical source Vortex ordering must not be reintroduced for MO2 -> Vortex")
            high_summary = next(item for item in analysis["mods"] if item["sourceRef"] == "high")
            self.assertEqual(high_summary["overwrites"][0]["vortexRuleStatus"], "pending_target_staging_scan")

            backup_root = root / "staging-backup"
            vortex_direct._commit_staged_mod_folders(
                temporary_folders, report, staging_root, backup_root, LOGGER,
            )
            with patch.object(vortex_direct, "USE_PROFILE_SCOPED_VORTEX_ORDER_RULES", True):
                staging_result = vortex_direct._apply_mo2_profile_scoped_relationships(
                    manifest, report, patch_data,
                    {"persistent": {"mods": {"skyrimse": {}}, "profiles": {}}},
                    staging_root, LOGGER,
                )
            self.assertEqual(staging_result["variant2"]["variant1PairsSuppressed"], 1)
            self.assertEqual(staging_result["variant2"]["variant2RelationshipsGenerated"], 0)
            profile = patch_data["persistent"]["profiles"][report["profileId"]]
            relationship_feature = profile["features"]["mmtProfileRelationships"]
            transfer_rules = relationship_feature["profileTransfers"][f"transfer-{report['profileId']}"]["rules"]
            self.assertEqual(len(transfer_rules), 1)
            self.assertEqual(transfer_rules[0]["type"], "after")
            self.assertEqual(transfer_rules[0]["variant"], 1)
            self.assertEqual(transfer_rules[0]["sourceModRef"], low_key)
            self.assertEqual(transfer_rules[0]["targetModRef"], high_key)
            self.assertEqual(analysis["pairs"][0]["vortexRuleStatus"], "suppressed_by_variant1")
            self.assertEqual(report["mo2OverwriteRulesCreated"], 0)
            self.assertEqual(report["profileScopedVariant1RelationshipsCreated"], 1)
            self.assertEqual(report["profileScopedVariant2RelationshipsCreated"], 0)

    def test_three_mods_sharing_a_file_get_pairwise_profile_scoped_variant2_rules(self):
        records = []
        profile_mods = []
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_mods_root = root / "MO2" / "mods"
            for priority, source_ref, name in (
                (10, "low", "Low Priority Mod"),
                (20, "middle", "Middle Priority Mod"),
                (30, "high", "High Priority Mod"),
            ):
                folder = source_mods_root / name
                (folder / "meshes").mkdir(parents=True)
                (folder / "meshes" / "shared.nif").write_bytes(source_ref.encode("ascii"))
                records.append({
                    "id": source_ref,
                    "name": name,
                    "version": "1.0",
                    "archive": {"fileName": f"{source_ref}.7z", "fileMD5": source_ref, "sizeBytes": 3},
                    "identifiers": {"nexusModId": priority, "nexusFileId": 1},
                    "extensions": {
                        "mo2": {"sourceFolderName": name},
                        "vortex": {
                            "modRules": ([{"type": "conflict", "reference": {"id": "low"}}]
                                         if source_ref == "high" else []),
                        },
                    },
                })
                profile_mods.append({"modRef": source_ref, "enabled": True, "priority": priority})

            manifest = {
                "source": {"manager": "mo2"},
                "game": {"domain": "skyrimse"},
                "profiles": [{"name": "MO2 Profile", "mods": profile_mods}],
                "mods": records,
                "extensions": {"transferSelection": {
                    "profile_membership": True, "dependencies": False,
                }},
            }
            patch_data, report, temporary_folders, _new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest,
                source_root=root / "MO2",
                target_state={
                    "persistent": {"mods": {"skyrimse": {}}, "profiles": {}, "downloads": {"files": {}}},
                    "settings": {},
                },
                game_id="skyrimse",
                staging_root=root / "Vortex" / "mods" / "skyrimse",
                target_profile_name="Imported profile",
                use_hardlinks=False,
                logger=LOGGER,
                include_mod_rules=True,
                include_mo2_file_conflict_rules=True,
                include_mod_files=True,
                defer_profile_activation=True,
                source_mods_root_override=source_mods_root,
            )
            self.addCleanup(lambda: [__import__("shutil").rmtree(path, ignore_errors=True) for path in temporary_folders])

            analysis = report["mo2OverwriteAnalysis"]
            self.assertEqual(len(analysis["pairs"]), 3, "The full pairwise overwrite evidence must remain available")
            status_counts = {}
            for pair in analysis["pairs"]:
                status_counts[pair["vortexRuleStatus"]] = status_counts.get(pair["vortexRuleStatus"], 0) + 1
            self.assertEqual(status_counts.get("pending_target_staging_scan"), 3)
            self.assertEqual(report["mo2OverwriteRulesCreated"], 0)
            self.assertEqual(report["mo2OverwriteRulesPending"], 3)
            self.assertEqual(report["mo2OverwriteRulePairCandidates"], 3)
            self.assertEqual(report["mo2OverwriteRuleGraphTotalEntries"], 0)

            target_mods = patch_data["persistent"]["mods"]["skyrimse"]
            target_by_source = report["modStorageKeyBySourceRef"]
            self.assertFalse(any(
                isinstance(rule, dict) and rule.get("type") in {"before", "after"}
                for record in target_mods.values() for rule in record.get("rules", [])
            ), "Profile Transfer must keep MO2-derived ordering outside global Vortex mod records")

            backup_root = root / "staging-backup"
            vortex_direct._commit_staged_mod_folders(
                temporary_folders, report, root / "Vortex" / "mods" / "skyrimse",
                backup_root, LOGGER,
            )
            with patch.object(vortex_direct, "USE_PROFILE_SCOPED_VORTEX_ORDER_RULES", True):
                staging_result = vortex_direct._apply_mo2_profile_scoped_relationships(
                    manifest, report, patch_data,
                    {"persistent": {"mods": {"skyrimse": {}}, "profiles": {}}},
                    root / "Vortex" / "mods" / "skyrimse", LOGGER,
                )
            self.assertEqual(staging_result["variant2"]["actualOverlapPairCount"], 3)
            self.assertEqual(staging_result["variant2"]["variant2RelationshipsGenerated"], 3)
            profile = patch_data["persistent"]["profiles"][report["profileId"]]
            transfer_rules = profile["features"]["mmtProfileRelationships"]["profileTransfers"][
                f"transfer-{report['profileId']}"
            ]["rules"]
            self.assertEqual(len(transfer_rules), 4)
            self.assertEqual(sum(1 for rule in transfer_rules if rule.get("variant") == 2), 3)
            self.assertTrue(any(
                rule.get("type") == "conflicts"
                and rule.get("sourceModRef") == target_by_source["high"]
                and rule.get("targetModRef") == target_by_source["low"]
                for rule in transfer_rules
            ), "A Conflict relation is retained independently and must not suppress same-pair Variant 2")
            expected_direct_pairs = {
                ("middle", "low"), ("high", "middle"), ("high", "low"),
            }
            actual_direct_pairs = {
                (rule["sourceModRef"], rule["targetModRef"])
                for rule in transfer_rules if rule.get("variant") == 2
            }
            self.assertEqual(actual_direct_pairs, {
                (target_by_source["middle"], target_by_source["low"]),
                (target_by_source["high"], target_by_source["middle"]),
                (target_by_source["high"], target_by_source["low"]),
            })
            self.assertTrue(all(
                rule.get("confidence") == "verified_target_staging_overlap"
                for rule in transfer_rules if rule.get("variant") == 2
            ))
            self.assertEqual(report["profileScopedVariant1RelationshipsCreated"], 1)
            self.assertEqual(report["profileScopedVariant2RelationshipsCreated"], 3)
            self.assertEqual(report["profileOrderEnforcement"]["profileOrderEnforcementStatus"], "stored_only_stock_sorter_unsupported")
            self.assertFalse(report["profileOrderEnforcement"]["nativeProfileSorterSupported"])
            self.assertFalse(report["profileOrderEnforcement"]["nativeProfileSorterEnforced"])
            self.assertIn("NOT enforced", report["profileOrderEnforcementWarning"])
            self.assertIn("issues/25208", report["profileOrderEnforcementWarning"])
            self.assertTrue(all(
                pair["vortexRuleStatus"] == "stored_profile_scoped_variant2"
                for pair in analysis["pairs"]
            ))

    def test_post_install_variant2_skips_disabled_or_unknown_source_activation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staging_root = root / "Vortex" / "mods" / "skyrimse"
            for target_key in ("target-disabled", "target-unknown", "target-active"):
                folder = staging_root / target_key / "meshes"
                folder.mkdir(parents=True)
                (folder / "shared.nif").write_bytes(target_key.encode("ascii"))

            manifest = {
                "source": {"manager": "mo2"},
                "profiles": [{"mods": [
                    {"modRef": "disabled", "enabled": False, "priority": 10},
                    {"modRef": "unknown", "priority": 20},
                    {"modRef": "active", "enabled": True, "priority": 30},
                ]}],
                "mods": [],
            }
            target_mods = {
                "target-disabled": {"installationPath": "target-disabled", "attributes": {"fileName": "Disabled.7z"}},
                "target-unknown": {"installationPath": "target-unknown", "attributes": {"fileName": "Unknown.7z"}},
                "target-active": {"installationPath": "target-active", "attributes": {"fileName": "Active.7z"}},
            }
            patch_data = {"persistent": {
                "mods": {"skyrimse": target_mods},
                "profiles": {"profile-id": {
                    "name": "MO2 Profile",
                    "modState": {key: {"enabled": key == "target-active"} for key in target_mods},
                    "features": {},
                }},
            }}
            report = {
                "profileId": "profile-id", "profileName": "MO2 Profile", "gameId": "skyrimse",
                "modRulesIncluded": True, "mo2FileConflictRulesEnabled": True,
                "modStorageKeyBySourceRef": {
                    "disabled": "target-disabled", "unknown": "target-unknown", "active": "target-active",
                },
                "profileModStateByModKey": {key: {} for key in target_mods},
            }
            result = vortex_direct._apply_mo2_profile_scoped_relationships(
                manifest, report, patch_data,
                {"persistent": {"mods": {"skyrimse": {}}, "profiles": {}}},
                staging_root, LOGGER,
            )
            variant2 = result["variant2"]
            self.assertEqual(variant2["profileMembersConsidered"], 1)
            self.assertEqual(variant2["disabledOrUnknownActivation"], [
                {"sourceRef": "disabled", "reason": "source_mod_disabled"},
                {"sourceRef": "unknown", "reason": "source_activation_unknown"},
            ])
            self.assertEqual(variant2["actualOverlapPairCount"], 0)
            self.assertEqual(variant2["variant2RelationshipsGenerated"], 0)
            rules = patch_data["persistent"]["profiles"]["profile-id"]["features"][
                "mmtProfileRelationships"
            ]["profileTransfers"]["transfer-profile-id"]["rules"]
            self.assertEqual(rules, [])

    def test_ambiguous_destination_mapping_never_allocates_a_synthetic_storage_key(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_mods_root = root / "MO2" / "mods"
            source_folder = source_mods_root / "Ambiguous Mod"
            source_folder.mkdir(parents=True)
            record = {
                "id": "source-ambiguous", "name": "Ambiguous Mod", "version": "1.0",
                "archive": {"fileName": "Ambiguous.7z", "format": "7z"},
                "identifiers": {"nexusModId": 123, "nexusFileId": 456},
                "extensions": {"mo2": {"sourceFolderName": "Ambiguous Mod"}},
            }
            existing = {
                "target-one": _vortex_target("Ambiguous Mod", "1.0", "Ambiguous.7z"),
                "target-two": _vortex_target("Ambiguous Mod", "1.0", "Ambiguous.7z"),
            }
            manifest = {
                "source": {"manager": "mo2"}, "game": {"domain": "skyrimse"},
                "profiles": [{"name": "MO2 Profile", "mods": [
                    {"modRef": "source-ambiguous", "enabled": True, "priority": 1},
                ]}],
                "mods": [record],
                "extensions": {"transferSelection": {"profile_membership": True, "dependencies": False}},
            }
            with patch.object(
                ModMatchingContext, "find_candidates",
                return_value=[("target-one", existing["target-one"]), ("target-two", existing["target-two"])],
            ):
                patch_data, report, temporary_folders, _new_mods = vortex_direct._prepare_mod_entries(
                    manifest=manifest, source_root=root / "MO2",
                    target_state={"persistent": {"mods": {"skyrimse": existing}, "profiles": {}, "downloads": {"files": {}}}, "settings": {}},
                    game_id="skyrimse", staging_root=root / "Vortex" / "mods" / "skyrimse",
                    target_profile_name="Imported profile", use_hardlinks=False, logger=LOGGER,
                    include_mod_rules=True, include_mo2_file_conflict_rules=True,
                    include_mod_files=True, defer_profile_activation=True,
                    source_mods_root_override=source_mods_root,
                )
            self.addCleanup(lambda: [__import__("shutil").rmtree(path, ignore_errors=True) for path in temporary_folders])
            mapping = report["modMappingTable"][0]
            self.assertEqual(mapping["status"], "ambiguous_multiple_vortex_targets")
            self.assertIsNone(mapping["target"])
            self.assertEqual(mapping["matching"]["candidateCount"], 2)
            self.assertNotIn("source-ambiguous", report["modStorageKeyBySourceRef"])
            self.assertEqual(patch_data["persistent"]["mods"]["skyrimse"], {})
            self.assertFalse(any("--mvtb-" in key for key in report["modStorageKeyBySourceRef"].values()))

    def test_existing_vortex_folders_are_reused_unchanged_and_marked_in_analysis(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_mods_root = root / "MO2" / "mods"
            low_folder = source_mods_root / "Low Priority Mod"
            high_folder = source_mods_root / "High Priority Mod"
            for folder in (low_folder, high_folder):
                (folder / "meshes").mkdir(parents=True)
                (folder / "meshes" / "shared.nif").write_bytes(folder.name.encode("utf-8"))
            records = []
            for source_ref, name, folder, archive, nexus_id in (
                ("low", "Low Priority Mod", "Low Priority Mod", "low-100-1-0.7z", 100),
                ("high", "High Priority Mod", "High Priority Mod", "high-200-1-0.7z", 200),
            ):
                records.append({
                    "id": source_ref, "name": name, "version": "1.0",
                    "archive": {"fileName": archive, "fileMD5": source_ref, "sizeBytes": 3},
                    "identifiers": {"nexusModId": nexus_id, "nexusFileId": 1},
                    "extensions": {"mo2": {"sourceFolderName": folder}},
                })
            profile_mods = [
                {"modRef": "low", "enabled": True, "priority": 10},
                {"modRef": "high", "enabled": True, "priority": 20},
            ]
            manifest = {
                "source": {"manager": "mo2"}, "game": {"domain": "skyrimse"},
                "profiles": [{"name": "MO2 Profile", "mods": profile_mods}],
                "mods": records,
                "extensions": {"transferSelection": {"profile_membership": True, "dependencies": False}},
            }
            staging_root = root / "Vortex" / "mods" / "skyrimse"
            existing_mods = {}
            for source_ref, name, archive, nexus_id in (
                ("low", "Low Priority Mod", "low-100-1-0.7z", 100),
                ("high", "High Priority Mod", "high-200-1-0.7z", 200),
            ):
                target_key = f"target-{source_ref}"
                target_folder = staging_root / target_key / "meshes"
                target_folder.mkdir(parents=True)
                (target_folder / "shared.nif").write_bytes(b"existing-vortex-content")
                existing_mods[target_key] = {
                    "id": target_key, "state": "installed", "installationPath": target_key,
                    # A stale destination rule imposes the opposite of the MO2
                    # winner order. The selected rule family must be replaced.
                    "rules": ([{"type": "after", "reference": {"id": "target-high"}}]
                              if target_key == "target-low" else []),
                    "attributes": {
                        "modName": name, "customFileName": name, "version": "1.0",
                        "fileName": archive, "modId": nexus_id, "fileId": 1,
                    },
                }
            patch_data, report, temporary_folders, _new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest, source_root=root / "MO2",
                target_state={"persistent": {"mods": {"skyrimse": existing_mods}, "profiles": {}, "downloads": {"files": {}}}, "settings": {}},
                game_id="skyrimse", staging_root=staging_root, target_profile_name="Imported profile",
                use_hardlinks=False, logger=LOGGER, include_mod_rules=True,
                include_mo2_file_conflict_rules=True, include_mod_files=True,
                defer_profile_activation=True, source_mods_root_override=source_mods_root,
            )
            self.addCleanup(lambda: [__import__("shutil").rmtree(path, ignore_errors=True) for path in temporary_folders])
            self.assertEqual(report["modMappingTableSummary"]["sourceMods"], 2)
            self.assertEqual(report["modMappingTableSummary"]["mappedSourceMods"], 2)
            self.assertEqual(report["modMappingTableSummary"]["matchingEvaluations"], 2)
            mapping_by_ref = {item["sourceRef"]: item for item in report["modMappingTable"]}
            self.assertEqual(mapping_by_ref["low"]["status"], "matched_existing_vortex_mod")
            self.assertEqual(mapping_by_ref["high"]["status"], "matched_existing_vortex_mod")
            self.assertEqual(mapping_by_ref["low"]["target"]["storageKey"], "target-low")
            self.assertEqual(mapping_by_ref["low"]["target"]["identity"]["nexusModId"], 100)
            self.assertEqual(mapping_by_ref["low"]["target"]["identity"]["nexusFileId"], 1)
            analysis = report["mo2OverwriteAnalysis"]
            pair = analysis["pairs"][0]
            self.assertEqual(pair["vortexRuleStatus"], "pending_target_staging_scan")
            self.assertEqual(pair["winnerTargetFileMaterialization"]["mode"], "existing_vortex_folder_reused")
            self.assertFalse(pair["winnerTargetFileMaterialization"]["sourceFilesStaged"])
            self.assertEqual(report["mo2OverwriteRulesCreated"], 0)
            self.assertEqual((staging_root / "target-high" / "meshes" / "shared.nif").read_bytes(), b"existing-vortex-content")
            # Both existing global mod.rules arrays are preserved exactly. The
            # new relationship belongs only to the selected profile feature.
            self.assertEqual(patch_data["persistent"]["mods"]["skyrimse"]["target-low"]["rules"], [
                {"type": "after", "reference": {"id": "target-high"}},
            ])
            self.assertEqual(patch_data["persistent"]["mods"]["skyrimse"]["target-high"]["rules"], [])
            with patch.object(vortex_direct, "USE_PROFILE_SCOPED_VORTEX_ORDER_RULES", True):
                vortex_direct._apply_mo2_profile_scoped_relationships(
                    manifest, report, patch_data,
                    {"persistent": {"mods": {"skyrimse": existing_mods}, "profiles": {}}},
                    staging_root, LOGGER,
                )
            profile = patch_data["persistent"]["profiles"][report["profileId"]]
            transfer_rules = profile["features"]["mmtProfileRelationships"]["profileTransfers"][
                f"transfer-{report['profileId']}"
            ]["rules"]
            self.assertEqual(len(transfer_rules), 1)
            self.assertEqual(transfer_rules[0]["variant"], 2)
            self.assertEqual(transfer_rules[0]["sourceModRef"], "target-high")
            self.assertEqual(transfer_rules[0]["targetModRef"], "target-low")
            self.assertEqual(report["profileScopedVariant2RelationshipsCreated"], 1)

    def test_mo2_to_vortex_clears_opposite_rule_through_legacy_vortex_key_alias(self):
        # The target database can retain a rule whose reference still uses the
        # original Vortex storage key carried by the MO2 manifest. That key is
        # not necessarily the current Vortex key produced by Mod Matching.
        # The opposite rule must still be recognized as an internal mapped
        # relationship and removed before the authoritative MO2 priority edge
        # is reconstructed.
        low = _manifest_mod(
            "Fair Skin Complexion for CBBE v13.0", "13.0", "fair-skin-13.0.7z",
            key="mo2-fair-skin", vortex_key="legacy-vortex-fair-skin",
        )
        high = _manifest_mod(
            "(Body) 2k - The Eyes of Beauty Ai - Vanilla Replacer", "2.0",
            "eyes-beauty-2k.7z", key="mo2-eyes", vortex_key="legacy-vortex-eyes",
        )
        new_mods = {
            "target-fair-skin": {"rules": [{
                "type": "after",
                "reference": {
                    "id": "legacy-vortex-eyes",
                    "customFileName": "(Body) 2k - The Eyes of Beauty Ai - Vanilla Replacer",
                    "version": "2.0",
                },
            }]},
            "target-eyes": {"rules": []},
        }
        matching = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        matching.add_vortex_targets({
            "target-fair-skin": _vortex_target("Fair Skin Complexion for CBBE v13.0", "13.0", "fair-skin-13.0.7z"),
            "target-eyes": _vortex_target("(Body) 2k - The Eyes of Beauty Ai - Vanilla Replacer", "2.0", "eyes-beauty-2k.7z"),
        })
        diagnostics = {}
        added, skipped = _map_preserved_vortex_rules(
            {"mo2-fair-skin": low, "mo2-eyes": high},
            {"mo2-fair-skin": "target-fair-skin", "mo2-eyes": "target-eyes"},
            new_mods, {}, True, LOGGER,
            active_source_refs={"mo2-fair-skin", "mo2-eyes"},
            matching_context=matching,
            target_profile_mod_ids={"target-fair-skin", "target-eyes"},
            include_dependencies=False,
            rule_rebuild_diagnostics=diagnostics,
            restore_source_rules=False,
        )
        self.assertEqual((added, skipped), (0, 0))
        self.assertEqual(new_mods["target-fair-skin"]["rules"], [])
        self.assertEqual(diagnostics["oldTargetRulesResolvedThroughHistoricalVortexIdentity"], 1)

        # MO2 gives the higher-priority mod the single authoritative after rule.
        outcome = _apply_mo2_priority_conflict_rule(
            "target-fair-skin", "target-eyes", new_mods, {},
        )
        self.assertEqual(outcome, "added")
        self.assertEqual(new_mods["target-fair-skin"]["rules"], [])
        self.assertEqual(new_mods["target-eyes"]["rules"], [{
            "type": "after", "reference": {"id": "target-fair-skin"},
        }])

    def test_mo2_to_vortex_restores_preserved_native_dependency_rules_but_not_old_order_rules(self):
        owner = _manifest_mod(
            "Owner Mod", "1.0", "Owner.7z", key="owner-source", vortex_key="legacy-owner-key",
            rules=[
                {"type": "requires", "reference": {
                    "id": "legacy-target-key", "customFileName": "Required Mod", "version": "2.0",
                }},
                {"type": "incompatible", "reference": {
                    "id": "legacy-target-key", "customFileName": "Required Mod", "version": "2.0",
                }},
                {"type": "recommends", "reference": {
                    "id": "legacy-target-key", "customFileName": "Required Mod", "version": "2.0",
                }},
                {"type": "provides", "reference": {
                    "id": "legacy-target-key", "customFileName": "Required Mod", "version": "2.0",
                }},
                {"type": "after", "reference": {
                    "id": "legacy-target-key", "customFileName": "Required Mod", "version": "2.0",
                }},
            ],
        )
        target = _manifest_mod(
            "Required Mod", "2.0", "Required.7z", key="target-source", vortex_key="legacy-target-key",
        )
        owner_target_key = "destination-owner"
        required_target_key = "destination-required"
        new_mods = {
            owner_target_key: {"rules": [
                {"type": "requires", "reference": {"id": "legacy-target-key"}},
                {"type": "after", "reference": {"id": "legacy-target-key"}},
            ]},
            required_target_key: {"rules": []},
        }
        central_mapping = {
            "owner-source": {
                "status": "matched_existing_vortex_mod",
                "target": {"storageKey": owner_target_key},
            },
            "target-source": {
                "status": "matched_existing_vortex_mod",
                "target": {"storageKey": required_target_key},
            },
        }
        diagnostics = {}
        added, skipped = _map_preserved_vortex_rules(
            {"owner-source": owner, "target-source": target},
            {"owner-source": owner_target_key, "target-source": required_target_key},
            new_mods, {},
            include_mod_rules=True,
            logger=LOGGER,
            active_source_refs={"owner-source", "target-source"},
            matching_context=ModMatchingContext(DEFAULT_ROWS, LOGGER),
            target_profile_mod_ids={owner_target_key, required_target_key},
            include_dependencies=True,
            mod_mapping_by_ref=central_mapping,
            rule_rebuild_diagnostics=diagnostics,
            restore_source_rules=False,
        )

        expected_types = {"requires", "incompatible", "recommends", "provides"}
        self.assertEqual((added, skipped), (4, 1))
        self.assertEqual(
            {rule["type"] for rule in new_mods[owner_target_key]["rules"]},
            expected_types,
        )
        self.assertTrue(all(
            rule["reference"]["id"] == required_target_key
            for rule in new_mods[owner_target_key]["rules"]
        ))
        self.assertEqual(diagnostics["sourceVortexRulesRestored"], False)
        self.assertEqual(diagnostics["sourceVortexOrderRulesRestored"], False)
        self.assertEqual(diagnostics["sourceVortexDependencyRulesSelected"], True)
        self.assertEqual(diagnostics["sourceVortexDependencyRulesFound"], 4)
        self.assertEqual(diagnostics["sourceVortexOrderRulesFound"], 1)
        self.assertEqual(diagnostics["sourceVortexDependencyRulesAdded"], 4)
        self.assertEqual(diagnostics["sourceVortexOrderRulesSkippedByDirection"], 1)

    def test_mo2_to_vortex_does_not_restore_preserved_dependencies_when_dependencies_are_not_selected(self):
        owner = _manifest_mod(
            "Owner Mod", "1.0", "Owner.7z", key="owner-source", vortex_key="legacy-owner-key",
            rules=[{"type": "requires", "reference": {
                "id": "legacy-target-key", "customFileName": "Required Mod", "version": "2.0",
            }}],
        )
        target = _manifest_mod(
            "Required Mod", "2.0", "Required.7z", key="target-source", vortex_key="legacy-target-key",
        )
        owner_target_key = "destination-owner"
        required_target_key = "destination-required"
        new_mods = {owner_target_key: {"rules": []}, required_target_key: {"rules": []}}
        diagnostics = {}
        added, skipped = _map_preserved_vortex_rules(
            {"owner-source": owner, "target-source": target},
            {"owner-source": owner_target_key, "target-source": required_target_key},
            new_mods, {},
            include_mod_rules=True,
            logger=LOGGER,
            active_source_refs={"owner-source", "target-source"},
            matching_context=ModMatchingContext(DEFAULT_ROWS, LOGGER),
            target_profile_mod_ids={owner_target_key, required_target_key},
            include_dependencies=False,
            mod_mapping_by_ref={
                "owner-source": {"status": "matched_existing_vortex_mod", "target": {"storageKey": owner_target_key}},
                "target-source": {"status": "matched_existing_vortex_mod", "target": {"storageKey": required_target_key}},
            },
            rule_rebuild_diagnostics=diagnostics,
            restore_source_rules=False,
        )
        self.assertEqual((added, skipped), (0, 0))
        self.assertEqual(new_mods[owner_target_key]["rules"], [])
        self.assertFalse(diagnostics["sourceVortexDependencyRulesSelected"])
        self.assertEqual(diagnostics["sourceVortexDependencyRulesFound"], 1)
        self.assertEqual(diagnostics["sourceVortexDependencyRulesAdded"], 0)

    def test_mo2_to_vortex_keeps_rule_when_legacy_vortex_key_alias_is_ambiguous(self):
        low = _manifest_mod("Fair Skin", "13.0", "fair-skin.7z", key="mo2-fair-skin", vortex_key="shared-legacy-key")
        high = _manifest_mod("Eyes", "2.0", "eyes.7z", key="mo2-eyes", vortex_key="shared-legacy-key")
        stale_rule = {"type": "after", "reference": {"id": "shared-legacy-key"}}
        new_mods = {"target-fair-skin": {"rules": [stale_rule]}, "target-eyes": {"rules": []}}
        matching = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        matching.add_vortex_targets({
            "target-fair-skin": _vortex_target("Fair Skin", "13.0", "fair-skin.7z"),
            "target-eyes": _vortex_target("Eyes", "2.0", "eyes.7z"),
        })
        _map_preserved_vortex_rules(
            {"mo2-fair-skin": low, "mo2-eyes": high},
            {"mo2-fair-skin": "target-fair-skin", "mo2-eyes": "target-eyes"},
            new_mods, {}, True, LOGGER,
            active_source_refs={"mo2-fair-skin", "mo2-eyes"},
            matching_context=matching,
            target_profile_mod_ids={"target-fair-skin", "target-eyes"},
            include_dependencies=False,
            restore_source_rules=False,
        )
        self.assertEqual(new_mods["target-fair-skin"]["rules"], [stale_rule])

    def test_existing_file_scoped_destination_rule_opposing_mo2_winner_is_reported(self):
        owner = _manifest_mod("A", "1.0", "A.7z", key="source-a")
        other = _manifest_mod("B", "1.0", "B.7z", key="source-b", vortex_key="source-b-vortex-key")
        new_mods = {
            "target-a": {"rules": []},
            "target-b": {"rules": [{
                "type": "before",
                "reference": {"id": "target-a"},
                "file": "Meshes/Shared.nif",
            }]},
        }
        matching = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        matching.add_vortex_targets({
            "target-a": _vortex_target("A", "1.0", "A.7z"),
            "target-b": _vortex_target("B", "1.0", "B.7z"),
        })
        conflicts = []
        added, skipped = _map_preserved_vortex_rules(
            {"source-a": owner, "source-b": other},
            {"source-a": "target-a", "source-b": "target-b"},
            new_mods, {}, True, LOGGER,
            active_source_refs={"source-a", "source-b"},
            matching_context=matching,
            target_profile_mod_ids={"target-a", "target-b"},
            mo2_overwrite_edges={("target-b", "target-a"): {"Meshes/Shared.nif"}},
            mo2_overwrite_rule_conflicts=conflicts,
        )
        self.assertEqual((added, skipped), (0, 0))
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["reason"], "existing_destination_vortex_rules_conflict_with_mo2_overwrite_evidence")
        self.assertEqual(
            conflicts[0]["existingFileScopedReversePaths"],
            {"Meshes/Shared.nif": ["target-a", "target-b"]},
        )
        # Selected before/after rules on mapped target mods are replaced before
        # rebuilding the graph; the pre-import conflict remains diagnostic only.
        self.assertEqual(len(new_mods["target-b"]["rules"]), 0)

    def test_transitive_mo2_overwrite_chain_skips_preserved_rule_that_would_form_cycle(self):
        owner = _manifest_mod("A", "1.0", "A.7z", key="source-a", rules=[{
            "type": "after",
            "reference": {
                "id": "source-c-vortex-key",
                "customFileName": "C",
                "version": "1.0",
            },
        }])
        source_b = _manifest_mod("B", "1.0", "B.7z", key="source-b", vortex_key="source-b-vortex-key")
        source_c = _manifest_mod("C", "1.0", "C.7z", key="source-c", vortex_key="source-c-vortex-key")
        new_mods = {
            "target-a": {"rules": []},
            "target-b": {"rules": []},
            "target-c": {"rules": []},
        }
        matching = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        matching.add_vortex_targets({
            "target-a": _vortex_target("A", "1.0", "A.7z"),
            "target-b": _vortex_target("B", "1.0", "B.7z"),
            "target-c": _vortex_target("C", "1.0", "C.7z"),
        })
        conflicts = []
        added, skipped = _map_preserved_vortex_rules(
            {"source-a": owner, "source-b": source_b, "source-c": source_c},
            {"source-a": "target-a", "source-b": "target-b", "source-c": "target-c"},
            new_mods, {}, True, LOGGER,
            active_source_refs={"source-a", "source-b", "source-c"},
            matching_context=matching,
            target_profile_mod_ids={"target-a", "target-b", "target-c"},
            mo2_overwrite_edges={
                ("target-c", "target-b"): {"meshes/c-wins.nif"},
                ("target-b", "target-a"): {"textures/b-wins.dds"},
            },
            mo2_overwrite_rule_conflicts=conflicts,
        )
        self.assertEqual((added, skipped), (1, 0))
        self.assertEqual(new_mods["target-a"]["rules"], [
            {"type": "after", "reference": {"id": "target-c", "customFileName": "C", "version": "1.0"}},
        ])
        self.assertEqual(conflicts, [])

    def test_mo2_file_evidence_keeps_historical_vortex_rule_when_direction_matches(self):
        owner = _manifest_mod("A", "1.0", "A.7z", key="source-a", rules=[{
            "type": "after",
            "reference": {
                "id": "source-b-vortex-key",
                "customFileName": "B",
                "version": "1.0",
            },
        }])
        target = _manifest_mod("B", "1.0", "B.7z", key="source-b", vortex_key="source-b-vortex-key")
        new_mods = {
            "target-a": {"rules": []},
            "target-b": {"rules": []},
        }
        matching = ModMatchingContext(DEFAULT_ROWS, LOGGER)
        matching.add_vortex_targets({
            "target-a": _vortex_target("A", "1.0", "A.7z"),
            "target-b": _vortex_target("B", "1.0", "B.7z"),
        })
        conflicts = []
        added, skipped = _map_preserved_vortex_rules(
            {"source-a": owner, "source-b": target},
            {"source-a": "target-a", "source-b": "target-b"},
            new_mods, {}, True, LOGGER,
            active_source_refs={"source-a", "source-b"},
            matching_context=matching,
            target_profile_mod_ids={"target-a", "target-b"},
            mo2_overwrite_edges={("target-a", "target-b"): {"meshes/shared.nif"}},
            mo2_overwrite_rule_conflicts=conflicts,
        )
        self.assertEqual((added, skipped), (1, 0))
        self.assertEqual(new_mods["target-a"]["rules"], [{
            "type": "after", "reference": {"id": "target-b", "customFileName": "B", "version": "1.0"},
        }])
        self.assertEqual(conflicts, [])


if __name__ == "__main__":
    unittest.main()
