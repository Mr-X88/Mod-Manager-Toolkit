# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import csv
import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge import vortex_direct
from mo2_vortex_bridge.vortex_direct import (
    _build_dependency_source_audit,
    _write_dependency_source_audit_files,
)


LOGGER = logging.getLogger("test.dependency-source-audit")
LOGGER.addHandler(logging.NullHandler())


class DependencySourceAuditTests(unittest.TestCase):
    def test_keeps_nexus_plugin_master_and_mo2_conflict_sources_separate(self):
        dependency_report = {
            "status": "resolved",
            "counts": {
                "nexus_mod_page.resolved": 2,
                "nexus_mod_page.resolved_by_same_owner_dependency": 1,
                "nexus_mod_page.unresolved": 4,
                "nexus_mod_page.ignored": 5,
                "nexus_mod_page_dlc.ignored": 1,
                "plugin_master.resolved": 3,
                "plugin_master.ignored": 7,
            },
            "resolvedEdges": [
                {"source": "nexus_mod_page", "ownerModRef": "patch", "requiredModRef": "core"},
                {"source": "nexus_mod_page", "ownerModRef": "patch2", "requiredModRef": "core"},
                {"source": "plugin_master", "ownerModRef": "plugin-patch", "requiredModRef": "plugin-core"},
            ],
            "nativeRuleApplication": {
                "bySource": {
                    "nexus_mod_page": {"created": 2, "alreadyPresent": 1, "skipped": 0},
                    "plugin_master": {"created": 1, "alreadyPresent": 2, "skipped": 1},
                },
                "records": [
                    {"source": "nexus_mod_page", "requiringModRef": "patch", "status": "created"},
                    {"source": "plugin_master", "requiringModRef": "plugin-patch", "status": "created"},
                ],
            },
        }
        overwrite = {
            "status": "complete",
            "scannedMods": 12,
            "fileEntries": 1200,
            "conflictingFilePaths": 90,
            "ambiguousConflictPaths": 2,
            "resolvedPairCount": 136,
            "unmappedPairCount": 4,
            "sameTargetMappingPairCount": 3,
            "pairs": [{"loserSourceRef": "low", "winnerSourceRef": "high"}],
            "ambiguousFiles": [{"path": "meshes/ambiguous.nif"}],
        }
        audit = _build_dependency_source_audit(
            dependency_report,
            overwrite,
            dependencies_selected=True,
            mo2_file_conflict_rules_enabled=False,
            file_conflict_rule_stats={"created": 0, "alreadyPresent": 0},
        )

        sources = audit["sources"]
        self.assertEqual(set(sources), {"nexus_mod_page", "plugin_master", "mo2_file_conflict"})
        self.assertEqual(sources["nexus_mod_page"]["evidence"], {
            "resolved": 3, "unresolved": 4, "ignored": 6,
        })
        self.assertEqual(sources["nexus_mod_page"]["rules"], {
            "created": 2, "alreadyPresent": 1, "skipped": 0,
        })
        self.assertEqual(sources["plugin_master"]["evidence"]["resolved"], 3)
        self.assertEqual(sources["plugin_master"]["rules"]["created"], 1)
        self.assertEqual(sources["plugin_master"]["rules"]["alreadyPresent"], 2)
        self.assertFalse(sources["mo2_file_conflict"]["enabled"])
        self.assertEqual(sources["mo2_file_conflict"]["status"], "complete")
        self.assertEqual(sources["mo2_file_conflict"]["evidence"]["pairCandidates"], 1)
        self.assertEqual(sources["mo2_file_conflict"]["rules"]["created"], 0)
        self.assertEqual(len(sources["mo2_file_conflict"]["pairs"]), 1)

    def test_writes_three_distinct_source_rows_and_detailed_json(self):
        audit = _build_dependency_source_audit(
            {
                "status": "resolved",
                "counts": {"nexus_mod_page.resolved": 1, "plugin_master.resolved": 2},
                "resolvedEdges": [
                    {"source": "nexus_mod_page", "ownerModRef": "patch", "requiredModRef": "core"},
                    {"source": "plugin_master", "ownerModRef": "patch2", "requiredModRef": "core"},
                ],
                "nativeRuleApplication": {
                    "bySource": {
                        "nexus_mod_page": {"created": 1},
                        "plugin_master": {"created": 2},
                    },
                    "records": [],
                },
            },
            {
                "status": "not_selected", "pairs": [], "scannedMods": 0,
                "fileEntries": 0, "conflictingFilePaths": 0, "ambiguousConflictPaths": 0,
            },
            dependencies_selected=True,
            mo2_file_conflict_rules_enabled=False,
        )
        with tempfile.TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            with patch.object(vortex_direct, "_find_run_log_directory", return_value=output_dir):
                written = _write_dependency_source_audit_files(audit, LOGGER)
            self.assertIn("sourcesJson", written)
            self.assertIn("sourcesCsv", written)
            json_data = json.loads((output_dir / "Dependency Sources.json").read_text(encoding="utf-8"))
            self.assertEqual(list(json_data["sources"]), ["nexus_mod_page", "plugin_master", "mo2_file_conflict"])
            with (output_dir / "Dependency Sources.csv").open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["source"] for row in rows], [
                "nexus_mod_page", "plugin_master", "mo2_file_conflict",
            ])
            by_source = {row["source"]: row for row in rows}
            self.assertEqual(by_source["nexus_mod_page"]["rules_created"], "1")
            self.assertEqual(by_source["plugin_master"]["rules_created"], "2")
            self.assertEqual(by_source["mo2_file_conflict"]["enabled"], "False")
            self.assertEqual(by_source["mo2_file_conflict"]["rules_created"], "0")

    def test_bad_optional_rule_counters_do_not_break_csv_export(self):
        audit = {
            "sources": {
                "nexus_mod_page": {"name": "Nexus", "rules": {"created": "bad"}},
                "plugin_master": {"name": "Plugin", "rules": {}},
                "mo2_file_conflict": {
                    "name": "MO2 conflicts", "enabled": False,
                    "evidence": {"sameTargetMappingPairs": 4},
                    "rules": {"blockedByOppositeRulePath": "n/a"},
                },
            },
        }
        with tempfile.TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            with patch.object(vortex_direct, "_find_run_log_directory", return_value=output_dir):
                written = _write_dependency_source_audit_files(audit, LOGGER)
            self.assertIn("sourcesCsv", written)
            with (output_dir / "Dependency Sources.csv").open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            conflict_row = next(row for row in rows if row["source"] == "mo2_file_conflict")
            self.assertEqual(conflict_row["evidence_ignored"], "0")
            self.assertEqual(conflict_row["same_target_mapping_pairs"], "4")
            self.assertEqual(conflict_row["rules_blocked_opposite_path"], "0")


class Mo2FileConflictSelectionIntegrationTests(unittest.TestCase):
    def test_file_conflict_rules_follow_existing_mod_rules_selection(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_mods_root = root / "MO2" / "mods"
            for folder_name in ("Core Mod", "Patch Mod"):
                folder = source_mods_root / folder_name
                folder.mkdir(parents=True)
                (folder / "shared.txt").write_text(folder_name, encoding="utf-8")

            records = [
                {
                    "id": "core", "name": "Core Mod", "version": "1.0",
                    "archive": {"fileName": "Core-100-1-0.7z", "fileMD5": "core", "sizeBytes": 4},
                    "identifiers": {"nexusModId": 100, "nexusFileId": 1001},
                    "pluginFiles": ["Core.esm"],
                    "extensions": {"mo2": {"sourceFolderName": "Core Mod"}},
                },
                {
                    "id": "patch", "name": "Patch Mod", "version": "1.0",
                    "archive": {"fileName": "Patch-200-1-0.7z", "fileMD5": "patch", "sizeBytes": 5},
                    "identifiers": {"nexusModId": 200, "nexusFileId": 2001},
                    "pluginFiles": ["Patch.esp"],
                    "pluginMasterDependencies": [{
                        "pluginFile": "Patch.esp", "masters": ["Core.esm"],
                    }],
                    "extensions": {"mo2": {"sourceFolderName": "Patch Mod"}},
                },
            ]
            manifest = {
                "source": {"manager": "mo2"},
                "game": {"domain": "skyrimse"},
                "profiles": [{
                    "name": "MO2 Profile",
                    "mods": [
                        {"modRef": "core", "enabled": True, "priority": 10},
                        {"modRef": "patch", "enabled": True, "priority": 20},
                    ],
                    "settings": {"pluginsTxt": "*Core.esm\n*Patch.esp\n"},
                }],
                "mods": records,
                "extensions": {"transferSelection": {
                    "profile_membership": True,
                    "dependencies": True,
                }},
            }
            staging_root = root / "Vortex" / "mods" / "skyrimse"
            target_state = {
                "persistent": {
                    "mods": {"skyrimse": {}},
                    "profiles": {},
                    "downloads": {"files": {}},
                },
                "settings": {},
            }
            patch_data, report, temporary_folders, _new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest,
                source_root=root / "MO2",
                target_state=target_state,
                game_id="skyrimse",
                staging_root=staging_root,
                target_profile_name="Imported profile",
                use_hardlinks=False,
                logger=LOGGER,
                include_mod_rules=True,
                include_mod_files=True,
                defer_profile_activation=True,
                source_mods_root_override=source_mods_root,
            )
            self.addCleanup(lambda: [
                __import__("shutil").rmtree(path, ignore_errors=True)
                for path in temporary_folders
            ])

            self.assertTrue(report["mo2FileConflictRulesEnabled"])
            self.assertEqual(report["mo2OverwriteAnalysis"]["status"], "complete")
            self.assertEqual(report["mo2OverwriteAnalysis"]["scannedMods"], 2)
            self.assertEqual(report["mo2OverwriteRulesCreated"], 0)
            self.assertEqual(report["mo2OverwriteRulesPending"], 1)
            target_mods = patch_data["persistent"]["mods"]["skyrimse"]
            target_keys = report["modStorageKeyBySourceRef"]
            core_key = target_keys["core"]
            patch_key = target_keys["patch"]
            patch_rules = target_mods[patch_key]["rules"]
            # The preparation pass must not write profile-specific ordering
            # into global mod.rules. Native dependency rules remain separately
            # controlled by their own selection option.
            self.assertFalse(any(rule.get("type") in {"requires", "required", "recommends", "before", "after"} for rule in patch_rules))

            vortex_direct._commit_staged_mod_folders(
                temporary_folders, report, staging_root, root / "staging-backup", LOGGER,
            )
            vortex_direct._apply_mo2_profile_scoped_relationships(
                manifest, report, patch_data, target_state, staging_root, LOGGER,
            )
            profile = patch_data["persistent"]["profiles"][report["profileId"]]
            profile_rules = profile["features"]["mmtProfileRelationships"]["profileTransfers"][
                f"transfer-{report['profileId']}"
            ]["rules"]
            # Order rules are stored globally; the profile feature must not
            # hold a second copy of them.
            self.assertEqual(profile_rules, [])
            order_rules = [
                rule for rule in patch_data["persistent"]["mods"]["skyrimse"][patch_key]["rules"]
                if rule.get("type") in {"before", "after"}
            ]
            self.assertEqual(len(order_rules), 1)
            self.assertEqual(order_rules[0]["type"], "after")
            self.assertEqual(order_rules[0]["reference"], {"id": core_key})
            sources = report["dependencySourceAudit"]["sources"]
            self.assertEqual(sources["plugin_master"]["rules"]["created"], 0)
            self.assertTrue(sources["mo2_file_conflict"]["enabled"])
            self.assertEqual(sources["mo2_file_conflict"]["rules"]["created"], 0)
            self.assertEqual(sources["mo2_file_conflict"]["rules"]["profileScopedPendingPairs"], 1)
            self.assertEqual(sources["mo2_file_conflict"]["rules"]["profileScopedVariant2Created"], 1)


if __name__ == "__main__":
    unittest.main()
